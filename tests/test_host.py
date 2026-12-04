"""Regression checks for NeoSTHost lifecycle and coordinate tracking."""

from __future__ import annotations

from pathlib import Path
import tempfile
import unittest
from unittest import mock

from neost_mcp.core.host import NeoSTHost
from neost_mcp.core.image import DiskImage


class FakeServer:
    instances: list["FakeServer"] = []

    def __init__(self, executable, rom, output, *, options=(), timeout=30.0, slots=64):
        self.executable = executable
        self.rom = rom
        self.output = output
        self.options = list(options)
        self.timeout = timeout
        self.slots = slots
        self.closed = False
        self.moves: list[tuple[int, int]] = []
        self.clicks: list[tuple[int, int]] = []
        self.saved: list[int] = []
        self.loaded: list[int] = []
        self.frames = 0
        self.shots: list[Path] = []
        FakeServer.instances.append(self)

    def run_frames(self, frames, timeout=None):
        self.frames += frames
        return frames

    def screenshot(self, path):
        self.shots.append(path)

    def move(self, dx, dy, *, step=8, frames=1):
        self.moves.append((dx, dy))

    def click(self, button=1, *, frames=1):
        self.clicks.append((button, frames))
        return frames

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
        image = DiskImage(self.root / "disk.img", 1024)
        host = self.host(options=["--machine", "megaste"], image=image,
                         auto=r"C:\AUTO\BOOT.PRG", slots=16)
        server = host.start()
        self.assertIs(server, host.start())
        self.assertEqual(server.slots, 16)
        self.assertEqual(server.options[:2], ["--machine", "megaste"])
        self.assertIn("--acsi", server.options)
        self.assertIn(str(image.path), server.options)
        self.assertIn("--gemdos", server.options)
        self.assertIn("--auto", server.options)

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
        self.assertEqual(server.shots, [self.root / "artifacts/frame.ppm"])

    def test_prepare_image_clones_and_optionally_verifies_paths(self):
        source = self.root / "master.img"
        source.write_bytes(b"disk-bytes")
        host = self.host()
        with mock.patch.object(DiskImage, "require_paths") as req:
            image = host.prepare_image(source, require_paths=["::/AUTO"])
        self.assertEqual(image.path, self.root / "artifacts/disk.img")
        self.assertEqual(image.path.read_bytes(), b"disk-bytes")
        req.assert_called_once_with(["::/AUTO"])

    def test_image_must_be_prepared_before_start(self):
        host = self.host()
        host.start()
        with self.assertRaisesRegex(RuntimeError, "before starting"):
            host.prepare_image(self.root / "source.img")

    def test_move_to_requires_calibration(self):
        host = self.host()
        host.start()
        with self.assertRaisesRegex(RuntimeError, "calibrate_mouse"):
            host.move_to(1, 1)

    def test_click_requires_both_coordinates(self):
        host = self.host()
        host.start()
        with self.assertRaisesRegex(ValueError, "both x and y"):
            host.click(10)


if __name__ == "__main__":
    unittest.main()
