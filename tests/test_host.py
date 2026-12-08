"""Regression checks for NeoSTHost lifecycle and coordinate tracking."""

from __future__ import annotations

import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from neost_mcp.core.host import NeoSTHost
from neost_mcp.core.image import DiskImage


class FakeServer:
    instances: list["FakeServer"] = []

    def __init__(self, executable, rom, output, *, options=(), timeout=30.0,
                 slots=64, on_spawn=None):
        self.executable = executable
        self.rom = rom
        self.output = output
        self.options = list(options)
        self.timeout = timeout
        self.slots = slots
        self.closed = False
        self.moves: list[tuple[int, int]] = []
        self.clicks: list[tuple[int, int]] = []
        self.click_details: list[tuple[int, int, int, int]] = []
        self.drags: list[tuple[int, int, int, int, int, int]] = []
        self.saved: list[int] = []
        self.loaded: list[int] = []
        self.frames = 0
        self.shots: list[Path] = []
        self.screen_size: tuple[int, int] | None = None
        self.fail_on_drag = False
        FakeServer.instances.append(self)
        if on_spawn is not None:
            on_spawn(self)

    @property
    def alive(self) -> bool:
        return not self.closed

    def run_frames(self, frames, timeout=None):
        self.frames += frames
        return frames

    def screenshot(self, path):
        self.shots.append(path)
        if self.screen_size is not None:
            w, h = self.screen_size
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(f"P6\n{w} {h}\n255\n".encode("ascii") + b"\x00\x00\x00")

    def move(self, dx, dy, *, step=8, frames=1, button=0):
        self.moves.append((dx, dy))

    def click(self, button=1, *, frames=1, clicks=1, gap_frames=3):
        self.clicks.append((button, frames))
        self.click_details.append((button, frames, clicks, gap_frames))
        return frames

    def drag(self, dx, dy, *, button=1, step=8, frames=1, hold_frames=1):
        if self.fail_on_drag:
            raise RuntimeError("simulated drag failure")
        self.drags.append((dx, dy, button, step, frames, hold_frames))
        return hold_frames

    def save(self, slot):
        self.saved.append(slot)

    def load(self, slot):
        self.loaded.append(slot)
        return slot

    def press_key(self, scancode, frames=1):
        return scancode

    def chord(self, scancodes, frames=1):
        return tuple(scancodes)

    def close(self):
        self.closed = True


