"""Unit tests for NeoST-MCP TOML and environment configuration loading."""

from __future__ import annotations

from pathlib import Path
import tempfile
import unittest

from neost_mcp.config import BUILTIN_PROFILES, Profile, load_config


class ConfigTests(unittest.TestCase):
    def test_zero_config_defaults_and_builtin_profiles(self):
        with tempfile.TemporaryDirectory() as directory:
            cfg = load_config(env={"XDG_CONFIG_HOME": directory})
            self.assertIsNone(cfg.config_path)
            self.assertIsNone(cfg.headless)
            self.assertIsNone(cfg.appimage)
            self.assertIsNone(cfg.rom_dir)
            self.assertEqual(cfg.max_sessions, 4)
            self.assertEqual(cfg.idle_timeout, 900.0)
            self.assertEqual(cfg.default_timeout, 180.0)
            self.assertEqual(cfg.max_run_frames, 500_000)
            for name in BUILTIN_PROFILES:
                self.assertIn(name, cfg.profiles)

    def test_toml_config_and_custom_profile(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            toml_path = root / "config.toml"
            toml_path.write_text(
                f'headless = "{root / "neost-headless"}"\n'
                f'rom_dir = "{root / "roms"}"\n'
                f'artifact_root = "{root / "runs"}"\n'
                "max_sessions = 2\n"
                "idle_timeout = 300\n"
                "default_timeout = 45.5\n"
                "max_run_frames = 100000\n"
                "\n"
                "[profiles.tos206-megaste]\n"
                'machine = "megaste"\n'
                'mem = "4m"\n'
                "mono = true\n"
                'rom = "tos206uk.img"\n'
                'keyboard_layout = "uk"\n'
                'extra_options = ["--fastfdc"]\n'
                "slots = 16\n"
                "timeout = 60\n",
                encoding="utf-8",
            )
            cfg = load_config(toml_path, env={})
            self.assertEqual(cfg.config_path, toml_path.resolve())
            self.assertEqual(cfg.headless, (root / "neost-headless").resolve())
            self.assertEqual(cfg.rom_dir, (root / "roms").resolve())
            self.assertEqual(cfg.artifact_root, (root / "runs").resolve())
            self.assertEqual(cfg.max_sessions, 2)
            self.assertEqual(cfg.idle_timeout, 300.0)
            self.assertEqual(cfg.default_timeout, 45.5)
            self.assertEqual(cfg.max_run_frames, 100_000)
            self.assertIn("tos206-megaste", cfg.profiles)
            profile = cfg.profiles["tos206-megaste"]
            self.assertEqual(
                profile.to_cli_options(),
                ["--machine", "megaste", "--mem", "4m", "--mono", "--no-disk", "--fastfdc"],
            )
            self.assertEqual(profile.rom, "tos206uk.img")
            self.assertEqual(profile.keyboard_layout, "uk")
            self.assertEqual(profile.slots, 16)
            self.assertEqual(profile.timeout, 60.0)

    def test_xdg_default_config_is_discovered_automatically(self):
        with tempfile.TemporaryDirectory() as directory:
            xdg = Path(directory)
            cfg_file = xdg / "neost-mcp" / "config.toml"
            cfg_file.parent.mkdir(parents=True)
            cfg_file.write_text("max_sessions = 7\n", encoding="utf-8")
            cfg = load_config(env={"XDG_CONFIG_HOME": str(xdg)})
            self.assertEqual(cfg.config_path, cfg_file.resolve())
            self.assertEqual(cfg.max_sessions, 7)

    def test_env_overrides_toml_values(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            toml_path = root / "config.toml"
            toml_path.write_text(
                "max_sessions = 2\n"
                "idle_timeout = 300\n",
                encoding="utf-8",
            )
            cfg = load_config(
                env={
                    "NEOST_MCP_CONFIG": str(toml_path),
                    "NEOST_MAX_SESSIONS": "6",
                    "NEOST_IDLE_TIMEOUT": "0",
                    "NEOST_ARTIFACT_ROOT": str(root / "env-runs"),
                    "NEOST_MAX_RUN_FRAMES": "25000",
                }
            )
            self.assertEqual(cfg.max_sessions, 6)
            self.assertEqual(cfg.idle_timeout, 0.0)
            self.assertEqual(cfg.artifact_root, (root / "env-runs").resolve())
            self.assertEqual(cfg.max_run_frames, 25_000)

    def test_missing_explicit_config_raises_file_not_found(self):
        with tempfile.TemporaryDirectory() as directory:
            missing = Path(directory) / "nope.toml"
            with self.assertRaises(FileNotFoundError):
                load_config(missing, env={})
            with self.assertRaises(FileNotFoundError):
                load_config(env={"NEOST_MCP_CONFIG": str(missing)})

    def test_invalid_config_and_profile_values_are_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            bad_key = root / "bad-key.toml"
            bad_key.write_text("unknown_setting = 123\n", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "unknown top-level"):
                load_config(bad_key, env={})

            bad_profile = root / "bad-profile.toml"
            bad_profile.write_text(
                '[profiles.broken]\nmachine = "falcon"\n',
                encoding="utf-8",
            )
            with self.assertRaisesRegex(ValueError, "invalid machine"):
                load_config(bad_profile, env={})

            with self.assertRaises(ValueError):
                load_config(env={"XDG_CONFIG_HOME": directory, "NEOST_MAX_SESSIONS": "0"})
            with self.assertRaises(ValueError):
                load_config(env={"XDG_CONFIG_HOME": directory, "NEOST_IDLE_TIMEOUT": "-5"})
            with self.assertRaises(ValueError):
                Profile(name="bad-mem", mem="16m")


if __name__ == "__main__":
    unittest.main()
