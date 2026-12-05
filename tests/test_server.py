"""Real-process regression tests for the NeoST headless server client."""

from __future__ import annotations

from pathlib import Path
import sys
import tempfile
import time
import unittest

from neost_mcp.core.common import acquire_headless, create_output, resolve_rom
from neost_mcp.core.screen import ppm_to_png_bytes
from neost_mcp.core.server import (
    NeoSTError,
    NeoSTServer,
    NeoSTTransportError,
    Observation,
    WaitTimeoutError,
    normalize_mouse_button,
)


def installed_neost() -> tuple[Path, Path]:
    binary, app_root = acquire_headless()
    rom = resolve_rom(None, app_root)
    return binary, rom


class ObservationUnitTests(unittest.TestCase):
    def test_observation_to_dict(self):
        obs = Observation(
            frame=42,
            screen="0123456789abcdef",
            ram="fedcba9876543210",
            probes=(("hz", "00000032"),),
        )
        self.assertEqual(obs.to_dict(), {
            "frame": 42,
            "screen": "0123456789abcdef",
            "ram": "fedcba9876543210",
            "probes": {"hz": "00000032"},
        })

    def test_blocked_pipe_write_respects_command_timeout_and_reaps_child(self):
        with tempfile.TemporaryDirectory(prefix="neost-pipe-timeout-") as directory:
            root = Path(directory)
            output = create_output(None, parent=root, prefix="artifacts")
            fake_server = root / "stalled_server.py"
            fake_server.write_text(
                "import sys, time\n"
                "line = sys.stdin.readline()\n"
                "if line.strip() == 'hello':\n"
                "    sys.stdout.write('ok fake-1.0\\n')\n"
                "    sys.stdout.flush()\n"
                "time.sleep(30)\n",
                encoding="utf-8",
            )
            server = NeoSTServer(
                sys.executable,
                root / "unused.rom",
                output,
                options=(str(fake_server),),
                timeout=5.0,
            )
            proc = server._proc
            assert proc is not None
            # Payload > Linux default 64 KiB pipe buffer so a blocking write hangs.
            large_script = "." * 300_000
            started = time.monotonic()
            with self.assertRaises(NeoSTTransportError):
                server.play(large_script, timeout=0.2)
            elapsed = time.monotonic() - started
            self.assertLess(elapsed, 2.0)
            self.assertTrue(server.closed)
            self.assertFalse(server.alive)
            self.assertIsNotNone(proc.poll())

    def test_alive_becomes_false_when_child_crashes_externally(self):
        with tempfile.TemporaryDirectory(prefix="neost-crash-") as directory:
            root = Path(directory)
            output = create_output(None, parent=root, prefix="artifacts")
            fake_server = root / "crash_server.py"
            fake_server.write_text(
                "import sys, time\n"
                "line = sys.stdin.readline()\n"
                "if line.strip() == 'hello':\n"
                "    sys.stdout.write('ok fake-1.0\\n')\n"
                "    sys.stdout.flush()\n"
                "time.sleep(30)\n",
                encoding="utf-8",
            )
            server = NeoSTServer(
                sys.executable,
                root / "unused.rom",
                output,
                options=(str(fake_server),),
                timeout=5.0,
            )
            try:
                self.assertTrue(server.alive)
                self.assertIsNone(server.exit_code)
                assert server._proc is not None
                server._proc.kill()
                server._proc.wait(timeout=2.0)
                self.assertFalse(server.alive)
                self.assertIsNotNone(server.exit_code)
            finally:
                server._terminate()

    def test_run_until_and_run_until_stable_logic(self):
        class StubServer:
            _remaining_timeout = staticmethod(NeoSTServer._remaining_timeout)
            run_until = NeoSTServer.run_until
            run_until_stable = NeoSTServer.run_until_stable
            run_until_change = NeoSTServer.run_until_change

            def __init__(self, screens: list[str]):
                self._screens = screens
                self.frame = 0
                self.calls: list[int] = []
                self.observe_timeouts: list[float | None] = []

            def _obs(self) -> Observation:
                idx = min(len(self.calls), len(self._screens) - 1)
                return Observation(frame=self.frame, screen=self._screens[idx])

            def observe(self, timeout=None) -> Observation:
                self.observe_timeouts.append(timeout)
                return self._obs()

            def run_frames(self, count: int, timeout=None) -> Observation:
                self.calls.append(count)
                self.frame += count
                return self._obs()

        # Already satisfied on observe() -> 0 frames advanced.
        s0 = StubServer(["aaaa" * 4])
        obs = s0.run_until(lambda o: o.screen == "aaaa" * 4, step=10, max_frames=50)
        self.assertEqual(obs.frame, 0)
        self.assertEqual(s0.calls, [])

        # Advances in chunks until predicate matches, clamping trailing chunk.
        s1 = StubServer(["0000" * 4, "1111" * 4, "2222" * 4])
        obs1 = s1.run_until(lambda o: o.screen == "2222" * 4, step=15, max_frames=25)
        self.assertEqual(obs1.frame, 25)
        self.assertEqual(s1.calls, [15, 10])

        # Predicate never satisfied raises TimeoutError.
        s2 = StubServer(["0000" * 4])
        with self.assertRaisesRegex(TimeoutError, "not satisfied"):
            s2.run_until(lambda o: False, step=10, max_frames=25)
        self.assertEqual(s2.calls, [10, 10, 5])

        # run_until_stable resets on changes and requires stable_steps full chunks.
        s3 = StubServer(["a" * 16, "b" * 16, "b" * 16, "c" * 16, "c" * 16, "c" * 16])
        stable_obs = s3.run_until_stable(step=15, stable_steps=2, max_frames=200)
        self.assertEqual(stable_obs.screen, "c" * 16)
        self.assertEqual(stable_obs.frame, 75)
        self.assertEqual(s3.calls, [15, 15, 15, 15, 15])

        # Short trailing partial chunk (< step) must not count as a stable step.
        s4 = StubServer(["a" * 16, "a" * 16, "a" * 16])
        with self.assertRaisesRegex(TimeoutError, "did not stabilize"):
            s4.run_until_stable(step=15, stable_steps=2, max_frames=20)
        self.assertEqual(s4.calls, [15, 5])

        # Invalid arguments rejected upfront.
        with self.assertRaises(TypeError):
            s0.run_until("not-callable")  # type: ignore[arg-type]
        with self.assertRaises(ValueError):
            s0.run_until_stable(step=0)
        with self.assertRaises(ValueError):
            s0.run_until_stable(stable_steps=0)

        # run_until_change returns as soon as screen differs from starting frame.
        s5 = StubServer(["a" * 16, "a" * 16, "b" * 16])
        changed_obs = s5.run_until_change(step=15, max_frames=100)
        self.assertEqual(changed_obs.screen, "b" * 16)
        self.assertEqual(changed_obs.frame, 30)
        self.assertEqual(s5.calls, [15, 15])

        # run_until_change raises TimeoutError when screen never changes.
        s6 = StubServer(["a" * 16])
        with self.assertRaisesRegex(TimeoutError, "did not change"):
            s6.run_until_change(step=10, max_frames=25)
        self.assertEqual(s6.calls, [10, 10, 5])

        with self.assertRaises(ValueError):
            s0.run_until_change(step=0)
        with self.assertRaises(ValueError):
            s0.run_until_change(max_frames=-1)

        # Overall timeout is passed down to the initial observe() call.
        s7 = StubServer(["a" * 16, "b" * 16])
        s7.run_until_change(step=15, max_frames=30, timeout=2.5)
        self.assertEqual(len(s7.observe_timeouts), 1)
        assert s7.observe_timeouts[0] is not None
        self.assertGreater(s7.observe_timeouts[0], 0.0)
        self.assertLessEqual(s7.observe_timeouts[0], 2.5)

    def test_run_until_change_budgets_initial_observe_against_overall_timeout(self):
        with tempfile.TemporaryDirectory(prefix="neost-observe-timeout-") as directory:
            root = Path(directory)
            output = create_output(None, parent=root, prefix="artifacts")
            fake_server = root / "stalled_observe.py"
            fake_server.write_text(
                "import sys, time\n"
                "line = sys.stdin.readline()\n"
                "if line.strip() == 'hello':\n"
                "    sys.stdout.write('ok fake-1.0\\n')\n"
                "    sys.stdout.flush()\n"
                "# Stall forever on the next command (observe)\n"
                "time.sleep(30)\n",
                encoding="utf-8",
            )
            server = NeoSTServer(
                sys.executable,
                root / "unused.rom",
                output,
                options=(str(fake_server),),
                timeout=10.0,
            )
            proc = server._proc
            assert proc is not None
            started = time.monotonic()
            with self.assertRaises(NeoSTTransportError):
                server.run_until_change(step=15, max_frames=2000, timeout=0.2)
            elapsed = time.monotonic() - started
            self.assertLess(elapsed, 2.0)
            self.assertTrue(server.closed)
            self.assertIsNotNone(proc.poll())

    def test_normalize_mouse_button(self):
        self.assertEqual(normalize_mouse_button(1), 1)
        self.assertEqual(normalize_mouse_button(2), 2)
        self.assertEqual(normalize_mouse_button(3), 3)
        self.assertEqual(normalize_mouse_button("left"), 1)
        self.assertEqual(normalize_mouse_button(" RIGHT "), 2)
        self.assertEqual(normalize_mouse_button("Both"), 3)
        for bad in (0, 4, -1, True, False, "", "middle", None):
            with self.subTest(button=bad):
                with self.assertRaises(ValueError):
                    normalize_mouse_button(bad)  # type: ignore[arg-type]

    def test_click_and_drag_protocol_sequences_and_release_on_error(self):
        class RecordingServer(NeoSTServer):
            def __init__(self, fail_on_run: int | None = None):
                self.events: list[tuple[str, object]] = []
                self.frame = 0
                self.fail_on_run = fail_on_run
                self.run_calls = 0

            def mouse(self, dx: int, dy: int, button: int) -> None:
                self.events.append(("mouse", (dx, dy, button)))

            def run_frames(self, frames: int, timeout: float | None = None) -> Observation:
                self.run_calls += 1
                self.events.append(("run", frames))
                if self.fail_on_run is not None and self.run_calls == self.fail_on_run:
                    raise NeoSTTransportError("boom")
                self.frame += frames
                return Observation(frame=self.frame, screen="a" * 16)

        # Multi-click (double-click) with string alias
        s1 = RecordingServer()
        obs = s1.click("left", frames=1, clicks=2, gap_frames=3)
        self.assertEqual(obs.frame, 7)
        self.assertEqual(
            s1.events,
            [
                ("mouse", (0, 0, 1)),
                ("run", 1),
                ("mouse", (0, 0, 0)),
                ("run", 1),
                ("run", 3),
                ("mouse", (0, 0, 1)),
                ("run", 1),
                ("mouse", (0, 0, 0)),
                ("run", 1),
            ],
        )

        # Click releases button if run_frames fails while held
        s2 = RecordingServer(fail_on_run=1)
        with self.assertRaises(NeoSTTransportError):
            s2.click("right", frames=1)
        self.assertEqual(s2.events[-1], ("mouse", (0, 0, 0)))

        # Drag holds button across steps, then releases
        s3 = RecordingServer()
        obs3 = s3.drag(16, -8, button="right", step=8, frames=1, hold_frames=2)
        self.assertEqual(obs3.frame, 6)
        self.assertEqual(
            s3.events,
            [
                ("mouse", (0, 0, 2)),
                ("run", 2),
                ("mouse", (8, -8, 2)),
                ("run", 1),
                ("mouse", (8, 0, 2)),
                ("run", 1),
                ("mouse", (0, 0, 0)),
                ("run", 2),
            ],
        )

        # Drag releases button if move fails mid-drag
        s4 = RecordingServer(fail_on_run=2)
        with self.assertRaises(NeoSTTransportError):
            s4.drag(16, 0, button="both", step=8, frames=1, hold_frames=1)
        self.assertEqual(s4.events[-1], ("mouse", (0, 0, 0)))

        # Validation fails before emitting any mouse event
        s5 = RecordingServer()
        for bad_call in (
            lambda: s5.click("left", clicks=0),
            lambda: s5.click("left", gap_frames=-1),
            lambda: s5.click("left", frames=0),
            lambda: s5.drag(8, 0, button="invalid"),
            lambda: s5.drag(8, 0, step=0),
            lambda: s5.drag(8, 0, hold_frames=0),
            lambda: s5.drag(8, 0, frames=-1),
        ):
            with self.assertRaises(ValueError):
                bad_call()
        self.assertEqual(s5.events, [])


class NeoSTServerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.executable, cls.rom = installed_neost()

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="neost-server-test-")
        self.root = Path(self.temp.name)
        self.output = create_output(None, parent=self.root, prefix="artifacts")
        self.server: NeoSTServer | None = None

    def tearDown(self):
        if self.server is not None and not self.server.closed:
            self.server.close()
        self.temp.cleanup()

    def start(self, **kwargs) -> NeoSTServer:
        kwargs.setdefault("timeout", 10.0)
        self.server = NeoSTServer(self.executable, self.rom, self.output, **kwargs)
        self.assertTrue(self.server.identity)
        self.assertNotIn("\n", self.server.identity)
        return self.server

    def test_protocol_operations_and_screenshot(self):
        server = self.start(timeout=60.0)
        first = server.observe()
        self.assertEqual(first.frame, 0)
        self.assertEqual(len(first.screen), 16)
        self.assertEqual(server.play(".*1200").frame, 1200)
        self.assertEqual(server.joy(0), None)
        server.key_make(0x1E)
        server.key_break(0x1E)
        server.press_key(0x1E, frames=1)
        server.chord((0x1D, 0x38), frames=1)
        server.mouse(1, -1, 0)
        self.assertEqual(len(server.peek(0, 16)), 16)
        server.probe("test", 0, 4)
        server.slots()
        image = self.root / "screen capture.ppm"
        server.screenshot(image)
        data = image.read_bytes()
        self.assertTrue(data.startswith(b"P6\n"))
        header, pixels = data.split(b"\n255\n", 1)
        self.assertRegex(header.decode("ascii"), r"^P6\n\d+ \d+$")
        dimensions = header.splitlines()[1].split()
        width, height = map(int, dimensions)
        self.assertGreater(width, 0)
        self.assertGreater(height, 0)
        self.assertEqual(len(pixels), width * height * 3)
        self.assertTrue(any(pixels))

        # Verify pure-stdlib PPM->PNG conversion works on a real NeoST capture.
        png_w, png_h, png_bytes = ppm_to_png_bytes(image)
        self.assertEqual((png_w, png_h), (width, height))
        self.assertTrue(png_bytes.startswith(b"\x89PNG\r\n\x1a\n"))

    def test_mouse_move_and_click(self):
        server = self.start()
        server.move(16, -8, step=8, frames=1)
        clicked = server.click(1, frames=1)
        self.assertEqual(clicked.frame, 4)
        double_clicked = server.click("left", frames=1, clicks=2, gap_frames=3)
        self.assertEqual(double_clicked.frame, 11)
        dragged = server.drag(16, -8, button="right", step=8, frames=1, hold_frames=1)
        self.assertEqual(dragged.frame, 15)
        with self.assertRaises(ValueError):
            server.move(8, 0, step=0)
        with self.assertRaises(ValueError):
            server.click(0)
        with self.assertRaises(ValueError):
            server.click("middle")

    def test_save_load_and_import_export_roundtrip(self):
        server = self.start()
        server.run_frames(3)
        server.save(1)
        saved = server.observe()
        saved_ram = server.peek(0, 16)
        server.run_frames(2)
        restored = server.load(1)
        self.assertEqual(restored.frame, saved.frame)
        self.assertEqual(restored.screen, saved.screen)
        self.assertEqual(server.peek(0, 16), saved_ram)
        state = self.output / "state.bin"
        server.export_state(1, state)
        self.assertTrue(state.is_file())
        server.import_state(2, state)
        imported = server.load(2)
        self.assertEqual(imported.frame, 0)
        self.assertEqual(imported.screen, saved.screen)
        self.assertEqual(server.peek(0, 16), saved_ram)

    def test_protocol_error_does_not_desynchronize_connection(self):
        server = self.start()
        with self.assertRaises(NeoSTError):
            server.insert("A", self.output / "missing.st")
        self.assertFalse(server.closed)
        self.assertEqual(server.run_frames(1).frame, 1)

    def test_timeout_is_bounded_reaps_process_and_preserves_logs(self):
        server = self.start()
        proc = server._proc
        started = time.monotonic()
        with self.assertRaises(NeoSTTransportError):
            server.run_frames(10_000_000, timeout=0.01)
        elapsed = time.monotonic() - started
        self.assertLess(elapsed, 5.0)
        self.assertTrue(server.closed)
        assert proc is not None
        self.assertIsNotNone(proc.poll())
        self.assertTrue((self.output / "protocol.log").is_file())
        self.assertTrue((self.output / "diagnostics.log").is_file())
        with self.assertRaises(NeoSTTransportError):
            server.observe()

    def test_invalid_argument_is_rejected_before_protocol_side_effect(self):
        server = self.start()
        log = self.output / "protocol.log"
        before = log.read_bytes()
        with self.assertRaises(ValueError):
            server.insert("A", Path("bad\nname.st"))
        self.assertEqual(log.read_bytes(), before)
        self.assertFalse(server.closed)

    def test_run_until_and_run_until_stable_against_real_emutos(self):
        server = self.start(timeout=60.0)
        initial = server.observe()
        changed = server.run_until_change(step=15, max_frames=600)
        self.assertGreater(changed.frame, 0)
        self.assertNotEqual(changed.screen, initial.screen)

        stable = server.run_until_stable(step=15, stable_steps=2, max_frames=2000)
        self.assertGreaterEqual(stable.frame, changed.frame + 30)
        self.assertFalse(server.closed)


if __name__ == "__main__":
    unittest.main()
