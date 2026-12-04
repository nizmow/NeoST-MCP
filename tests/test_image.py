"""Regression checks for disposable disk image helpers."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
import os
import tempfile
import threading
import unittest
from unittest import mock

from neost_mcp.core.image import DiskImage, MagiCImage, validate_guest_path


class DiskImageTests(unittest.TestCase):
    def test_magic_image_alias_matches_disk_image(self):
        self.assertIs(MagiCImage, DiskImage)

    def test_clone_falls_back_when_reflink_is_unsupported(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "source.img"
            destination = root / "clone.img"
            source.write_bytes(b"disk")
            failure = SimpleNamespace(returncode=1, stdout="reflink unsupported")
            with mock.patch("neost_mcp.core.image.run", return_value=failure):
                image = DiskImage.clone(source, destination)
            self.assertEqual(image.path, destination)
            self.assertTrue(image.is_clone)
            self.assertEqual(image.cloned_from, source.resolve())
            self.assertEqual(destination.read_bytes(), b"disk")

    def test_clone_rejects_same_file_without_deleting_source(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "master.img"
            source.write_bytes(b"precious-master")
            symlink = root / "link.img"
            symlink.symlink_to(source)
            hardlink = root / "hard.img"
            os.link(source, hardlink)

            for target in (source, symlink, hardlink):
                with self.assertRaisesRegex(ValueError, "differ from source"):
                    DiskImage.clone(source, target)
            self.assertEqual(source.read_bytes(), b"precious-master")

    def test_clone_failure_preserves_existing_destination_and_cleans_temp_dir(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "source.img"
            destination = root / "existing.img"
            source.write_bytes(b"source-data")
            destination.write_bytes(b"keep-me")
            failure = SimpleNamespace(returncode=1, stdout="cp failed")
            with (
                mock.patch("neost_mcp.core.image.run", return_value=failure),
                mock.patch("neost_mcp.core.image.shutil.copy2", side_effect=OSError("disk full")),
            ):
                with self.assertRaisesRegex(RuntimeError, "could not clone"):
                    DiskImage.clone(source, destination, overwrite=True)
            self.assertEqual(destination.read_bytes(), b"keep-me")
            self.assertEqual(source.read_bytes(), b"source-data")
            self.assertEqual(list(root.glob(".neost-clone-*")), [])

    def test_clone_does_not_overwrite_existing_or_raced_destination(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source_a = root / "source_a.img"
            source_b = root / "source_b.img"
            destination = root / "shared.img"
            source_a.write_bytes(b"winner-data")
            source_b.write_bytes(b"loser-data")

            # Synchronize two concurrent clone() calls right before os.link().
            barrier = threading.Barrier(2)
            real_link = os.link

            def synced_link(src, dst):
                barrier.wait(timeout=5.0)
                return real_link(src, dst)

            outcomes: list[object] = []

            def worker(src: Path):
                try:
                    img = DiskImage.clone(src, destination, overwrite=False)
                    outcomes.append(("ok", src.name, img))
                except FileExistsError as error:
                    outcomes.append(("exists", src.name, error))

            with mock.patch("neost_mcp.core.image.os.link", side_effect=synced_link):
                t1 = threading.Thread(target=worker, args=(source_a,))
                t2 = threading.Thread(target=worker, args=(source_b,))
                t1.start()
                t2.start()
                t1.join(timeout=5.0)
                t2.join(timeout=5.0)

            kinds = sorted(item[0] for item in outcomes)
            self.assertEqual(kinds, ["exists", "ok"])
            winner_name = next(item[1] for item in outcomes if item[0] == "ok")
            expected = b"winner-data" if winner_name == "source_a.img" else b"loser-data"
            self.assertEqual(destination.read_bytes(), expected)
            self.assertEqual(destination.stat().st_nlink, 1)

    def test_guest_path_must_target_selected_image_namespace(self):
        with tempfile.TemporaryDirectory() as directory:
            local = Path(directory) / "APP.PRG"
            local.write_bytes(b"bin")
            img = DiskImage(Path(directory) / "disk.img", 1024)
            bad_paths = [
                "a:/AUTO/APP.PRG",
                "c:/FOO.TXT",
                "/tmp/host.txt",
                "APP.PRG",
                "-i",
                "::/bad\nname",
                "",
            ]
            for bad in bad_paths:
                with self.subTest(guest=bad):
                    with self.assertRaises(ValueError):
                        img.mkdir(bad)
                    with self.assertRaises(ValueError):
                        img.copy_in(local, bad)
                    with self.assertRaises(ValueError):
                        img.remove(bad)
                    with self.assertRaises(ValueError):
                        img.list_dir(bad)

            # Mutating root directly via mkdir/remove/copy_out is rejected.
            for root_path in ("::", "::/"):
                with self.assertRaises(ValueError):
                    img.mkdir(root_path)
                with self.assertRaises(ValueError):
                    img.remove(root_path)
                with self.assertRaises(ValueError):
                    img.copy_out(root_path, Path(directory) / "out.bin")

            # Root listing and copying into root remain valid.
            self.assertEqual(validate_guest_path("::/", allow_root=True), "::/")

    def test_copy_out_rejects_directory_and_source_image_targets(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            img_path = root / "disk.img"
            img_path.write_bytes(b"disk")
            link_path = root / "alias.img"
            link_path.symlink_to(img_path)
            img = DiskImage(img_path, 1024)

            with self.assertRaisesRegex(ValueError, "not a directory"):
                img.copy_out("::/DISK.IMG", root)
            with self.assertRaisesRegex(ValueError, "disk image itself"):
                img.copy_out("::/DISK.IMG", img_path)
            with self.assertRaisesRegex(ValueError, "disk image itself"):
                img.copy_out("::/DISK.IMG", link_path)

    def test_require_paths_checks_each_requested_entry(self):
        success = SimpleNamespace(returncode=0, stdout="")
        with mock.patch("neost_mcp.core.image.run", return_value=success) as invoke:
            DiskImage(Path("disk.img"), 1024).require_paths(["::/AUTO", "::/MAGX.INF"])
        self.assertEqual(invoke.call_count, 2)
        self.assertEqual(invoke.call_args_list[0].args[0], ["mdir", "-i", "disk.img@@1024", "::/AUTO"])
        self.assertEqual(invoke.call_args_list[1].args[0], ["mdir", "-i", "disk.img@@1024", "::/MAGX.INF"])

    def test_list_dir_returns_mdir_stdout(self):
        success = SimpleNamespace(returncode=0, stdout="AUTO <DIR>\n")
        with mock.patch("neost_mcp.core.image.run", return_value=success) as invoke:
            listing = DiskImage(Path("disk.img"), 1024).list_dir("::/")
        self.assertEqual(listing, "AUTO <DIR>\n")
        invoke.assert_called_once_with(["mdir", "-i", "disk.img@@1024", "::/"], timeout=30)

    def test_copy_in_uses_partition_selector_and_guest_path(self):
        with tempfile.TemporaryDirectory() as directory:
            local = Path(directory) / "APP.PRG"
            local.write_bytes(b"binary")
            success = SimpleNamespace(returncode=0, stdout="")
            with mock.patch("neost_mcp.core.image.run", return_value=success) as invoke:
                DiskImage(Path("disk.img"), 1024).copy_in(
                    local, "::/GEMSYS/START/APP.PRG")
            command = invoke.call_args.args[0]
            self.assertIn("disk.img@@1024", command)
            self.assertIn(str(local), command)
            self.assertIn("::/GEMSYS/START/APP.PRG", command)
            invoke.assert_called_once()

    def test_mkdir_accepts_existing_directory(self):
        existing = SimpleNamespace(returncode=1, stdout="MMD: directory exists")
        with mock.patch("neost_mcp.core.image.run", return_value=existing):
            DiskImage(Path("disk.img")).mkdir("::/SEARCHFIX")

    def test_missing_local_file_is_rejected_before_mcopy(self):
        with self.assertRaisesRegex(RuntimeError, "missing local file"):
            DiskImage(Path("disk.img")).copy_in(
                Path("missing.prg"), "::/APP.PRG")

    def test_negative_partition_offset_is_rejected(self):
        with self.assertRaises(ValueError):
            DiskImage(Path("disk.img"), -1)
        with self.assertRaises(ValueError):
            DiskImage(Path("disk.img"), True)


if __name__ == "__main__":
    unittest.main()
