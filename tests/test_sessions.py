"""Unit tests for SessionManager concurrency, reaping, and disk write guards."""

from __future__ import annotations

import os
from pathlib import Path
import struct
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest import mock

from neost_mcp.config import Config
from neost_mcp.core.server import (
    NeoSTError,
    NeoSTTransportError,
    Observation,
    WaitTimeoutError,
)
from neost_mcp.sessions import (
    DiskGuardError,
    SessionClosedError,
    SessionLimitError,
    SessionManager,
    SessionNotFoundError,
)


class FakeServer:
    instances: list["FakeServer"] = []

    def __init__(self, executable, rom, output, *, options=(), timeout=30.0,
                 slots=64, on_spawn=None):
        self.executable = Path(executable)
        self.rom = Path(rom)
        self.output = Path(output)
        self.options = list(options)
        self.timeout = timeout
        self.slots = slots
        self.identity = "NeoST 0.6.5-fake"
        self.closed = False
        self.crashed_code: int | None = None
        self.frame = 0
        self.events: list[tuple[str, object]] = []
        (self.output / "protocol.log").write_text("hello\nok NeoST 0.6.5-fake\n", encoding="utf-8")
        (self.output / "diagnostics.log").write_text("boot ok\nline2\nline3\n", encoding="utf-8")
        FakeServer.instances.append(self)
        if on_spawn is not None:
            on_spawn(self)

    @property
    def exit_code(self) -> int | None:
        return self.crashed_code

    @property
    def alive(self) -> bool:
        return not self.closed and self.crashed_code is None

    def _obs(self) -> Observation:
        return Observation(frame=self.frame, screen=f"{self.frame:016x}")

    def observe(self, timeout=None) -> Observation:
        self.events.append(("observe", timeout))
        return self._obs()

    def run_frames(self, count: int, timeout=None) -> Observation:
        self.frame += count
        self.events.append(("run", count))
        return self._obs()

    def run_until_stable(self, *, step: int = 15, stable_steps: int = 2,
                         max_frames: int = 2_000, timeout=None,
                         initial=None) -> Observation:
        self.frame += step * stable_steps
        self.events.append(("run_until_stable", step, stable_steps, max_frames, timeout, initial))
        return self._obs()

    def run_until_change(self, *, step: int = 15,
                         max_frames: int = 2_000, timeout=None,
                         initial=None) -> Observation:
        self.frame += step
        self.events.append(("run_until_change", step, max_frames, timeout, initial))
        return self._obs()

    def press_key(self, scancode: int, frames: int = 1) -> Observation:
        self.frame += frames
        self.events.append(("press", scancode, frames))
        return self._obs()

    def chord(self, scancodes, frames: int = 1) -> Observation:
        self.frame += frames
        self.events.append(("chord", tuple(scancodes), frames))
        return self._obs()

    def _terminate(self) -> None:
        self.closed = True

    def close(self) -> None:
        self.closed = True


