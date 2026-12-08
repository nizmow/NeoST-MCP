"""Regression checks for artifact safety, ROM/binary discovery, and logged runs."""

from __future__ import annotations

import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

from neost_mcp.core.common import (
    acquire_headless,
    create_output,
    discover_roms,
    resolve_rom,
    run_logged,
)


class NeoSTCommonTests(unittest.TestCase):
    def test_existing_output_is_never_reused(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            output = create_output(root / "guest", parent=root, prefix="smoke")
            marker = output / "important"
            marker.write_bytes(b"keep")
            with self.assertRaises(FileExistsError):
                create_output(output, parent=root, prefix="smoke")
            alias = root / "alias"
            alias.symlink_to(output, target_is_directory=True)
            with self.assertRaises(FileExistsError):
                create_output(alias, parent=root, prefix="smoke")
            self.assertEqual(marker.read_bytes(), b"keep")

    def test_auto_named_outputs_avoid_same_second_collision(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            first = create_output(None, parent=root, prefix="session")
            second = create_output(None, parent=root, prefix="session")
            self.assertNotEqual(first, second)
            self.assertTrue(first.is_dir())
            self.assertTrue(second.is_dir())

    def test_explicit_rom_takes_precedence_and_missing_rom_is_an_error(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            bundled = root / "usr/roms/etos192us.img"
            bundled.parent.mkdir(parents=True)
            bundled.write_bytes(b"bundled")
            explicit = root / "tos.img"
            explicit.write_bytes(b"explicit")
            self.assertEqual(resolve_rom(explicit, root), explicit.resolve())
            self.assertEqual(resolve_rom(None, root), bundled.resolve())
            self.assertEqual(resolve_rom("etos192us.img", root), bundled.resolve())
            with self.assertRaises(RuntimeError):
                resolve_rom(root / "missing", root)
            with mock.patch.dict(os.environ, {"NEOST_ROM_DIR": ""}, clear=False):
                with self.assertRaisesRegex(RuntimeError, "NEOST_ROM_DIR"):
                    resolve_rom(None, None)

    def test_discover_roms_merges_bundled_and_rom_dir(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            bundled = root / "app/usr/roms/etos192us.img"
            bundled.parent.mkdir(parents=True)
            bundled.write_bytes(b"bundled")

            rom_dir = root / "roms"
            rom_dir.mkdir()
            override = rom_dir / "etos192us.img"
            override.write_bytes(b"override")
            extra = rom_dir / "tos206uk.img"
            extra.write_bytes(b"tos206")
            (rom_dir / "README.txt").write_text("ignore")

            discovered = discover_roms(app_root=root / "app", rom_dir=rom_dir)
            self.assertEqual(discovered, {
                "etos192us.img": override.resolve(),
                "tos206uk.img": extra.resolve(),
            })
            self.assertEqual(
                resolve_rom("tos206uk.img", root / "app", rom_dir=rom_dir),
                extra.resolve(),
            )
            # Implicit default uses rom_dir over bundled AppImage ROM.
            self.assertEqual(
                resolve_rom(None, root / "app", rom_dir=rom_dir),
                override.resolve(),
            )

    def test_resolve_default_rom_uses_rom_dir_env_and_appimage_fallback(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            app_root = root / "app"
            bundled = app_root / "usr/roms/etos192us.img"
            bundled.parent.mkdir(parents=True)
            bundled.write_bytes(b"bundled")

            rom_dir = root / "roms"
            rom_dir.mkdir()
            rom_dir_default = rom_dir / "etos192us.img"
            rom_dir_default.write_bytes(b"from-rom-dir")

            other_dir = root / "other-roms"
            other_dir.mkdir()
            (other_dir / "tos206uk.img").write_bytes(b"tos206")

            # 1. Source build with no AppImage root: resolves etos192us.img from rom_dir or NEOST_ROM_DIR.
            self.assertEqual(resolve_rom(None, None, rom_dir=rom_dir), rom_dir_default.resolve())
            with mock.patch.dict(os.environ, {"NEOST_ROM_DIR": str(rom_dir)}, clear=False):
                self.assertEqual(resolve_rom(None, None), rom_dir_default.resolve())

            # 2. Precedence: NEOST_ROM_DIR / rom_dir overrides bundled AppImage ROM.
            with mock.patch.dict(os.environ, {"NEOST_ROM_DIR": str(rom_dir)}, clear=False):
                self.assertEqual(resolve_rom(None, app_root), rom_dir_default.resolve())

            # 3. Fallback: when rom_dir has only other ROMs, falls back to bundled AppImage ROM.
            self.assertEqual(resolve_rom(None, app_root, rom_dir=other_dir), bundled.resolve())

            # 4. Never selects an arbitrary ROM when etos192us.img is absent.
            with self.assertRaisesRegex(RuntimeError, "NEOST_ROM_DIR"):
                resolve_rom(None, None, rom_dir=other_dir)

            # 5. Never searches the current working directory for the implicit default.
            cwd_dir = root / "cwd"
            cwd_dir.mkdir()
            (cwd_dir / "etos192us.img").write_bytes(b"cwd-rom")
            old_cwd = Path.cwd()
            try:
                os.chdir(cwd_dir)
                with mock.patch.dict(os.environ, {"NEOST_ROM_DIR": ""}, clear=False):
                    with self.assertRaisesRegex(RuntimeError, "NEOST_ROM_DIR"):
                        resolve_rom(None, None)
                    # Explicit bare filename still finds an existing file in CWD.
                    self.assertEqual(
                        resolve_rom("etos192us.img", None),
                        (cwd_dir / "etos192us.img").resolve(),
                    )
            finally:
                os.chdir(old_cwd)

            # 6. Direct probing works without enumerating directories (e.g. 0111 search-only dirs)
            #    and preserves expanduser() on app_root and rom_dir.
            with mock.patch.object(Path, "iterdir", side_effect=PermissionError("no list")):
                self.assertEqual(
                    resolve_rom(None, None, rom_dir=rom_dir),
                    rom_dir_default.resolve(),
                )
                self.assertEqual(
                    resolve_rom(None, app_root, rom_dir=other_dir),
                    bundled.resolve(),
                )
                self.assertEqual(
                    resolve_rom("etos192us.img", app_root, rom_dir=other_dir),
                    bundled.resolve(),
                )

            if hasattr(os, "geteuid") and os.geteuid() != 0:
                exec_only = root / "exec-only"
                exec_only.mkdir()
                exec_rom = exec_only / "etos192us.img"
                exec_rom.write_bytes(b"exec-only-rom")
                exec_only.chmod(0o111)
                try:
                    self.assertEqual(
                        resolve_rom(None, None, rom_dir=exec_only),
                        exec_rom.resolve(),
                    )
                    self.assertEqual(discover_roms(rom_dir=exec_only), {})
                finally:
                    exec_only.chmod(0o755)

            with mock.patch.dict(os.environ, {"HOME": str(root)}, clear=False):
                self.assertEqual(resolve_rom(None, Path("~/app")), bundled.resolve())
                self.assertEqual(
                    resolve_rom(None, None, rom_dir=Path("~/roms")),
                    rom_dir_default.resolve(),
                )

    def test_acquire_headless_respects_env_and_detects_app_root(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            binary = root / "squashfs-root/usr/bin/neost-headless"
            binary.parent.mkdir(parents=True)
            binary.write_text("#!/bin/sh\n")
            bundled = root / "squashfs-root/usr/roms/etos192us.img"
            bundled.parent.mkdir(parents=True)
            bundled.write_bytes(b"rom")

            with mock.patch.dict(os.environ, {"NEOST_HEADLESS": str(binary)}, clear=False):
                found, app_root = acquire_headless()
            self.assertEqual(found, binary.resolve())
            self.assertEqual(app_root, (root / "squashfs-root").resolve())

    def test_nonzero_exit_preserves_both_output_streams(self):
        with tempfile.TemporaryDirectory() as directory:
            log = Path(directory) / "host.log"
            command = [sys.executable, "-c",
                       "import sys; print('out', flush=True); print('err', file=sys.stderr); sys.exit(7)"]
            with self.assertRaisesRegex(RuntimeError, "exited 7") as raised:
                run_logged(command, log)
            self.assertIn(str(log), str(raised.exception))
            self.assertEqual(log.read_text(), "out\nerr\n")

    def test_legacy_diagnostic_bytes_preserve_failure_status(self):
        with tempfile.TemporaryDirectory() as directory:
            log = Path(directory) / "build.log"
            command = [sys.executable, "-c",
                       "import os; os.write(1, b'warning\\x84\\n'); "
                       "os.write(2, b'error\\n'); raise SystemExit(7)"]
            with self.assertRaisesRegex(RuntimeError, "exited 7"):
                run_logged(command, log)
            self.assertEqual(log.read_text(), "warning\\x84\nerror\n")

    def test_timeout_still_leaves_a_diagnostic_log(self):
        with tempfile.TemporaryDirectory() as directory:
            log = Path(directory) / "host.log"
            command = [sys.executable, "-c", "import time; print('progress', flush=True); time.sleep(60)"]
            with self.assertRaisesRegex(RuntimeError, "timed out") as raised:
                run_logged(command, log, timeout=1)
            self.assertIn(str(log), str(raised.exception))
            self.assertIn("progress", log.read_text())


if __name__ == "__main__":
    unittest.main()
