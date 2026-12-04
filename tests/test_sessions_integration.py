"""Real-process integration tests for SessionManager with neost-headless."""

from __future__ import annotations

from pathlib import Path
import tempfile
import unittest

from neost_mcp.config import Config
from neost_mcp.sessions import SessionManager


class SessionManagerIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="neost-session-int-")
        self.artifact_root = Path(self.temp.name) / "runs"
        self.manager = SessionManager(
            Config(artifact_root=self.artifact_root, max_sessions=2, idle_timeout=60.0),
            start_reaper=False,
            register_atexit=False,
        )

    def tearDown(self):
        self.manager.shutdown()
        self.temp.cleanup()

    def test_info_and_real_session_lifecycle(self):
        info = self.manager.info()
        self.assertIsNotNone(info["neost_headless"])
        self.assertIsNone(info["neost_error"])
        self.assertIn("etos192us.img", info["roms"])
        self.assertIn("emutos-st", info["profiles"])

        started = self.manager.start_session(profile="emutos-st", timeout=30.0)
        sid = started["session_id"]
        self.assertTrue(started["alive"])
        self.assertEqual(started["frame"], 0)

        obs = self.manager.run_frames(sid, 10)
        self.assertEqual(obs.frame, 10)

        obs2 = self.manager.type_text(sid, "aB\n", layout="us", key_frames=1, gap_frames=1)
        self.assertEqual(obs2.frame, 15)

        obs3 = self.manager.press_named_key(sid, "Escape", frames=1)
        self.assertEqual(obs3.frame, 16)

        protocol_log = self.manager.read_logs(sid, stream="protocol", tail_lines=50)
        self.assertIn("hello", protocol_log)
        self.assertIn("run 10", protocol_log)

        closed = self.manager.close_session(sid)
        self.assertTrue(closed["closed"])
        self.assertEqual(self.manager.list_sessions(), [])

    def test_emutos_mounts_created_ahdi_fat16_image_as_drive_c(self):
        marker = Path(self.temp.name) / "HELLO.TXT"
        marker.write_bytes(b"Hello from AHDI FAT16!\r\n")
        ahdi = self.manager.create_ahdi_disk(
            size_mb=8,
            label="NEOSTHD",
            copy_files=[marker],
        )
        self.assertEqual(ahdi.partition_offset, 512)

        # Boot EmuTOS with ONLY the ACSI AHDI image (no GEMDOS host drive, no floppy).
        started = self.manager.start_session(
            profile="emutos-st",
            enable_gemdos=False,
            acsi_source=ahdi.path,
            timeout=30.0,
        )
        sid = started["session_id"]
        # Advance until EmuTOS finishes boot and mounts drive C: in _drvbits ($04C2).
        obs = self.manager.execute(
            sid,
            lambda rec: rec.host.run_until(
                lambda _: int.from_bytes(rec.host.server.peek(0x04C2, 4), "big") & 0x04,
                step=15,
                max_frames=600,
            ),
        )
        self.assertGreater(obs.frame, 0)
        drvbits = self.manager.execute(
            sid, lambda rec: int.from_bytes(rec.host.server.peek(0x04C2, 4), "big")
        )
        # Bit 2 (0x04) indicates C: was mounted from our ACSI AHDI FAT16 image!
        self.assertTrue(drvbits & 0x04, f"expected drive C: bit in _drvbits, got 0x{drvbits:08x}")
        self.manager.close_session(sid)


if __name__ == "__main__":
    unittest.main()
