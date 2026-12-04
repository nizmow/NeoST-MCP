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
        self.saved: list[int] = []
        self.loaded: list[int] = []
        self.frames = 0
        self.shots: list[Path] = []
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