class SessionManagerTests(unittest.TestCase):
    def setUp(self):
        FakeServer.instances.clear()
        self.temp = tempfile.TemporaryDirectory(prefix="neost-sessions-test-")
        self.root = Path(self.temp.name)
        self.binary = self.root / "squashfs-root/usr/bin/neost-headless"
        self.binary.parent.mkdir(parents=True)
        self.binary.write_text("#!/bin/sh\n", encoding="utf-8")
        self.rom = self.root / "squashfs-root/usr/roms/etos192us.img"
        self.rom.parent.mkdir(parents=True)
        self.rom.write_bytes(b"fake-rom")
        self.artifact_root = self.root / "runs"

        self.patcher = mock.patch("neost_mcp.core.host.NeoSTServer", FakeServer)
        self.patcher.start()

    def tearDown(self):
        self.patcher.stop()
        self.temp.cleanup()

    def make_manager(self, **config_overrides) -> SessionManager:
        cfg = Config(
            headless=self.binary,
            artifact_root=self.artifact_root,
            max_sessions=config_overrides.pop("max_sessions", 4),
            idle_timeout=config_overrides.pop("idle_timeout", 900.0),
            max_run_frames=config_overrides.pop("max_run_frames", 1000),
            **config_overrides,
        )
        return SessionManager(cfg, start_reaper=False, register_atexit=False)

    def test_session_lifecycle_typing_logs_and_artifact_deletion(self):
        manager = self.make_manager()
        try:
            started = manager.start_session(profile="emutos-st")
            sid = started["session_id"]
            self.assertTrue(started["alive"])
            self.assertEqual(started["machine"], "st")
            self.assertEqual(started["frame"], 0)
            self.assertEqual(len(manager.list_sessions()), 1)

            obs = manager.run_frames(sid, 10)
            self.assertEqual(obs.frame, 10)
            self.assertEqual(manager.list_sessions()[0]["frame"], 10)

            with self.assertRaisesRegex(ValueError, "0..1000"):
                manager.run_frames(sid, 1001)

            stable = manager.run_until_stable(sid, step=15, stable_steps=2, max_frames=200)
            self.assertTrue(stable["stable"])
            self.assertEqual(stable["frames_advanced"], 30)
            self.assertEqual(stable["frame"], 40)

            with self.assertRaisesRegex(ValueError, "0..1000"):
                manager.run_until_stable(sid, max_frames=1001)

            # Reaching max_frames without stabilizing returns stable=False and keeps session alive.
            server = FakeServer.instances[-1]
            def never_stabilize(*, step=15, stable_steps=2, max_frames=2000, timeout=None, initial=None):
                start = initial or server._obs()
                server.frame += max_frames
                end = server._obs()
                raise WaitTimeoutError(
                    f"screen did not stabilize within {max_frames} frames",
                    observation=end,
                    initial_observation=start,
                    frames_advanced=max_frames,
                    wall_timeout=False,
                )
            server.run_until_stable = never_stabilize
            server.events.clear()
            unstable = manager.run_until_stable(sid, step=10, stable_steps=2, max_frames=50)
            self.assertFalse(unstable["stable"])
            self.assertEqual(unstable["frames_advanced"], 50)
            # Only the single initial observe() was issued (no extra post-timeout observe).
            self.assertEqual(len([e for e in server.events if e[0] == "observe"]), 1)
            self.assertEqual(len(manager.list_sessions()), 1)

            # run_until_change budgets initial observe() under overall timeout and passes initial to core.
            server.events.clear()
            changed = manager.run_until_change(sid, step=15, max_frames=200, timeout=5.0)
            self.assertTrue(changed["changed"])
            self.assertEqual(changed["frames_advanced"], 15)
            self.assertNotEqual(changed["screen"], changed["initial_screen"])
            obs_events = [e for e in server.events if e[0] == "observe"]
            self.assertEqual(len(obs_events), 1)
            self.assertIsNotNone(obs_events[0][1])
            self.assertLessEqual(obs_events[0][1], 5.0)

            def never_change(*, step=15, max_frames=2000, timeout=None, initial=None):
                start = initial or server._obs()
                server.frame += max_frames
                end = server._obs()
                raise WaitTimeoutError(
                    f"screen did not change within {max_frames} frames",
                    observation=end,
                    initial_observation=start,
                    frames_advanced=max_frames,
                    wall_timeout=False,
                )
            server.run_until_change = never_change
            server.events.clear()
            unchanged = manager.run_until_change(sid, step=10, max_frames=30)
            self.assertFalse(unchanged["changed"])
            self.assertEqual(unchanged["frames_advanced"], 30)
            self.assertEqual(len([e for e in server.events if e[0] == "observe"]), 1)
            self.assertEqual(len(manager.list_sessions()), 1)

            # Wall-clock deadline expiry propagates without issuing any follow-up observe().
            def wall_expired(*, step=15, max_frames=2000, timeout=None, initial=None):
                start = initial or server._obs()
                raise WaitTimeoutError(
                    "run_until_change timed out after 0 frames",
                    observation=start,
                    initial_observation=start,
                    frames_advanced=0,
                    wall_timeout=True,
                )
            server.run_until_change = wall_expired
            server.events.clear()
            with self.assertRaisesRegex(TimeoutError, "timed out"):
                manager.run_until_change(sid, step=10, max_frames=30, timeout=1.0)
            self.assertEqual(len([e for e in server.events if e[0] == "observe"]), 1)

            manager.type_text(sid, "Hi\n", layout="us")
            manager.press_named_key(sid, "F1")
            self.assertIn("line3", manager.read_logs(sid, stream="diagnostics", tail_lines=1))
            self.assertIn("hello", manager.read_logs(sid, stream="protocol", tail_lines=10))

            artifact_dir = Path(started["artifact_dir"])
            closed = manager.close_session(sid, delete_artifacts=False)
            self.assertTrue(closed["closed"])
            self.assertTrue(artifact_dir.is_dir())
            self.assertEqual(manager.list_sessions(), [])
            # Logs remain readable after close when artifacts are kept.
            self.assertIn("boot ok", manager.read_logs(sid, stream="diagnostics"))
            with self.assertRaises(SessionClosedError):
                manager.observe(sid)

            # Start another session and delete artifacts on close.
            started2 = manager.start_session(profile="emutos-mono")
            sid2 = started2["session_id"]
            artifact_dir2 = Path(started2["artifact_dir"])
            manager.close_session(sid2, delete_artifacts=True)
            self.assertFalse(artifact_dir2.exists())
            with self.assertRaises(SessionNotFoundError):
                manager.read_logs(sid2)
        finally:
            manager.shutdown()

    def test_concurrency_limit_is_enforced(self):
        manager = self.make_manager(max_sessions=2)
        try:
            s1 = manager.start_session()
            s2 = manager.start_session()
            with self.assertRaises(SessionLimitError):
                manager.start_session()
            manager.close_session(s1["session_id"])
            s3 = manager.start_session()
            self.assertEqual(len(manager.list_sessions()), 2)
            manager.close_session(s2["session_id"])
            manager.close_session(s3["session_id"])
        finally:
            manager.shutdown()

    def test_per_session_lock_serializes_concurrent_calls(self):
        manager = self.make_manager()
        try:
            sid = manager.start_session()["session_id"]
            order: list[str] = []
            entered = threading.Event()

            def slow_action(record):
                order.append("first-start")
                entered.set()
                time.sleep(0.08)
                order.append("first-end")
                return record.host.run_frames(1)

            def fast_action(record):
                order.append("second-start")
                return record.host.run_frames(1)

            t1 = threading.Thread(target=manager.execute, args=(sid, slow_action))
            t1.start()
            self.assertTrue(entered.wait(timeout=2.0))
            manager.execute(sid, fast_action)
            t1.join(timeout=2.0)

            self.assertEqual(order, ["first-start", "first-end", "second-start"])
        finally:
            manager.shutdown()

    def test_transport_error_marks_session_dead_and_preserves_logs(self):
        manager = self.make_manager(max_sessions=1)
        try:
            sid = manager.start_session()["session_id"]
            server = FakeServer.instances[-1]

            # Non-transport protocol error keeps the session alive.
            with self.assertRaises(NeoSTError):
                manager.execute(sid, lambda _: (_ for _ in ()).throw(NeoSTError("bad floppy")))
            self.assertEqual(len(manager.list_sessions()), 1)

            # Transport error kills/reaps session, frees slot, and preserves logs.
            with self.assertRaises(NeoSTTransportError):
                manager.execute(
                    sid, lambda _: (_ for _ in ()).throw(NeoSTTransportError("timed out"))
                )
            self.assertTrue(server.closed)
            self.assertEqual(manager.list_sessions(), [])
            self.assertIn("boot ok", manager.read_logs(sid, stream="diagnostics"))
            with self.assertRaisesRegex(SessionClosedError, "timed out"):
                manager.observe(sid)

            # Freed concurrency slot can now start a new session.
            s2 = manager.start_session()
            self.assertEqual(len(manager.list_sessions()), 1)
            manager.close_session(s2["session_id"])
        finally:
            manager.shutdown()

    def test_close_failure_preserves_artifacts_even_when_delete_requested(self):
        manager = self.make_manager(default_timeout=42.0)
        try:
            started = manager.start_session(profile="emutos-st")
            sid = started["session_id"]
            server = FakeServer.instances[-1]
            # Built-in profile inherits config.default_timeout when not overridden.
            self.assertEqual(server.timeout, 42.0)
            artifact_dir = Path(started["artifact_dir"])

            def fail_close():
                server.closed = True
                raise NeoSTTransportError("exited 1 after quit")

            server.close = fail_close
            with self.assertRaisesRegex(NeoSTTransportError, "exited 1"):
                manager.close_session(sid, delete_artifacts=True)
            self.assertTrue(artifact_dir.is_dir())
            self.assertIn("boot ok", manager.read_logs(sid, stream="diagnostics"))
        finally:
            manager.shutdown()

    def test_idle_reaper_closes_only_idle_unlocked_sessions(self):
        manager = self.make_manager(idle_timeout=10.0)
        try:
            s1 = manager.start_session()["session_id"]
            s2 = manager.start_session()["session_id"]
            now = time.monotonic()

            # Simulate s1 idle for 15s, s2 still active.
            manager._sessions[s1].last_activity = now - 15.0
            manager._sessions[s2].last_activity = now - 2.0

            reaped = manager.reap_idle(now=now)
            self.assertEqual(reaped, [s1])
            self.assertEqual([s["session_id"] for s in manager.list_sessions()], [s2])
            with self.assertRaisesRegex(SessionClosedError, "idle timeout"):
                manager.observe(s1)

            # A session currently holding its lock must not be reaped mid-command.
            manager._sessions[s2].last_activity = now - 20.0
            locked = threading.Event()
            release = threading.Event()

            def hold_lock():
                with manager._sessions[s2].lock:
                    locked.set()
                    release.wait(timeout=2.0)

            holder = threading.Thread(target=hold_lock)
            holder.start()
            self.assertTrue(locked.wait(timeout=2.0))
            try:
                self.assertEqual(manager.reap_idle(now=now), [])
                self.assertEqual(len(manager.list_sessions()), 1)
            finally:
                release.set()
                holder.join(timeout=2.0)
        finally:
            manager.shutdown()

    def test_strict_disk_write_guard(self):
        manager = self.make_manager()
        try:
            master = self.root / "master.img"
            master.write_bytes(b"master-image")
            local_prg = self.root / "APP.PRG"
            local_prg.write_bytes(b"prg")

            # Mutating external master image is rejected.
            with self.assertRaises(DiskGuardError):
                manager.disk_copy_in(master, local_prg, "::/APP.PRG")
            with self.assertRaises(DiskGuardError):
                manager.disk_mkdir(master, "::/DIR")
            with self.assertRaises(DiskGuardError):
                manager.disk_remove(master, "::/APP.PRG")

            # Untracked file even inside artifact_root is rejected.
            untracked = self.artifact_root / "untracked.img"
            untracked.parent.mkdir(parents=True, exist_ok=True)
            untracked.write_bytes(b"untracked")
            with self.assertRaises(DiskGuardError):
                manager.disk_mkdir(untracked, "::/DIR")

            # Cloning outside artifact_root is rejected.
            with self.assertRaises(DiskGuardError):
                manager.clone_disk(master, destination=self.root / "outside.img")

            # Cloned disk inside artifact_root is tracked and writable.
            cloned = manager.clone_disk(master)
            self.assertTrue(cloned.path.is_file())
            self.assertTrue(cloned.path.resolve().is_relative_to(self.artifact_root.resolve()))

            # Refusing to overwrite an existing clone destination.
            with self.assertRaises(FileExistsError):
                manager.clone_disk(master, destination=cloned.path)

            ok = SimpleNamespace(returncode=0, stdout="")
            with mock.patch("neost_mcp.core.image.run", return_value=ok) as invoke:
                manager.disk_mkdir(cloned.path, "::/TEST")
                manager.disk_copy_in(cloned.path, local_prg, "::/TEST/APP.PRG")
                self.assertEqual(invoke.call_count, 2)

            # Mutating a cloned disk while mounted by a live session is rejected.
            started = manager.start_session(acsi_source=master)
            session_disk = Path(started["cloned_disk"])
            with self.assertRaisesRegex(DiskGuardError, "mounted by active or closing"):
                manager.disk_mkdir(session_disk, "::/BUSY")

            # After closing the session, the session's cloned disk can be mutated.
            manager.close_session(started["session_id"])
            with mock.patch("neost_mcp.core.image.run", return_value=ok):
                manager.disk_mkdir(session_disk, "::/AFTER")

            # Hardlink tampering is rejected.
            hard_copy = self.root / "hard_alias.img"
            os.link(cloned.path, hard_copy)
            with self.assertRaisesRegex(DiskGuardError, "hardlinked"):
                manager.disk_mkdir(cloned.path, "::/NOPE")

            # Read-only operations work on master images without mutating them.
            listing_res = SimpleNamespace(returncode=0, stdout="AUTO <DIR>\n")
            with mock.patch("neost_mcp.core.image.run", return_value=listing_res):
                self.assertEqual(manager.disk_ls(master), "AUTO <DIR>\n")

            # disk_copy_out rejects existing directories and the source image itself.
            with self.assertRaisesRegex(ValueError, "not a directory"):
                manager.disk_copy_out(master, "::/MASTER.IMG", self.root)
            with self.assertRaisesRegex(DiskGuardError, "disk image itself"):
                manager.disk_copy_out(master, "::/MASTER.IMG", master)

            # create_ahdi_disk creates inside artifact_root and registers writable.
            ahdi = manager.create_ahdi_disk(size_mb=4, label="TESTHD", copy_files=[local_prg])
            self.assertEqual(ahdi.partition_offset, 512)
            self.assertTrue(ahdi.path.resolve().is_relative_to(self.artifact_root.resolve()))
            with mock.patch("neost_mcp.core.image.run", return_value=ok):
                manager.disk_mkdir(ahdi.path, "::/SUB")
            with self.assertRaises(DiskGuardError):
                manager.create_ahdi_disk(destination=self.root / "outside.img")
        finally:
            manager.shutdown()

    def test_rom_os_conf_sets_default_keyboard_layout_and_allows_overrides(self):
        # Create a TOS 2.06 UK ROM header (country=3, PAL=1 -> os_conf=0x0007).
        uk_rom = self.root / "tos206uk.img"
        hdr = bytearray(0x30)
        struct.pack_into(">HH", hdr, 0x00, 0x602E, 0x0206)
        struct.pack_into(">H", hdr, 0x1C, (3 << 1) | 1)
        uk_rom.write_bytes(bytes(hdr))

        manager = self.make_manager()
        try:
            started = manager.start_session(rom=uk_rom)
            sid = started["session_id"]
            self.assertEqual(started["keyboard_layout"], "uk")
            self.assertEqual(manager.list_sessions()[0]["keyboard_layout"], "uk")

            server = FakeServer.instances[-1]
            server.events.clear()
            # Omitting layout uses session's UK layout: '\' maps to ISO scancode 0x60 (not US 0x2B).
            manager.type_text(sid, "\\")
            self.assertIn(("press", 0x60, 1), server.events)

            server.events.clear()
            # press_named_key also uses session default layout when layout is omitted.
            manager.press_named_key(sid, "\\")
            self.assertIn(("press", 0x60, 1), server.events)

            server.events.clear()
            # Explicit layout override still takes precedence.
            manager.type_text(sid, "\\", layout="us")
            self.assertIn(("press", 0x2B, 1), server.events)

            manager.close_session(sid)

            # Explicit keyboard_layout on start_session overrides ROM detection.
            started_de = manager.start_session(rom=uk_rom, keyboard_layout="de")
            self.assertEqual(started_de["keyboard_layout"], "de")
            manager.close_session(started_de["session_id"])
        finally:
            manager.shutdown()

    def test_disk_remains_reserved_until_emulator_teardown_finishes(self):
        manager = self.make_manager()
        try:
            master = self.root / "master.img"
            master.write_bytes(b"master-image")
            started = manager.start_session(acsi_source=master)
            sid = started["session_id"]
            session_disk = Path(started["cloned_disk"])
            server = FakeServer.instances[-1]

            in_close = threading.Event()
            finish_close = threading.Event()

            def slow_close():
                in_close.set()
                finish_close.wait(timeout=5.0)
                server.closed = True

            server.close = slow_close

            closer = threading.Thread(target=manager.close_session, args=(sid,))
            closer.start()
            self.assertTrue(in_close.wait(timeout=2.0))
            try:
                # Record is already marked closed, but child has not exited yet.
                with self.assertRaisesRegex(DiskGuardError, "active or closing"):
                    manager.disk_mkdir(session_disk, "::/DURING_CLOSE")
            finally:
                finish_close.set()
                closer.join(timeout=2.0)

            ok = SimpleNamespace(returncode=0, stdout="")
            with mock.patch("neost_mcp.core.image.run", return_value=ok):
                manager.disk_mkdir(session_disk, "::/AFTER_CLOSE")
        finally:
            manager.shutdown()

    def test_shutdown_and_signal_terminate_in_flight_startup(self):
        manager = self.make_manager()
        try:
            entered_observe = threading.Event()
            release_observe = threading.Event()
            original_observe = FakeServer.observe

            def blocking_observe(self_srv):
                entered_observe.set()
                release_observe.wait(timeout=5.0)
                return original_observe(self_srv)

            start_error: list[BaseException] = []

            def starter():
                try:
                    manager.start_session()
                except BaseException as err:
                    start_error.append(err)

            with mock.patch.object(FakeServer, "observe", blocking_observe):
                t = threading.Thread(target=starter)
                t.start()
                self.assertTrue(entered_observe.wait(timeout=2.0))
                in_flight = FakeServer.instances[-1]
                self.assertFalse(in_flight.closed)

                manager._terminate_for_signal()
                self.assertTrue(in_flight.closed)

                release_observe.set()
                t.join(timeout=2.0)

            self.assertEqual(len(start_error), 1)
            self.assertIsInstance(start_error[0], SessionClosedError)
        finally:
            manager.shutdown()

    def test_crashed_emulator_is_reaped_and_frees_capacity(self):
        manager = self.make_manager(max_sessions=1)
        try:
            started = manager.start_session()
            sid = started["session_id"]
            server = FakeServer.instances[-1]

            # Simulate unexpected child exit between requests.
            server.crashed_code = -9
            self.assertEqual(manager.list_sessions(), [])
            self.assertTrue(server.closed)
            self.assertIn("boot ok", manager.read_logs(sid, stream="diagnostics"))
            with self.assertRaisesRegex(SessionClosedError, "status -9"):
                manager.observe(sid)

            # Concurrency slot was released and can start a fresh session.
            started2 = manager.start_session()
            self.assertEqual(len(manager.list_sessions()), 1)
            manager.close_session(started2["session_id"])
        finally:
            manager.shutdown()

    def test_info_supports_appimage_only_configuration(self):
        appimage = self.root / "NeoST-0.6.5-x86_64.AppImage"
        appimage.write_bytes(b"fake-appimage")
        cfg = Config(
            headless=None,
            appimage=appimage,
            artifact_root=self.artifact_root,
        )
        manager = SessionManager(cfg, start_reaper=False, register_atexit=False)
        try:
            with (
                mock.patch("neost_mcp.sessions.shutil.which", return_value=None),
                mock.patch.dict(os.environ, {}, clear=True),
            ):
                info = manager.info()
            self.assertEqual(info["neost_mode"], "appimage")
            self.assertIsNone(info["neost_headless"])
            self.assertEqual(info["neost_appimage"], str(appimage.resolve()))
            self.assertIsNone(info["neost_error"])
        finally:
            manager.shutdown()

    def test_start_session_resolves_default_rom_from_rom_dir_without_appimage(self):
        source_bin = self.root / "build/neost-headless"
        source_bin.parent.mkdir(parents=True)
        source_bin.write_text("#!/bin/sh\n", encoding="utf-8")
        rom_dir = self.root / "custom-roms"
        rom_dir.mkdir()
        default_rom = rom_dir / "etos192us.img"
        default_rom.write_bytes(b"custom-emutos")

        cfg = Config(
            headless=source_bin,
            rom_dir=rom_dir,
            artifact_root=self.artifact_root,
        )
        manager = SessionManager(cfg, start_reaper=False, register_atexit=False)
        try:
            started = manager.start_session(profile="emutos-st")
            self.assertEqual(started["rom"], str(default_rom.resolve()))
            manager.close_session(started["session_id"])
        finally:
            manager.shutdown()

    def test_start_session_with_floppy_a_and_floppy_b_clones_and_handles_no_disk(self):
        src_a = self.root / "boot.st"
        src_b = self.root / "data.st"
        src_a.write_bytes(b"floppy-a-bytes")
        src_b.write_bytes(b"floppy-b-bytes")
        manager = self.make_manager()
        try:
            # 1. Passing floppy_a with emutos-st (profile no_disk=True) drops --no-disk automatically.
            started = manager.start_session(
                profile="emutos-st", floppy_a=src_a, floppy_b=src_b
            )
            self.assertIsNotNone(started["floppy_a"])
            self.assertIsNotNone(started["floppy_b"])
            fa_path = Path(str(started["floppy_a"]))
            fb_path = Path(str(started["floppy_b"]))
            self.assertNotEqual(fa_path.resolve(), src_a.resolve())
            self.assertNotEqual(fb_path.resolve(), src_b.resolve())
            self.assertTrue(fa_path.is_file())
            self.assertTrue(fb_path.is_file())
            srv = FakeServer.instances[-1]
            self.assertNotIn("--no-disk", srv.options)
            self.assertIn("--disk", srv.options)
            self.assertIn(str(fa_path.resolve()), srv.options)
            self.assertIn("--diskb", srv.options)
            self.assertIn(str(fb_path.resolve()), srv.options)
            manager.close_session(str(started["session_id"]))

            # 2. Passing floppy_b only preserves --no-disk for drive A and mounts --diskb.
            started_b = manager.start_session(profile="emutos-st", floppy_b=src_b)
            self.assertIsNone(started_b["floppy_a"])
            self.assertIsNotNone(started_b["floppy_b"])
            srv_b = FakeServer.instances[-1]
            self.assertIn("--no-disk", srv_b.options)
            self.assertIn("--diskb", srv_b.options)
            manager.close_session(str(started_b["session_id"]))

            # 3. Explicit conflict floppy_a + no_disk=True and missing floppy fail cleanly.
            with self.assertRaisesRegex(ValueError, "no_disk"):
                manager.start_session(profile="emutos-st", floppy_a=src_a, no_disk=True)
            with self.assertRaisesRegex(ValueError, "--no-disk"):
                manager.start_session(
                    profile="emutos-st", floppy_a=src_a, extra_options=["--no-disk"]
                )
            with self.assertRaises(FileNotFoundError):
                manager.start_session(profile="emutos-st", floppy_a=self.root / "missing.st")

            # 4. Long valid floppy filename (~248 bytes) succeeds without hitting NAME_MAX.
            long_src = self.root / (("f" * 245) + ".st")
            long_src.write_bytes(b"long-bytes")
            started_long = manager.start_session(profile="emutos-st", floppy_a=long_src)
            long_clone = Path(str(started_long["floppy_a"]))
            self.assertLessEqual(len(long_clone.name.encode("utf-8")), 255)
            self.assertEqual(long_clone.suffix, ".st")
            self.assertEqual(long_clone.read_bytes(), b"long-bytes")
            manager.close_session(str(started_long["session_id"]))

            # 5. Raw read-only --disk / --diskb mounts are reported instead of appearing empty.
            started_ro = manager.start_session(
                profile="emutos-st",
                extra_options=["--disk", str(src_a), "--diskb", str(src_b), "--disk-ro"],
            )
            self.assertEqual(started_ro["floppy_a"], str(src_a.resolve()))
            self.assertEqual(started_ro["floppy_b"], str(src_b.resolve()))
            manager.close_session(str(started_ro["session_id"]))

            # Trailing --no-disk clears a preceding raw --disk mount.
            started_ro_cleared = manager.start_session(
                profile="emutos-st",
                extra_options=["--disk", str(src_a), "--no-disk", "--disk-ro"],
            )
            self.assertIsNone(started_ro_cleared["floppy_a"])
            manager.close_session(str(started_ro_cleared["session_id"]))
        finally:
            manager.shutdown()


if __name__ == "__main__":
    unittest.main()
