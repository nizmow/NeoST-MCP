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


if __name__ == "__main__":
    unittest.main()