class HostTests(unittest.TestCase):
    def setUp(self):
        FakeServer.instances.clear()
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.patcher = mock.patch("neost_mcp.core.host.NeoSTServer", FakeServer)
        self.patcher.start()

    def tearDown(self):
        self.patcher.stop()
        self.temp.cleanup()

    def host(self, **kwargs):
        return NeoSTHost(self.root / "neost-headless", self.root / "tos.img",
                         self.root / "artifacts", **kwargs)

    def test_start_builds_media_and_auto_options(self):
        master = self.root / "master.img"
        master.write_bytes(b"disk-bytes")
        image = DiskImage.clone(master, self.root / "artifacts/disk.img",
                                partition_offset=1024)
        host = self.host(options=["--machine", "megaste"], image=image,
                         auto=r"C:\AUTO\BOOT.PRG", slots=16)
        server = host.start()
        self.assertIs(server, host.start())
        self.assertEqual(server.slots, 16)
        self.assertEqual(server.options[:2], ["--machine", "megaste"])
        self.assertIn("--acsi", server.options)
        self.assertIn(str(image.path.resolve()), server.options)
        self.assertIn("--gemdos", server.options)
        self.assertIn("--auto", server.options)

    def test_uncloned_or_external_disk_image_is_rejected(self):
        master = self.root / "master.img"
        master.write_bytes(b"master")
        # Uncloned DiskImage even inside session dir is rejected.
        in_session_uncloned = self.root / "artifacts/uncloned.img"
        in_session_uncloned.parent.mkdir(parents=True, exist_ok=True)
        in_session_uncloned.write_bytes(b"copy")
        with self.assertRaisesRegex(ValueError, "cloned DiskImage"):
            self.host(image=DiskImage(in_session_uncloned, 1024))

        # Cloned image outside session output directory is rejected.
        external_clone = DiskImage.clone(master, self.root / "elsewhere.img")
        with self.assertRaisesRegex(ValueError, "session output directory"):
            self.host(image=external_clone)

        # Symlink inside session output pointing outside is rejected.
        symlink = self.root / "artifacts/symlink.img"
        symlink.symlink_to(master)
        with self.assertRaisesRegex(ValueError, "session output directory"):
            self.host(image=DiskImage(symlink, 1024, cloned_from=master))

        # Hardlink inside session output pointing to master is rejected.
        hardlink = self.root / "artifacts/hardlink.img"
        os.link(master, hardlink)
        with self.assertRaisesRegex(ValueError, "hardlinked"):
            self.host(image=DiskImage(hardlink, 1024, cloned_from=master))

    def test_raw_disk_mount_options_are_rejected(self):
        bad_option_lists = [
            ["--acsi", str(self.root / "master.img")],
            [f"--acsi={self.root / 'master.img'}"],
            ["--hd", str(self.root / "master.img")],
            ["--sd1", str(self.root / "master.img")],
            ["--sd2", str(self.root / "master.img")],
            ["--from-cfg", str(self.root / "neost.cfg")],
            ["--usb1", f"disk:{self.root / 'master.img'}"],
            [f"--usb2=disk:{self.root / 'master.img'}"],
            ["--disk", str(self.root / "game.st")],
            [f"--disk={self.root / 'game.st'}"],
            ["--diskb", str(self.root / "diskb.st")],
            ["--disk-at", "100", str(self.root / "swap.st")],
        ]
        for bad_opts in bad_option_lists:
            with self.subTest(options=bad_opts):
                with self.assertRaises(ValueError):
                    self.host(options=bad_opts)

        # Read-only USB disk and read-only floppy options remain permitted.
        host = self.host(options=[
            "--usb1", f"disk-ro:{self.root / 'master.img'}",
            "--disk", str(self.root / "game.st"),
            "--diskb", str(self.root / "diskb.st"),
            "--disk-ro",
        ])
        self.assertIn("--disk-ro", host.base_options)

    def test_mutated_options_or_image_before_start_are_rejected(self):
        host = self.host()
        host.base_options.extend(["--acsi", str(self.root / "master.img")])
        with self.assertRaisesRegex(ValueError, "--acsi"):
            host.start()

        host2 = self.host()
        host2.image = DiskImage(self.root / "master.img")
        with self.assertRaisesRegex(ValueError, "cloned DiskImage"):
            host2.start()

    def test_prepare_image_rejects_escaping_session_directory(self):
        source = self.root / "master.img"
        source.write_bytes(b"disk-bytes")
        host = self.host()
        with self.assertRaisesRegex(ValueError, "destination_name"):
            host.prepare_image(source, destination_name="../escaped.img")

    def test_move_to_rejects_out_of_bounds_coordinates(self):
        with self.host(options=["--machine", "st"]) as host:
            host.calibrate_mouse((640, 400))
            host.move_to(100, 50)
            before_moves = list(host.server.moves)
            for bad_x, bad_y in [(-1, 50), (640, 50), (100, -1), (100, 400), (True, 10)]:
                with self.subTest(target=(bad_x, bad_y)):
                    with self.assertRaises(ValueError):
                        host.move_to(bad_x, bad_y)
            self.assertEqual(host.server.moves, before_moves)
            self.assertEqual(host.mouse_position, (100, 50))

    def test_gemdos_can_be_disabled(self):
        host = self.host(options=["--machine", "st", "--no-disk"], enable_gemdos=False)
        server = host.start()
        self.assertIsNone(host.guest_root)
        self.assertNotIn("--gemdos", server.options)

    def test_coordinate_tracking_and_context_manager(self):
        with self.host(options=["--machine", "st"]) as host:
            self.assertIsNone(host.mouse_position)
            origin = host.calibrate_mouse((640, 400))
            self.assertEqual(origin, (0, 399))
            host.move_to(100, 50)
            self.assertEqual(host.mouse_position, (100, 50))
            host.move_rel(10, -20)
            self.assertEqual(host.mouse_position, (110, 30))
            host.click()
            host.screenshot("frame.ppm")
            host.save_state(2)
            host.load_state(2)
            server = host.server
        self.assertEqual(server.moves, [(-640, 400), (100, -349), (10, -20)])
        self.assertEqual(server.clicks, [(1, 1)])
        self.assertEqual(server.saved, [2])
        self.assertEqual(server.loaded, [2])
        self.assertTrue(server.closed)
        self.assertIn(self.root / "artifacts/frame.ppm", server.shots)
        self.assertEqual(list((self.root / "artifacts").glob(".calibrate-probe-*")), [])

    def test_prepare_image_clones_and_optionally_verifies_paths(self):
        source = self.root / "master.img"
        source.write_bytes(b"disk-bytes")
        host = self.host()
        with mock.patch.object(DiskImage, "require_paths") as req:
            image = host.prepare_image(source, require_paths=["::/AUTO"])
        self.assertEqual(image.path, (self.root / "artifacts/disk.img").resolve())
        self.assertEqual(image.path.read_bytes(), b"disk-bytes")
        req.assert_called_once_with(["::/AUTO"])

    def test_prepare_image_canonicalizes_path_under_symlinked_root(self):
        real_dir = self.root / "real"
        real_dir.mkdir()
        link_dir = self.root / "var-link"
        link_dir.symlink_to(real_dir, target_is_directory=True)
        source = link_dir / "master.img"
        source.write_bytes(b"disk-bytes")
        host = NeoSTHost(
            link_dir / "neost-headless",
            link_dir / "tos.img",
            link_dir / "artifacts",
        )
        with mock.patch.object(DiskImage, "require_paths") as req:
            image = host.prepare_image(source, require_paths=["::/AUTO"])
        self.assertEqual(image.path, (link_dir / "artifacts/disk.img").resolve())
        self.assertEqual(image.path.read_bytes(), b"disk-bytes")
        req.assert_called_once_with(["::/AUTO"])

    def test_image_must_be_prepared_before_start(self):
        host = self.host()
        host.start()
        with self.assertRaisesRegex(RuntimeError, "before starting"):
            host.prepare_image(self.root / "source.img")
        with self.assertRaisesRegex(RuntimeError, "before starting"):
            host.prepare_floppy("A", self.root / "disk.st")

    def test_prepare_floppy_clones_into_session_and_builds_start_options(self):
        src_a = self.root / "boot.st"
        src_b = self.root / "data.st"
        src_a.write_bytes(b"floppy-a")
        src_b.write_bytes(b"floppy-b")

        host = self.host(options=["--machine", "st"])
        fa = host.prepare_floppy("a", src_a)
        fb = host.prepare_floppy("B", src_b)
        self.assertEqual(fa.path.parent, (self.root / "artifacts/floppies").resolve())
        self.assertEqual(fb.path.parent, (self.root / "artifacts/floppies").resolve())
        self.assertEqual(fa.path.read_bytes(), b"floppy-a")
        self.assertEqual(fb.path.read_bytes(), b"floppy-b")

        server = host.start()
        self.assertIn("--disk", server.options)
        self.assertIn(str(fa.path.resolve()), server.options)
        self.assertIn("--diskb", server.options)
        self.assertIn(str(fb.path.resolve()), server.options)

        # Reject invalid drive, missing file, escaping destination, and --no-disk conflict.
        host2 = NeoSTHost(
            self.root / "neost-headless",
            self.root / "tos.img",
            self.root / "artifacts2",
            options=["--no-disk"],
        )
        with self.assertRaisesRegex(ValueError, "drive must be"):
            host2.prepare_floppy("C", src_a)
        with self.assertRaises(FileNotFoundError):
            host2.prepare_floppy("A", self.root / "missing.st")
        with self.assertRaisesRegex(ValueError, "destination_name"):
            host2.prepare_floppy("A", src_a, destination_name="../escape.st")
        host2.prepare_floppy("A", src_a)
        with self.assertRaisesRegex(ValueError, "--no-disk"):
            host2.start()

        # Uncloned floppy injected via constructor or attribute mutation is rejected.
        uncloned_file = self.root / "artifacts/uncloned.st"
        uncloned_file.parent.mkdir(parents=True, exist_ok=True)
        uncloned_file.write_bytes(b"raw")
        with self.assertRaisesRegex(ValueError, "cloned DiskImage"):
            self.host(floppy_a=DiskImage(uncloned_file, 0))

        # Long valid source filenames (~248 bytes) stay within 255-byte NAME_MAX and keep extension.
        long_src = self.root / (("x" * 245) + ".st")
        long_src.write_bytes(b"long-floppy")
        host3 = NeoSTHost(
            self.root / "neost-headless",
            self.root / "tos.img",
            self.root / "artifacts3",
        )
        fl = host3.prepare_floppy("A", long_src)
        self.assertLessEqual(len(fl.path.name.encode("utf-8")), 255)
        self.assertEqual(fl.path.suffix, ".st")
        self.assertEqual(fl.path.read_bytes(), b"long-floppy")

    def test_move_to_requires_calibration_when_auto_calibrate_disabled(self):
        host = self.host()
        host.start()
        with self.assertRaisesRegex(RuntimeError, "calibrate_mouse"):
            host.move_to(1, 1, auto_calibrate=False)
        with self.assertRaisesRegex(RuntimeError, "calibrate_mouse"):
            host.drag(1, 1, 10, 10, auto_calibrate=False)

    def test_lazy_auto_calibration_probes_live_ppm_dimensions(self):
        with self.host() as host:
            host.server.screen_size = (320, 200)
            pos = host.move_to(100, 50)
            self.assertEqual(pos, (100, 50))
            self.assertEqual(host.screen_size, (320, 200))
            self.assertEqual(host.mouse_position, (100, 50))
            self.assertEqual(host.server.moves, [(-320, 200), (100, -149)])
            # Temporary probe screenshot is cleaned up.
            self.assertEqual(list((self.root / "artifacts").glob(".calibrate-probe-*")), [])

    def test_auto_calibration_preserves_existing_probe_filename(self):
        with self.host() as host:
            sentinel = self.root / "artifacts/.calibrate-probe.ppm"
            sentinel.write_bytes(b"keep-me")
            host.server.screen_size = (320, 200)
            host.calibrate_mouse()
            host.move_to(10, 10)
            self.assertEqual(sentinel.read_bytes(), b"keep-me")
            self.assertEqual(list((self.root / "artifacts").glob(".calibrate-probe-*")), [])

    def test_mode_switch_without_screenshot_recalibrates_on_move_click_and_drag(self):
        with self.host() as host:
            host.server.screen_size = (640, 400)
            host.calibrate_mouse((640, 400))
            host.move_to(100, 50)
            self.assertEqual(host.calibration_count, 1)
            self.assertEqual(host.mouse_position, (100, 50))

            # Guest switches to 320x200 with NO intervening screenshot.
            host.server.screen_size = (320, 200)
            before_moves = list(host.server.moves)
            # Coordinates valid in 640x400 but outside 320x200 must be rejected immediately.
            with self.assertRaisesRegex(ValueError, "outside screen bounds"):
                host.move_to(500, 50)
            self.assertEqual(host.server.moves, before_moves)
            self.assertIsNone(host.mouse_position)

            # Valid target in 320x200 triggers re-calibration and moves from (0, 199).
            pos = host.move_to(100, 50)
            self.assertEqual(pos, (100, 50))
            self.assertEqual(host.screen_size, (320, 200))
            self.assertEqual(host.calibration_count, 2)
            self.assertEqual(host.server.moves[-2:], [(-320, 200), (100, -149)])

            # Switch to 640x200 without screenshot; click re-calibrates automatically.
            host.server.screen_size = (640, 200)
            host.click(400, 100, button="left")
            self.assertEqual(host.screen_size, (640, 200))
            self.assertEqual(host.mouse_position, (400, 100))
            self.assertEqual(host.calibration_count, 3)
            self.assertEqual(host.server.moves[-2:], [(-640, 200), (400, -99)])

            # Switch to 320x200 without screenshot; auto_calibrate=False raises instead of using stale tracking.
            host.server.screen_size = (320, 200)
            before_drag_moves = list(host.server.moves)
            with self.assertRaisesRegex(RuntimeError, "calibrate_mouse"):
                host.drag(20, 30, 60, 70, auto_calibrate=False)
            self.assertEqual(host.server.moves, before_drag_moves)
            self.assertIsNone(host.mouse_position)

            # Re-trying drag with auto_calibrate=True re-calibrates at 320x200 and drags.
            host.drag(20, 30, 60, 70, auto_calibrate=True)
            self.assertEqual(host.screen_size, (320, 200))
            self.assertEqual(host.mouse_position, (60, 70))
            self.assertEqual(host.calibration_count, 4)

    def test_max_frames_enforced_for_full_calibration_move_click_and_drag(self):
        with self.host() as host:
            host.server.screen_size = (640, 400)
            # Auto-detected calibration sweep is 80 frames (640 / 8).
            with self.assertRaisesRegex(ValueError, "calibration sweep frames"):
                host.calibrate_mouse(max_frames=79)
            self.assertEqual(host.server.moves, [])

            # Uncalibrated move_to(320, 0): sweep 80 + move (dx=320, dy=-399 -> 50 steps) = 130 frames.
            with self.assertRaisesRegex(ValueError, "mouse move frames"):
                host.move_to(320, 0, max_frames=129)
            self.assertEqual(host.server.moves, [])

            # Uncalibrated click(320, 0): sweep 80 + move 50 + click 2 = 132 frames.
            with self.assertRaisesRegex(ValueError, "click frames"):
                host.click(320, 0, clicks=1, frames=1, max_frames=131)
            self.assertEqual(host.server.moves, [])
            self.assertEqual(host.server.clicks, [])

            # Uncalibrated drag(320, 0, 328, 0): sweep 80 + move 50 + drag (hold 2 + 1 step) = 133 frames.
            with self.assertRaisesRegex(ValueError, "drag frames"):
                host.drag(320, 0, 328, 0, step=8, frames=1, hold_frames=1, max_frames=132)
            self.assertEqual(host.server.moves, [])
            self.assertEqual(host.server.drags, [])

            # Exact budget succeeds.
            host.drag(320, 0, 328, 0, step=8, frames=1, hold_frames=1, max_frames=133)
            self.assertEqual(host.mouse_position, (328, 0))

    def test_resolution_change_and_load_state_invalidate_mouse_tracking(self):
        with self.host() as host:
            host.server.screen_size = (640, 400)
            host.calibrate_mouse((640, 400))
            host.move_to(100, 50)
            self.assertEqual(host.mouse_position, (100, 50))

            # Same resolution keeps calibration intact.
            host.screenshot("same.ppm")
            self.assertEqual(host.mouse_position, (100, 50))
            self.assertEqual(host.screen_size, (640, 400))

            # Resolution switch invalidates cached tracking.
            host.server.screen_size = (640, 200)
            host.screenshot("med.ppm")
            self.assertIsNone(host.mouse_position)
            self.assertIsNone(host.screen_size)

            # Next absolute click lazily re-calibrates for 640x200 and forwards button/clicks.
            host.click(200, 100, button="right", frames=2, clicks=2, gap_frames=4)
            self.assertEqual(host.screen_size, (640, 200))
            self.assertEqual(host.mouse_position, (200, 100))
            self.assertEqual(host.server.click_details[-1], (2, 2, 2, 4))

            # load_state also invalidates cached mouse position & screen size.
            host.load_state(1)
            self.assertIsNone(host.mouse_position)
            self.assertIsNone(host.screen_size)

    def test_drag_validates_endpoints_before_moving_and_tracks_position(self):
        with self.host() as host:
            host.server.screen_size = (320, 200)
            # Out-of-bounds destination fails BEFORE calibrating or moving.
            with self.assertRaisesRegex(ValueError, "outside screen bounds"):
                host.drag(10, 10, 400, 10)
            self.assertEqual(host.server.moves, [])
            self.assertIsNone(host.mouse_position)

            # Valid drag auto-calibrates, moves to start, drags, and updates cursor.
            host.drag(20, 30, 60, 70, button="left", step=4, frames=2, hold_frames=3)
            self.assertEqual(host.screen_size, (320, 200))
            self.assertEqual(host.server.moves, [(-320, 200), (20, -169)])
            self.assertEqual(host.server.drags, [(40, 40, 1, 4, 2, 3)])
            self.assertEqual(host.mouse_position, (60, 70))

            # Out-of-bounds drag while calibrated does not move to start.
            before_moves = list(host.server.moves)
            with self.assertRaisesRegex(ValueError, "outside calibrated screen bounds"):
                host.drag(10, 10, 10, 250)
            self.assertEqual(host.server.moves, before_moves)
            self.assertEqual(host.mouse_position, (60, 70))

            # Mid-drag failure invalidates tracked mouse position.
            host.server.fail_on_drag = True
            with self.assertRaisesRegex(RuntimeError, "simulated drag failure"):
                host.drag(10, 10, 30, 30)
            self.assertIsNone(host.mouse_position)

    def test_click_validates_button_before_moving(self):
        with self.host() as host:
            host.calibrate_mouse((640, 400))
            before_moves = list(host.server.moves)
            with self.assertRaisesRegex(ValueError, "invalid mouse button"):
                host.click(100, 50, button="middle")
            self.assertEqual(host.server.moves, before_moves)

    def test_click_requires_both_coordinates(self):
        host = self.host()
        host.start()
        with self.assertRaisesRegex(ValueError, "both x and y"):
            host.click(10)


if __name__ == "__main__":
    unittest.main()
