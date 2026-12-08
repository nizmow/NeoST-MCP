"""Regression checks for disposable disk image helpers."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
import os
import struct
import tempfile
import threading
import unittest
from unittest import mock

from neost_mcp.core.image import (
    DiskImage,
    MagiCImage,
    _atari_checksum_16,
    detect_partition_offset,
    validate_guest_path,
)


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

    def test_detect_partition_offset_ahdi_mbr_and_superfloppy(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)

            # 1. AHDI image with partition 0 at sector 2 (offset 1024) and partition 1 at sector 20
            ahdi_img = root / "ahdi.img"
            sec0 = bytearray(512)
            struct.pack_into(">I", sec0, 0x1C2, 100)
            # Slot 0: inactive -> skipped
            sec0[0x1C6] = 0x00
            sec0[0x1C7:0x1CA] = b"GEM"
            struct.pack_into(">II", sec0, 0x1CA, 1, 10)
            # Slot 1: active GEM at sector 2
            sec0[0x1D2] = 0x01
            sec0[0x1D3:0x1D6] = b"GEM"
            struct.pack_into(">II", sec0, 0x1D6, 2, 18)
            # Slot 2: active BGM at sector 20
            sec0[0x1DE] = 0x01
            sec0[0x1DF:0x1E2] = b"BGM"
            struct.pack_into(">II", sec0, 0x1E2, 20, 40)
            ahdi_img.write_bytes(bytes(sec0) + b"\x00" * (99 * 512))

            self.assertEqual(detect_partition_offset(ahdi_img), 1024)
            self.assertEqual(detect_partition_offset(ahdi_img, partition_index=1), 20 * 512)
            self.assertEqual(DiskImage(ahdi_img).partition_offset, 1024)
            # Explicit override still wins
            self.assertEqual(DiskImage(ahdi_img, partition_offset=512).partition_offset, 512)

            # 2. DOS MBR image with partition 0 at LBA 63
            mbr_img = root / "mbr.img"
            mbr = bytearray(512)
            mbr[0x1BE] = 0x80
            mbr[0x1BE + 4] = 0x06  # FAT16
            struct.pack_into("<II", mbr, 0x1BE + 8, 63, 100)
            mbr[510:512] = b"\x55\xAA"
            mbr_img.write_bytes(bytes(mbr) + b"\x00" * (200 * 512))
            self.assertEqual(detect_partition_offset(mbr_img), 63 * 512)
            self.assertEqual(DiskImage(mbr_img).partition_offset, 63 * 512)

            # 3. Unpartitioned FAT superfloppy (0x55AA but empty partition table)
            floppy_img = root / "superfloppy.img"
            bpb = bytearray(512)
            bpb[0:3] = b"\xEB\x3C\x90"
            bpb[510:512] = b"\x55\xAA"
            floppy_img.write_bytes(bytes(bpb) + b"\x00" * (100 * 512))
            self.assertEqual(detect_partition_offset(floppy_img), 0)
            self.assertEqual(DiskImage(floppy_img).partition_offset, 0)

    def test_create_ahdi_fat16_writes_valid_ahdi_and_fat16_files(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            hello = root / "HELLO.TXT"
            hello.write_bytes(b"Hello Atari ST!\r\n" * 100)  # > 1 cluster (1024 B)
            empty = root / "EMPTY.DAT"
            empty.write_bytes(b"")

            img_path = root / "hd.img"
            img = DiskImage.create_ahdi_fat16(
                img_path,
                size_mb=8,
                label="TOSTER",
                copy_files=[hello, (empty, "::/EMPTY.DAT")],
            )
            self.assertEqual(img.partition_offset, 512)
            self.assertTrue(img.is_clone)
            self.assertEqual(img_path.stat().st_size, 8 * 1024 * 1024)
            self.assertEqual(detect_partition_offset(img_path), 512)

            data = img_path.read_bytes()
            ahdi = data[:512]
            self.assertEqual(struct.unpack_from(">I", ahdi, 0x1C2)[0], 16384)
            self.assertEqual(ahdi[0x1C6], 0x01)
            self.assertEqual(ahdi[0x1C7:0x1CA], b"GEM")
            self.assertEqual(struct.unpack_from(">II", ahdi, 0x1CA), (1, 16383))
            self.assertNotEqual(_atari_checksum_16(ahdi), 0x1234)

            bpb = data[512:1024]
            self.assertEqual(struct.unpack_from("<H", bpb, 0x0B)[0], 512)
            self.assertEqual(bpb[0x0D], 2)  # 2 sectors/cluster
            spf = struct.unpack_from("<H", bpb, 0x16)[0]
            self.assertEqual(bpb[0x2B:0x36], b"TOSTER     ")
            self.assertEqual(bpb[0x36:0x3E], b"FAT16   ")

            fat1 = data[1024:1024 + spf * 512]
            fat2 = data[1024 + spf * 512:1024 + 2 * spf * 512]
            self.assertEqual(fat1, fat2)
            self.assertEqual(fat1[:4], b"\xF8\xFF\xFF\xFF")
            # HELLO.TXT is 1700 bytes -> 2 clusters (2 -> 3 -> 0xFFFF)
            self.assertEqual(struct.unpack_from("<HH", fat1, 4), (3, 0xFFFF))

            root_off = 1024 + 2 * spf * 512
            root_dir = data[root_off:root_off + 32 * 512]
            self.assertEqual(root_dir[0:11], b"TOSTER     ")
            self.assertEqual(root_dir[11], 0x08)
            self.assertEqual(root_dir[32:43], b"HELLO   TXT")
            self.assertEqual(struct.unpack_from("<H", root_dir, 32 + 26)[0], 2)
            self.assertEqual(struct.unpack_from("<I", root_dir, 32 + 28)[0], len(hello.read_bytes()))
            self.assertEqual(root_dir[64:75], b"EMPTY   DAT")
            self.assertEqual(struct.unpack_from("<H", root_dir, 64 + 26)[0], 0)
            self.assertEqual(struct.unpack_from("<I", root_dir, 64 + 28)[0], 0)

            data_off = root_off + 32 * 512
            self.assertEqual(data[data_off:data_off + len(hello.read_bytes())], hello.read_bytes())

            # Larger (>16 MiB) image uses BGM partition ID
            bgm_path = root / "big.img"
            DiskImage.create_ahdi_fat16(bgm_path, size_mb=20)
            self.assertEqual(bgm_path.read_bytes()[0x1C7:0x1CA], b"BGM")
            self.assertEqual(detect_partition_offset(bgm_path), 512)

            # Invalid parameters rejected
            with self.assertRaises(FileExistsError):
                DiskImage.create_ahdi_fat16(img_path, size_mb=8)
            with self.assertRaises(ValueError):
                DiskImage.create_ahdi_fat16(root / "tiny.img", size_mb=1)
            with self.assertRaises(ValueError):
                DiskImage.create_ahdi_fat16(root / "badlbl.img", label="TOOLONGLABEL")
            with self.assertRaises(ValueError):
                DiskImage.create_ahdi_fat16(root / "badname.img", copy_files=[(hello, "toolongfilename.txt")])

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
            self.assertIn(str(local.resolve()), command)
            self.assertIn("::/GEMSYS/START/APP.PRG", command)
            invoke.assert_called_once()

    def test_copy_in_canonicalizes_local_path_under_symlinked_root(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            real_dir = root / "real"
            real_dir.mkdir()
            link_dir = root / "var-link"
            link_dir.symlink_to(real_dir, target_is_directory=True)
            local = link_dir / "APP.PRG"
            local.write_bytes(b"binary")
            success = SimpleNamespace(returncode=0, stdout="")
            with mock.patch("neost_mcp.core.image.run", return_value=success) as invoke:
                DiskImage(Path("disk.img"), 1024).copy_in(
                    local, "::/GEMSYS/START/APP.PRG")
            command = invoke.call_args.args[0]
            self.assertIn("disk.img@@1024", command)
            self.assertIn(str(local.resolve()), command)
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
