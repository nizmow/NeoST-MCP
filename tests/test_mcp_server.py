"""MCP-level integration and safety tests for neost_mcp.server."""

from __future__ import annotations

import base64
import os
from pathlib import Path
import struct
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

import anyio
from mcp import types
from mcp.client import Client
from mcp.client.stdio import StdioServerParameters

from neost_mcp.config import Config
from neost_mcp.server import create_server
from neost_mcp.sessions import SessionManager

EXPECTED_TOOLS = {
    "neost_info",
    "session_start",
    "session_list",
    "session_close",
    "run_frames",
    "run_until_stable",
    "run_until_change",
    "observe",
    "save_state",
    "load_state",
    "export_state",
    "import_state",
    "calibrate_mouse",
    "mouse_move",
    "mouse_move_rel",
    "mouse_click",
    "mouse_drag",
    "key_press",
    "key_chord",
    "type_text",
    "joy_set",
    "play_script",
    "screenshot",
    "diff_screenshots",
    "peek",
    "probe_add",
    "read_logs",
    "disk_create_ahdi",
    "disk_clone",
    "disk_ls",
    "disk_copy_in",
    "disk_copy_out",
    "disk_mkdir",
    "disk_remove",
    "floppy_insert",
    "floppy_eject",
}


class MCPServerIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="neost-mcp-int-")
        self.root = Path(self.temp.name)
        self.artifact_root = self.root / "runs"

    def tearDown(self):
        self.temp.cleanup()

    def test_full_mcp_workflow_against_real_neost_headless(self):
        async def _scenario() -> None:
            cfg = Config(
                artifact_root=self.artifact_root,
                max_sessions=2,
                idle_timeout=120.0,
                max_run_frames=50_000,
            )
            server = create_server(config=cfg)
            async with Client(server) as client:
                listed = await client.list_tools()
                names = {tool.name for tool in listed.tools}
                self.assertEqual(names, EXPECTED_TOOLS)

                # Verify MCP tool annotations distinguish read-only, host-writing, and destructive tools.
                by_name = {tool.name: tool for tool in listed.tools}
                expected_read_only = {
                    "neost_info",
                    "session_list",
                    "observe",
                    "peek",
                    "read_logs",
                    "diff_screenshots",
                    "disk_ls",
                }
                for name, tool in by_name.items():
                    self.assertIsNotNone(tool.annotations, f"missing annotations on {name}")
                    assert tool.annotations is not None
                    self.assertIs(tool.annotations.open_world_hint, False)
                    if name in expected_read_only:
                        self.assertIs(tool.annotations.read_only_hint, True, name)
                        self.assertIs(tool.annotations.destructive_hint, False, name)
                    else:
                        self.assertIs(tool.annotations.read_only_hint, False, name)
                # Host-writing / destructive specifics called out in issue #18:
                assert by_name["screenshot"].annotations is not None
                self.assertIs(by_name["screenshot"].annotations.read_only_hint, False)
                self.assertIs(by_name["screenshot"].annotations.destructive_hint, False)
                for destructive_name in (
                    "disk_copy_out",
                    "disk_copy_in",
                    "disk_remove",
                    "export_state",
                    "load_state",
                    "session_close",
                ):
                    annot = by_name[destructive_name].annotations
                    assert annot is not None
                    self.assertIs(annot.read_only_hint, False, destructive_name)
                    self.assertIs(annot.destructive_hint, True, destructive_name)

                # 1. Discovery
                info_res = await client.call_tool("neost_info", {})
                self.assertFalse(info_res.is_error)
                info = info_res.structured_content
                assert info is not None
                self.assertEqual(info["neost_mode"], "binary")
                self.assertIn("etos192us.img", info["roms"])

                # 2. Session start & list
                start_res = await client.call_tool(
                    "session_start", {"profile": "emutos-st", "timeout": 30.0}
                )
                self.assertFalse(start_res.is_error)
                started = start_res.structured_content
                assert started is not None
                sid = started["session_id"]
                self.assertTrue(started["alive"])
                self.assertEqual(started["keyboard_layout"], "us")

                list_res = await client.call_tool("session_list", {})
                self.assertFalse(list_res.is_error)
                assert list_res.structured_content is not None
                self.assertEqual(list_res.structured_content["count"], 1)

                # 3. run_until_change (with optional PNG), run_until_stable (with optional PNG), and screenshot
                change_res = await client.call_tool(
                    "run_until_change",
                    {
                        "session_id": sid,
                        "step": 15,
                        "max_frames": 600,
                        "return_image": True,
                        "screenshot_name": "first-change.ppm",
                    },
                )
                self.assertFalse(change_res.is_error)
                self.assertEqual(len(change_res.content), 2)
                self.assertIsInstance(change_res.content[1], types.ImageContent)
                change_img = change_res.content[1]
                assert isinstance(change_img, types.ImageContent)
                self.assertEqual(change_img.mime_type, "image/png")
                self.assertTrue(base64.b64decode(change_img.data).startswith(b"\x89PNG\r\n\x1a\n"))
                change_meta = change_res.structured_content
                assert change_meta is not None
                self.assertTrue(change_meta["changed"])
                self.assertGreater(change_meta["frames_advanced"], 0)
                self.assertNotEqual(change_meta["screen"], change_meta["initial_screen"])
                self.assertTrue(Path(change_meta["ppm_path"]).is_file())
                self.assertTrue(Path(change_meta["png_path"]).is_file())

                stable_res = await client.call_tool(
                    "run_until_stable",
                    {
                        "session_id": sid,
                        "step": 15,
                        "stable_steps": 2,
                        "max_frames": 600,
                        "return_image": True,
                        "grid": True,
                        "grid_step": 50,
                    },
                )
                self.assertFalse(stable_res.is_error)
                self.assertEqual(len(stable_res.content), 2)
                self.assertIsInstance(stable_res.content[1], types.ImageContent)
                stable_img = stable_res.content[1]
                assert isinstance(stable_img, types.ImageContent)
                assert stable_res.structured_content is not None
                self.assertTrue(stable_res.structured_content["stable"])
                self.assertGreaterEqual(stable_res.structured_content["frames_advanced"], 30)
                self.assertTrue(stable_res.structured_content["grid"])
                self.assertEqual(stable_res.structured_content["grid_step"], 50)
                stable_raw_png = Path(stable_res.structured_content["png_path"])
                stable_grid_png = Path(stable_res.structured_content["grid_png_path"])
                self.assertTrue(stable_raw_png.is_file())
                self.assertTrue(stable_grid_png.is_file())
                self.assertNotEqual(stable_raw_png.read_bytes(), stable_grid_png.read_bytes())
                self.assertEqual(base64.b64decode(stable_img.data), stable_grid_png.read_bytes())

                # Verify default return_image=False omits ImageContent and does not write a screenshot
                stable_no_img = await client.call_tool(
                    "run_until_stable",
                    {"session_id": sid, "step": 15, "stable_steps": 1, "max_frames": 60},
                )
                self.assertFalse(stable_no_img.is_error)
                self.assertEqual(len(stable_no_img.content), 1)
                assert stable_no_img.structured_content is not None
                self.assertNotIn("png_path", stable_no_img.structured_content)

                # Verify grid=True with return_image=False on run_until_change writes .grid.png without attaching ImageContent
                change_grid_only = await client.call_tool(
                    "run_until_change",
                    {
                        "session_id": sid,
                        "step": 15,
                        "max_frames": 15,
                        "return_image": False,
                        "grid": True,
                        "grid_step": 64,
                    },
                )
                self.assertFalse(change_grid_only.is_error)
                self.assertEqual(len(change_grid_only.content), 1)
                assert change_grid_only.structured_content is not None
                self.assertTrue(change_grid_only.structured_content["grid"])
                self.assertEqual(change_grid_only.structured_content["grid_step"], 64)
                self.assertTrue(Path(change_grid_only.structured_content["grid_png_path"]).is_file())
                self.assertTrue(Path(change_grid_only.structured_content["ppm_path"]).is_file())

                # Reject path traversal in screenshot_name before advancing frames
                bad_wait_name = await client.call_tool(
                    "run_until_change",
                    {
                        "session_id": sid,
                        "step": 15,
                        "max_frames": 30,
                        "screenshot_name": "../escape.ppm",
                    },
                )
                self.assertTrue(bad_wait_name.is_error)

                run_res = await client.call_tool("run_frames", {"session_id": sid, "count": 10})
                self.assertFalse(run_res.is_error)
                assert run_res.structured_content is not None
                self.assertGreater(run_res.structured_content["frame"], 10)

                shot1_res = await client.call_tool(
                    "screenshot",
                    {"session_id": sid, "name": "boot.ppm", "return_image": True},
                )
                self.assertFalse(shot1_res.is_error)
                self.assertEqual(len(shot1_res.content), 2)
                self.assertIsInstance(shot1_res.content[0], types.TextContent)
                self.assertIsInstance(shot1_res.content[1], types.ImageContent)
                img_content = shot1_res.content[1]
                assert isinstance(img_content, types.ImageContent)
                self.assertEqual(img_content.mime_type, "image/png")
                png_bytes = base64.b64decode(img_content.data)
                self.assertTrue(png_bytes.startswith(b"\x89PNG\r\n\x1a\n"))
                shot1_meta = shot1_res.structured_content
                assert shot1_meta is not None
                self.assertTrue(Path(shot1_meta["ppm_path"]).is_file())
                self.assertTrue(Path(shot1_meta["png_path"]).is_file())
                self.assertNotIn("grid_png_path", shot1_meta)
                self.assertEqual(
                    shot1_meta["screen_size"],
                    [shot1_meta["width"], shot1_meta["height"]],
                )
                self.assertEqual(shot1_meta["screen_hash"], shot1_meta["screen"])
                self.assertIsInstance(shot1_meta["screen_hash"], str)

                # Capture a gridded screenshot at the exact same frame: raw PPM & PNG stay
                # identical to boot.ppm/boot.png while grid_png_path & ImageContent carry the overlay.
                grid_shot_res = await client.call_tool(
                    "screenshot",
                    {
                        "session_id": sid,
                        "name": "boot-grid.ppm",
                        "return_image": True,
                        "grid": True,
                        "grid_step": 40,
                    },
                )
                self.assertFalse(grid_shot_res.is_error)
                self.assertEqual(len(grid_shot_res.content), 2)
                grid_img = grid_shot_res.content[1]
                assert isinstance(grid_img, types.ImageContent)
                grid_meta = grid_shot_res.structured_content
                assert grid_meta is not None
                self.assertTrue(grid_meta["grid"])
                self.assertEqual(grid_meta["grid_step"], 40)
                self.assertEqual(grid_meta["screen"], shot1_meta["screen"])
                grid_ppm_path = Path(grid_meta["ppm_path"])
                grid_raw_png_path = Path(grid_meta["png_path"])
                grid_png_path = Path(grid_meta["grid_png_path"])
                self.assertTrue(grid_ppm_path.is_file())
                self.assertTrue(grid_raw_png_path.is_file())
                self.assertTrue(grid_png_path.is_file())
                self.assertEqual(grid_raw_png_path.read_bytes(), Path(shot1_meta["png_path"]).read_bytes())
                self.assertNotEqual(grid_png_path.read_bytes(), grid_raw_png_path.read_bytes())
                self.assertEqual(base64.b64decode(grid_img.data), grid_png_path.read_bytes())

                # diff_screenshots against the raw PPM is unaffected by grid=True.
                same_diff = await client.call_tool(
                    "diff_screenshots",
                    {
                        "first_path": shot1_meta["ppm_path"],
                        "second_path": grid_meta["ppm_path"],
                    },
                )
                self.assertFalse(same_diff.is_error)
                assert same_diff.structured_content is not None
                self.assertEqual(same_diff.structured_content["diff_pixels"], 0)
                self.assertTrue(same_diff.structured_content["identical"])

                # Grid overlays live in a separate screenshots-grid/ namespace and never
                # overwrite another capture's raw PNG in either capture order.
                # Order 1: raw "pair-a.grid.ppm", then gridded "pair-a.ppm"
                raw_a = await client.call_tool(
                    "screenshot",
                    {"session_id": sid, "name": "pair-a.grid.ppm", "return_image": False},
                )
                self.assertFalse(raw_a.is_error)
                assert raw_a.structured_content is not None
                raw_a_png = Path(raw_a.structured_content["png_path"])
                raw_a_bytes = raw_a_png.read_bytes()

                gridded_a = await client.call_tool(
                    "screenshot",
                    {"session_id": sid, "name": "pair-a.ppm", "return_image": False, "grid": True},
                )
                self.assertFalse(gridded_a.is_error)
                assert gridded_a.structured_content is not None
                gridded_a_png = Path(gridded_a.structured_content["grid_png_path"])
                self.assertNotEqual(gridded_a_png.resolve(), raw_a_png.resolve())
                self.assertEqual(gridded_a_png.parent.name, "screenshots-grid")
                self.assertEqual(raw_a_png.read_bytes(), raw_a_bytes)

                # Order 2: gridded "pair-b.ppm", then raw "pair-b.grid.ppm"
                gridded_b = await client.call_tool(
                    "screenshot",
                    {"session_id": sid, "name": "pair-b.ppm", "return_image": False, "grid": True},
                )
                self.assertFalse(gridded_b.is_error)
                assert gridded_b.structured_content is not None
                gridded_b_png = Path(gridded_b.structured_content["grid_png_path"])
                gridded_b_bytes = gridded_b_png.read_bytes()

                raw_b = await client.call_tool(
                    "screenshot",
                    {"session_id": sid, "name": "pair-b.grid.ppm", "return_image": False},
                )
                self.assertFalse(raw_b.is_error)
                assert raw_b.structured_content is not None
                raw_b_png = Path(raw_b.structured_content["png_path"])
                self.assertNotEqual(gridded_b_png.resolve(), raw_b_png.resolve())
                self.assertEqual(gridded_b_png.read_bytes(), gridded_b_bytes)

                # 4. Save/load and export/import state
                save_res = await client.call_tool("save_state", {"session_id": sid, "slot": 1})
                self.assertFalse(save_res.is_error)
                obs_saved = (await client.call_tool("observe", {"session_id": sid})).structured_content
                assert obs_saved is not None

                await client.call_tool("run_frames", {"session_id": sid, "count": 20})
                load_res = await client.call_tool("load_state", {"session_id": sid, "slot": 1})
                self.assertFalse(load_res.is_error)
                assert load_res.structured_content is not None
                self.assertEqual(load_res.structured_content["frame"], obs_saved["frame"])
                self.assertEqual(load_res.structured_content["screen"], obs_saved["screen"])

                exp_res = await client.call_tool(
                    "export_state",
                    {"session_id": sid, "slot": 1, "path": "checkpoint.bin"},
                )
                self.assertFalse(exp_res.is_error)
                assert exp_res.structured_content is not None
                self.assertTrue(Path(exp_res.structured_content["path"]).is_file())

                imp_res = await client.call_tool(
                    "import_state",
                    {"session_id": sid, "slot": 2, "path": "checkpoint.bin"},
                )
                self.assertFalse(imp_res.is_error)
                loaded2 = await client.call_tool("load_state", {"session_id": sid, "slot": 2})
                self.assertFalse(loaded2.is_error)
                assert loaded2.structured_content is not None
                self.assertEqual(loaded2.structured_content["screen"], obs_saved["screen"])

                # 5. Peek & probes
                peek_res = await client.call_tool(
                    "peek", {"session_id": sid, "address": 0, "length": 16}
                )
                self.assertFalse(peek_res.is_error)
                assert peek_res.structured_content is not None
                self.assertEqual(len(peek_res.structured_content["hex"]), 32)
                self.assertEqual(len(peek_res.structured_content["ascii"]), 16)

                probe_res = await client.call_tool(
                    "probe_add",
                    {"session_id": sid, "name": "vec0", "address": 0, "length": 4},
                )
                self.assertFalse(probe_res.is_error)
                probed = await client.call_tool("observe", {"session_id": sid})
                assert probed.structured_content is not None
                self.assertIn("vec0", probed.structured_content["probes"])

                # 6. Input: lazy auto-calibration, double-click, drag, explicit calibrate, keys, typing, joy, play
                # After load_state above, mouse tracking is uncalibrated; mouse_click(x, y) auto-calibrates.
                lazy_click = await client.call_tool(
                    "mouse_click",
                    {
                        "session_id": sid,
                        "x": 120,
                        "y": 60,
                        "button": "left",
                        "clicks": 2,
                        "gap_frames": 3,
                    },
                )
                self.assertFalse(lazy_click.is_error)
                assert lazy_click.structured_content is not None
                self.assertTrue(lazy_click.structured_content["auto_calibrated"])
                self.assertEqual(lazy_click.structured_content["button"], 1)
                self.assertEqual(lazy_click.structured_content["clicks"], 2)
                self.assertEqual(lazy_click.structured_content["position"], [120, 60])

                # Subsequent mouse_drag reuses existing calibration without re-calibrating.
                drag_res = await client.call_tool(
                    "mouse_drag",
                    {
                        "session_id": sid,
                        "x1": 120,
                        "y1": 60,
                        "x2": 180,
                        "y2": 90,
                        "button": "left",
                        "step": 8,
                        "frames": 1,
                        "hold_frames": 1,
                    },
                )
                self.assertFalse(drag_res.is_error)
                assert drag_res.structured_content is not None
                self.assertFalse(drag_res.structured_content["auto_calibrated"])
                self.assertEqual(drag_res.structured_content["from"], [120, 60])
                self.assertEqual(drag_res.structured_content["to"], [180, 90])
                self.assertEqual(drag_res.structured_content["position"], [180, 90])
                self.assertEqual(drag_res.structured_content["button"], 1)

                # Explicit calibrate_mouse without dimensions auto-detects the live screen size.
                auto_cal = await client.call_tool("calibrate_mouse", {"session_id": sid})
                self.assertFalse(auto_cal.is_error)
                assert auto_cal.structured_content is not None
                self.assertEqual(
                    auto_cal.structured_content["width"], shot1_meta["width"]
                )
                self.assertEqual(
                    auto_cal.structured_content["height"], shot1_meta["height"]
                )
                self.assertEqual(
                    auto_cal.structured_content["screen_size"],
                    [shot1_meta["width"], shot1_meta["height"]],
                )
                # Legacy screen alias remains [w, h] while screen_hash carries the framebuffer hash.
                self.assertEqual(
                    auto_cal.structured_content["screen"],
                    [shot1_meta["width"], shot1_meta["height"]],
                )
                self.assertIsInstance(auto_cal.structured_content["screen_hash"], str)
                self.assertEqual(len(auto_cal.structured_content["screen_hash"]), 16)
                self.assertIn("vec0", auto_cal.structured_content["probes"])
                self.assertEqual(
                    auto_cal.structured_content["origin"],
                    [0, shot1_meta["height"] - 1],
                )

                cal_res = await client.call_tool(
                    "calibrate_mouse", {"session_id": sid, "width": 640, "height": 400}
                )
                self.assertFalse(cal_res.is_error)
                assert cal_res.structured_content is not None
                self.assertEqual(cal_res.structured_content["origin"], [0, 399])

                # Single-dimension calibration preserves legacy default for the omitted dimension.
                cal_h_only = await client.call_tool(
                    "calibrate_mouse", {"session_id": sid, "height": 200}
                )
                self.assertFalse(cal_h_only.is_error)
                assert cal_h_only.structured_content is not None
                self.assertEqual(cal_h_only.structured_content["screen"], [640, 200])
                self.assertEqual(cal_h_only.structured_content["origin"], [0, 199])

                cal_w_only = await client.call_tool(
                    "calibrate_mouse", {"session_id": sid, "width": 320}
                )
                self.assertFalse(cal_w_only.is_error)
                assert cal_w_only.structured_content is not None
                self.assertEqual(cal_w_only.structured_content["screen"], [320, 400])
                self.assertEqual(cal_w_only.structured_content["origin"], [0, 399])

                # Re-sync to full 640x400 for subsequent move/rel/click checks.
                cal_res2 = await client.call_tool(
                    "calibrate_mouse", {"session_id": sid, "width": 640, "height": 400}
                )
                self.assertFalse(cal_res2.is_error)

                mv_res = await client.call_tool(
                    "mouse_move", {"session_id": sid, "x": 100, "y": 50}
                )
                self.assertFalse(mv_res.is_error)
                assert mv_res.structured_content is not None
                self.assertEqual(mv_res.structured_content["position"], [100, 50])
                self.assertFalse(mv_res.structured_content["auto_calibrated"])
                self.assertEqual(
                    mv_res.structured_content["screen_hash"],
                    mv_res.structured_content["screen"],
                )
                self.assertIn("vec0", mv_res.structured_content["probes"])

                rel_res = await client.call_tool(
                    "mouse_move_rel", {"session_id": sid, "dx": 8, "dy": -8}
                )
                self.assertFalse(rel_res.is_error)
                assert rel_res.structured_content is not None
                self.assertEqual(rel_res.structured_content["position"], [108, 42])
                self.assertEqual(
                    rel_res.structured_content["screen_hash"],
                    rel_res.structured_content["screen"],
                )
                self.assertIn("vec0", rel_res.structured_content["probes"])

                click_res = await client.call_tool(
                    "mouse_click", {"session_id": sid, "x": 120, "y": 60, "button": 1}
                )
                self.assertFalse(click_res.is_error)
                assert click_res.structured_content is not None
                self.assertEqual(click_res.structured_content["position"], [120, 60])
                self.assertFalse(click_res.structured_content["auto_calibrated"])
                self.assertEqual(
                    click_res.structured_content["screen_hash"],
                    click_res.structured_content["screen"],
                )
                self.assertIn("vec0", click_res.structured_content["probes"])

                kp1 = await client.call_tool(
                    "key_press", {"session_id": sid, "scancode": 0x1E, "frames": 1}
                )
                self.assertFalse(kp1.is_error)
                kp2 = await client.call_tool(
                    "key_press", {"session_id": sid, "key": "Return", "frames": 1}
                )
                self.assertFalse(kp2.is_error)
                kc = await client.call_tool(
                    "key_chord", {"session_id": sid, "scancodes": [0x1D, 0x38], "frames": 1}
                )
                self.assertFalse(kc.is_error)
                tt = await client.call_tool(
                    "type_text", {"session_id": sid, "text": "Hi\n"}
                )
                self.assertFalse(tt.is_error)
                joy = await client.call_tool("joy_set", {"session_id": sid, "port1": 0})
                self.assertFalse(joy.is_error)
                play = await client.call_tool("play_script", {"session_id": sid, "script": ".*5"})
                self.assertFalse(play.is_error)

                # 7. Auto-named screenshot (no image payload) & diff_screenshots
                shot2_res = await client.call_tool(
                    "screenshot", {"session_id": sid, "return_image": False}
                )
                self.assertFalse(shot2_res.is_error)
                self.assertEqual(len(shot2_res.content), 1)
                shot2_meta = shot2_res.structured_content
                assert shot2_meta is not None

                diff_res = await client.call_tool(
                    "diff_screenshots",
                    {
                        "first_path": shot1_meta["ppm_path"],
                        "second_path": shot2_meta["ppm_path"],
                    },
                )
                self.assertFalse(diff_res.is_error)
                assert diff_res.structured_content is not None
                self.assertIn("diff_pixels", diff_res.structured_content)

                # 8. Logs
                log_res = await client.call_tool(
                    "read_logs",
                    {"session_id": sid, "stream": "protocol", "tail_lines": 40},
                )
                self.assertFalse(log_res.is_error)
                assert log_res.structured_content is not None
                self.assertIn("play .*5", log_res.structured_content["content"])

                full_log = await client.call_tool(
                    "read_logs",
                    {"session_id": sid, "stream": "protocol", "tail_lines": 5000},
                )
                self.assertFalse(full_log.is_error)
                assert full_log.structured_content is not None
                self.assertIn("peek 0 16", full_log.structured_content["content"])

                # 9. Safety guards return tool errors without crashing the server
                bad_shot = await client.call_tool(
                    "screenshot", {"session_id": sid, "name": "../escape.ppm"}
                )
                self.assertTrue(bad_shot.is_error)

                bad_grid_step = await client.call_tool(
                    "screenshot", {"session_id": sid, "grid": True, "grid_step": 4}
                )
                self.assertTrue(bad_grid_step.is_error)

                bad_wait_grid = await client.call_tool(
                    "run_until_change",
                    {"session_id": sid, "step": 15, "max_frames": 30, "grid": True, "grid_step": 0},
                )
                self.assertTrue(bad_wait_grid.is_error)

                bad_export = await client.call_tool(
                    "export_state",
                    {"session_id": sid, "slot": 1, "path": str(self.root / "outside.bin")},
                )
                self.assertTrue(bad_export.is_error)

                bad_kp = await client.call_tool("key_press", {"session_id": sid})
                self.assertTrue(bad_kp.is_error)

                bad_budget = await client.call_tool(
                    "key_press", {"session_id": sid, "scancode": 0x1E, "frames": 100_000}
                )
                self.assertTrue(bad_budget.is_error)

                bad_btn = await client.call_tool(
                    "mouse_click", {"session_id": sid, "button": "middle"}
                )
                self.assertTrue(bad_btn.is_error)

                bad_click_budget = await client.call_tool(
                    "mouse_click", {"session_id": sid, "clicks": 30_000}
                )
                self.assertTrue(bad_click_budget.is_error)

                bad_drag_bounds = await client.call_tool(
                    "mouse_drag",
                    {"session_id": sid, "x1": 10, "y1": 10, "x2": 9999, "y2": 10},
                )
                self.assertTrue(bad_drag_bounds.is_error)

                bad_drag_budget = await client.call_tool(
                    "mouse_drag",
                    {
                        "session_id": sid,
                        "x1": 10,
                        "y1": 10,
                        "x2": 20,
                        "y2": 20,
                        "hold_frames": 30_000,
                    },
                )
                self.assertTrue(bad_drag_budget.is_error)

                # After load_state, auto_calibrate=False rejects uncalibrated move.
                await client.call_tool("load_state", {"session_id": sid, "slot": 1})
                bad_uncal = await client.call_tool(
                    "mouse_move",
                    {"session_id": sid, "x": 10, "y": 10, "auto_calibrate": False},
                )
                self.assertTrue(bad_uncal.is_error)

                # 10. Clean close
                close_res = await client.call_tool("session_close", {"session_id": sid})
                self.assertFalse(close_res.is_error)
                after_list = await client.call_tool("session_list", {})
                assert after_list.structured_content is not None
                self.assertEqual(after_list.structured_content["count"], 0)

        anyio.run(_scenario)

    def test_mcp_disk_guards_and_floppy_cloning(self):
        async def _scenario() -> None:
            cfg = Config(artifact_root=self.artifact_root, max_sessions=2, idle_timeout=60.0)
            manager = SessionManager(cfg, start_reaper=False, register_atexit=False)
            server = create_server(manager=manager)
            master = self.root / "master.img"
            master.write_bytes(b"master-disk")
            local_prg = self.root / "APP.PRG"
            local_prg.write_bytes(b"prg")

            try:
                async with Client(server) as client:
                    # External master cannot be mutated.
                    bad_write = await client.call_tool(
                        "disk_mkdir",
                        {"image_path": str(master), "guest_path": "::/TEST"},
                    )
                    self.assertTrue(bad_write.is_error)

                    # Create disposable AHDI FAT16 image directly via MCP
                    ahdi_res = await client.call_tool(
                        "disk_create_ahdi",
                        {"size_mb": 4, "label": "MCPHD", "copy_files": [str(local_prg)]},
                    )
                    self.assertFalse(ahdi_res.is_error)
                    assert ahdi_res.structured_content is not None
                    self.assertEqual(ahdi_res.structured_content["partition_offset"], 512)
                    self.assertEqual(
                        ahdi_res.structured_content["image_path"],
                        ahdi_res.structured_content["path"],
                    )
                    ahdi_path = ahdi_res.structured_content["path"]
                    self.assertTrue(Path(ahdi_path).is_file())

                    # disk_ls reports effective auto-detected offset when omitted and honors explicit offset.
                    ls_ok = SimpleNamespace(returncode=0, stdout="APP      PRG\n")
                    with mock.patch("neost_mcp.core.image.run", return_value=ls_ok) as mdir_mock:
                        ls_auto = await client.call_tool(
                            "disk_ls", {"image_path": ahdi_path}
                        )
                        self.assertFalse(ls_auto.is_error)
                        assert ls_auto.structured_content is not None
                        self.assertEqual(ls_auto.structured_content["partition_offset"], 512)
                        self.assertIn(f"{ahdi_path}@@512", mdir_mock.call_args.args[0])

                        ls_explicit = await client.call_tool(
                            "disk_ls", {"image_path": ahdi_path, "partition_offset": 1024}
                        )
                        self.assertFalse(ls_explicit.is_error)
                        assert ls_explicit.structured_content is not None
                        self.assertEqual(ls_explicit.structured_content["partition_offset"], 1024)
                        self.assertIn(f"{ahdi_path}@@1024", mdir_mock.call_args.args[0])

                    # Clone into artifact_root and mutate safely.
                    clone_res = await client.call_tool(
                        "disk_clone", {"source": str(master)}
                    )
                    self.assertFalse(clone_res.is_error)
                    assert clone_res.structured_content is not None
                    cloned_path = clone_res.structured_content["path"]
                    self.assertEqual(clone_res.structured_content["image_path"], cloned_path)

                    # Alternate mtools drive letter is rejected.
                    bad_drive = await client.call_tool(
                        "disk_mkdir",
                        {"image_path": cloned_path, "guest_path": "a:/EVIL"},
                    )
                    self.assertTrue(bad_drive.is_error)

                    ok = SimpleNamespace(returncode=0, stdout="")
                    with mock.patch("neost_mcp.core.image.run", return_value=ok):
                        mk = await client.call_tool(
                            "disk_mkdir",
                            {"image_path": cloned_path, "guest_path": "::/TEST"},
                        )
                        self.assertFalse(mk.is_error)
                        cp = await client.call_tool(
                            "disk_copy_in",
                            {
                                "image_path": cloned_path,
                                "local_path": str(local_prg),
                                "guest_path": "::/TEST/APP.PRG",
                            },
                        )
                        self.assertFalse(cp.is_error)

                    # Floppy boot-time mount (floppy_a + floppy_b) verified from inside guest EmuTOS
                    # via a tiny 68000 XBIOS Floprd probe program, plus runtime eject/re-insert.
                    def _build_marked_floppy(marker: bytes) -> bytes:
                        assert len(marker) == 8
                        sec0 = bytearray(512)
                        sec0[0:3] = b"\xEB\x3C\x90"
                        sec0[3:11] = marker
                        struct.pack_into("<H", sec0, 0x0B, 512)
                        sec0[0x0D] = 2
                        struct.pack_into("<H", sec0, 0x0E, 1)
                        sec0[0x10] = 2
                        struct.pack_into("<H", sec0, 0x11, 112)
                        struct.pack_into("<H", sec0, 0x13, 1440)
                        sec0[0x15] = 0xF9
                        struct.pack_into("<H", sec0, 0x16, 3)
                        struct.pack_into("<H", sec0, 0x18, 9)
                        struct.pack_into("<H", sec0, 0x1A, 2)
                        return bytes(sec0) + b"\x00" * (1440 * 512 - 512)

                    def _build_floppy_probe_prg() -> bytes:
                        # 68000 program: calls XBIOS Floprd(sect=1, track=0, side=0, count=1)
                        # on dev 0 -> $100000 (status -> $100404) and dev 1 -> $100200
                        # (status -> $100408), writes $DEADBEEF to $100400, then Pterm0.
                        code = bytearray()
                        for addr in (0x100400, 0x100000, 0x100004, 0x100008, 0x100200, 0x100204, 0x100208):
                            code += b"\x42\xb9" + struct.pack(">I", addr)  # clr.l addr.l
                        # Drive A (dev 0) -> $100000, status -> $100404
                        code += (
                            b"\x3f\x3c\x00\x01"  # move.w #1,-(sp)  count
                            b"\x42\x67"          # clr.w  -(sp)     side=0
                            b"\x42\x67"          # clr.w  -(sp)     track=0
                            b"\x3f\x3c\x00\x01"  # move.w #1,-(sp)  sect=1
                            b"\x42\x67"          # clr.w  -(sp)     dev=0 (A:)
                            b"\x42\xa7"          # clr.l  -(sp)     filler=0
                            b"\x48\x79\x00\x10\x00\x00"  # pea $100000
                            b"\x3f\x3c\x00\x08"  # move.w #8,-(sp)  Floprd
                            b"\x4e\x4e"          # trap   #14
                            b"\x4f\xef\x00\x14"  # lea    20(sp),sp
                            b"\x23\xc0\x00\x10\x04\x04"  # move.l d0,$100404
                        )
                        # Drive B (dev 1) -> $100200, status -> $100408
                        code += (
                            b"\x3f\x3c\x00\x01"  # move.w #1,-(sp)  count
                            b"\x42\x67"          # clr.w  -(sp)     side=0
                            b"\x42\x67"          # clr.w  -(sp)     track=0
                            b"\x3f\x3c\x00\x01"  # move.w #1,-(sp)  sect=1
                            b"\x3f\x3c\x00\x01"  # move.w #1,-(sp)  dev=1 (B:)
                            b"\x42\xa7"          # clr.l  -(sp)     filler=0
                            b"\x48\x79\x00\x10\x02\x00"  # pea $100200
                            b"\x3f\x3c\x00\x08"  # move.w #8,-(sp)  Floprd
                            b"\x4e\x4e"          # trap   #14
                            b"\x4f\xef\x00\x14"  # lea    20(sp),sp
                            b"\x23\xc0\x00\x10\x04\x08"  # move.l d0,$100408
                        )
                        code += (
                            b"\x23\xfc\xde\xad\xbe\xef\x00\x10\x04\x00"  # move.l #$DEADBEEF,$100400
                            b"\x42\x67"          # clr.w -(sp)      Pterm0
                            b"\x4e\x41"          # trap  #1
                        )
                        header = struct.pack(">HIIIIIIH", 0x601A, len(code), 0, 0, 0, 0, 0, 0xFFFF)
                        return header + bytes(code)

                    gem_dir = self.root / "floppy-gemdrive"
                    gem_dir.mkdir()
                    (gem_dir / "FLOPCHK.PRG").write_bytes(_build_floppy_probe_prg())

                    floppy_a = self.root / "boot_a.st"
                    floppy_b = self.root / "data_b.st"
                    floppy_a.write_bytes(_build_marked_floppy(b"FLOPPY_A"))
                    floppy_b.write_bytes(_build_marked_floppy(b"FLOPPY_B"))

                    # Reject conflicting floppy_a + no_disk=True.
                    bad_floppy_start = await client.call_tool(
                        "session_start",
                        {
                            "profile": "emutos-st",
                            "floppy_a": str(floppy_a),
                            "no_disk": True,
                        },
                    )
                    self.assertTrue(bad_floppy_start.is_error)

                    start_res = await client.call_tool(
                        "session_start",
                        {
                            "profile": "emutos-st",
                            "floppy_a": str(floppy_a),
                            "floppy_b": str(floppy_b),
                            "gemdos_dir": str(gem_dir),
                            "auto": r"C:\FLOPCHK.PRG",
                            "extra_options": ["--fastfdc"],
                            "timeout": 30.0,
                        },
                    )
                    self.assertFalse(start_res.is_error)
                    assert start_res.structured_content is not None
                    sid = start_res.structured_content["session_id"]
                    session_dir = Path(start_res.structured_content["artifact_dir"]).resolve()
                    boot_a = Path(start_res.structured_content["floppy_a"])
                    boot_b = Path(start_res.structured_content["floppy_b"])
                    self.assertNotEqual(boot_a.resolve(), floppy_a.resolve())
                    self.assertNotEqual(boot_b.resolve(), floppy_b.resolve())
                    self.assertTrue(boot_a.resolve().is_relative_to(session_dir))
                    self.assertTrue(boot_b.resolve().is_relative_to(session_dir))

                    # Boot and verify guest read FLOPPY_A from drive A and FLOPPY_B from drive B.
                    await client.call_tool(
                        "probe_add",
                        {"session_id": sid, "name": "done", "address": 0x100400, "length": 4},
                    )
                    done_val = None
                    for _ in range(12):
                        step_obs = (
                            await client.call_tool("run_frames", {"session_id": sid, "count": 40})
                        ).structured_content
                        assert step_obs is not None
                        done_val = step_obs.get("probes", {}).get("done")
                        if done_val == "0xDEADBEEF":
                            break
                    self.assertEqual(done_val, "0xDEADBEEF")
                    status_ab = (
                        await client.call_tool(
                            "peek", {"session_id": sid, "address": 0x100404, "length": 8}
                        )
                    ).structured_content
                    assert status_ab is not None
                    self.assertEqual(status_ab["hex"], "0000000000000000")
                    peek_a = (
                        await client.call_tool(
                            "peek", {"session_id": sid, "address": 0x100003, "length": 8}
                        )
                    ).structured_content
                    peek_b = (
                        await client.call_tool(
                            "peek", {"session_id": sid, "address": 0x100203, "length": 8}
                        )
                    ).structured_content
                    assert peek_a is not None and peek_b is not None
                    self.assertEqual(peek_a["ascii"], "FLOPPY_A")
                    self.assertEqual(peek_b["ascii"], "FLOPPY_B")

                    # Eject drive A, confirm session_list clears floppy_a, then re-insert same source
                    # without colliding with the initial boot-time clone filename.
                    ej_res = await client.call_tool(
                        "floppy_eject", {"session_id": sid, "drive": "A"}
                    )
                    self.assertFalse(ej_res.is_error)
                    listed = await client.call_tool("session_list", {})
                    assert listed.structured_content is not None
                    entry = next(
                        s for s in listed.structured_content["sessions"]
                        if s["session_id"] == sid
                    )
                    self.assertIsNone(entry["floppy_a"])
                    self.assertEqual(entry["floppy_b"], str(boot_b))

                    ins_res = await client.call_tool(
                        "floppy_insert",
                        {"session_id": sid, "drive": "A", "path": str(floppy_a)},
                    )
                    self.assertFalse(ins_res.is_error)
                    assert ins_res.structured_content is not None
                    mounted = Path(ins_res.structured_content["mounted_path"])
                    self.assertNotEqual(mounted.resolve(), floppy_a.resolve())
                    self.assertNotEqual(mounted.resolve(), boot_a.resolve())
                    self.assertTrue(mounted.resolve().is_relative_to(session_dir))

                    listed2 = await client.call_tool("session_list", {})
                    assert listed2.structured_content is not None
                    entry2 = next(
                        s for s in listed2.structured_content["sessions"]
                        if s["session_id"] == sid
                    )
                    self.assertEqual(entry2["floppy_a"], str(mounted))

                    await client.call_tool("session_close", {"session_id": sid})

                    # Boot with floppy_b only (keeping drive A empty via --no-disk):
                    # guest must fail reading drive A and read FLOPPY_B from drive B.
                    start_b = await client.call_tool(
                        "session_start",
                        {
                            "profile": "emutos-st",
                            "floppy_b": str(floppy_b),
                            "gemdos_dir": str(gem_dir),
                            "auto": r"C:\FLOPCHK.PRG",
                            "extra_options": ["--fastfdc"],
                            "timeout": 30.0,
                        },
                    )
                    self.assertFalse(start_b.is_error)
                    assert start_b.structured_content is not None
                    sid_b = start_b.structured_content["session_id"]
                    self.assertIsNone(start_b.structured_content["floppy_a"])
                    self.assertIsNotNone(start_b.structured_content["floppy_b"])

                    await client.call_tool(
                        "probe_add",
                        {"session_id": sid_b, "name": "done", "address": 0x100400, "length": 4},
                    )
                    done_b = None
                    for _ in range(30):
                        step_obs = (
                            await client.call_tool("run_frames", {"session_id": sid_b, "count": 50})
                        ).structured_content
                        assert step_obs is not None
                        done_b = step_obs.get("probes", {}).get("done")
                        if done_b == "0xDEADBEEF":
                            break
                    self.assertEqual(done_b, "0xDEADBEEF")
                    status_b_only = (
                        await client.call_tool(
                            "peek", {"session_id": sid_b, "address": 0x100404, "length": 8}
                        )
                    ).structured_content
                    assert status_b_only is not None
                    status_a_rc, status_b_rc = struct.unpack(
                        ">ii", bytes.fromhex(status_b_only["hex"])
                    )
                    self.assertNotEqual(status_a_rc, 0)  # Drive A is empty (--no-disk)
                    self.assertEqual(status_b_rc, 0)     # Drive B read succeeded
                    peek_b_only = (
                        await client.call_tool(
                            "peek", {"session_id": sid_b, "address": 0x100203, "length": 8}
                        )
                    ).structured_content
                    assert peek_b_only is not None
                    self.assertEqual(peek_b_only["ascii"], "FLOPPY_B")
                    await client.call_tool("session_close", {"session_id": sid_b})
            finally:
                manager.shutdown()

        anyio.run(_scenario)

    def test_lifespan_closes_active_sessions_on_disconnect(self):
        async def _scenario() -> None:
            cfg = Config(artifact_root=self.artifact_root, max_sessions=2, idle_timeout=60.0)
            server = create_server(config=cfg)
            artifact_dir: Path | None = None
            async with Client(server) as client:
                start_res = await client.call_tool(
                    "session_start", {"profile": "emutos-st", "timeout": 30.0}
                )
                self.assertFalse(start_res.is_error)
                assert start_res.structured_content is not None
                artifact_dir = Path(start_res.structured_content["artifact_dir"])
                # Disconnect deliberately WITHOUT calling session_close.

            assert artifact_dir is not None
            protocol_log = (artifact_dir / "server" / "protocol.log").read_text(encoding="utf-8")
            # Lifespan shutdown must have sent quit cleanly to neost-headless.
            self.assertIn("quit", protocol_log)

        anyio.run(_scenario)

    def test_mouse_tools_enforce_total_frame_budget_before_advancing_frames(self):
        async def _scenario() -> None:
            # Budget of 20 frames is smaller than any auto-detected calibration sweep
            # (320x200 needs 40 frames; 640x400 needs 80 frames).
            cfg = Config(
                artifact_root=self.artifact_root,
                max_sessions=2,
                idle_timeout=60.0,
                max_run_frames=20,
            )
            server = create_server(config=cfg)
            async with Client(server) as client:
                start_res = await client.call_tool(
                    "session_start", {"profile": "emutos-st", "timeout": 30.0}
                )
                self.assertFalse(start_res.is_error)
                assert start_res.structured_content is not None
                sid = start_res.structured_content["session_id"]

                before = (await client.call_tool("observe", {"session_id": sid})).structured_content
                assert before is not None
                start_frame = before["frame"]

                # Auto-detected calibrate_mouse exceeds 20-frame budget -> error, 0 frames advanced.
                bad_cal = await client.call_tool("calibrate_mouse", {"session_id": sid})
                self.assertTrue(bad_cal.is_error)

                # Uncalibrated mouse_move, mouse_click(x, y), and mouse_drag exceed budget -> 0 frames advanced.
                bad_mv = await client.call_tool(
                    "mouse_move", {"session_id": sid, "x": 100, "y": 50}
                )
                self.assertTrue(bad_mv.is_error)

                bad_click = await client.call_tool(
                    "mouse_click", {"session_id": sid, "x": 100, "y": 50, "button": "left"}
                )
                self.assertTrue(bad_click.is_error)

                bad_drag = await client.call_tool(
                    "mouse_drag",
                    {"session_id": sid, "x1": 10, "y1": 10, "x2": 18, "y2": 10},
                )
                self.assertTrue(bad_drag.is_error)

                after = (await client.call_tool("observe", {"session_id": sid})).structured_content
                assert after is not None
                self.assertEqual(after["frame"], start_frame)

                await client.call_tool("session_close", {"session_id": sid})

        anyio.run(_scenario)

    def test_diff_screenshots_filtering_vs_full_frame_containment(self):
        async def _scenario() -> None:
            width, height = 32, 32

            def write_rgb_ppm(path: Path, changed: list[tuple[int, int]]) -> None:
                buf = bytearray(width * height * 3)
                for px, py in changed:
                    off = (py * width + px) * 3
                    buf[off:off + 3] = b"\xff\xff\xff"
                path.write_bytes(f"P6\n{width} {height}\n255\n".encode("ascii") + bytes(buf))

            base = self.root / "base.ppm"
            inside_only = self.root / "inside_only.ppm"
            both = self.root / "inside_and_outside.ppm"
            write_rgb_ppm(base, [])
            write_rgb_ppm(inside_only, [(12, 12)])
            write_rgb_ppm(both, [(12, 12), (25, 25)])

            box = [10, 10, 20, 20]
            cfg = Config(artifact_root=self.artifact_root)
            server = create_server(config=cfg)
            async with Client(server) as client:
                # 1. Changes both inside and outside:
                #    - region=... counts ONLY inside changes (no misleading inside_region).
                filtered = await client.call_tool(
                    "diff_screenshots",
                    {"first_path": str(base), "second_path": str(both), "region": box},
                )
                self.assertFalse(filtered.is_error)
                assert filtered.structured_content is not None
                self.assertEqual(filtered.structured_content["diff_pixels"], 1)
                self.assertFalse(filtered.structured_content["identical"])
                self.assertEqual(filtered.structured_content["bbox"], [12, 12, 12, 12])
                self.assertEqual(filtered.structured_content["region"], box)
                self.assertNotIn("inside_region", filtered.structured_content)

                #    - expected_region=... scans full frame and FAILS containment.
                contained_fail = await client.call_tool(
                    "diff_screenshots",
                    {"first_path": str(base), "second_path": str(both), "expected_region": box},
                )
                self.assertFalse(contained_fail.is_error)
                assert contained_fail.structured_content is not None
                self.assertEqual(contained_fail.structured_content["diff_pixels"], 2)
                self.assertEqual(contained_fail.structured_content["bbox"], [12, 12, 25, 25])
                self.assertEqual(contained_fail.structured_content["expected_region"], box)
                self.assertFalse(contained_fail.structured_content["inside_expected_region"])

                #    - Combined region + expected_region reads each PPM only once and reports
                #      filtered count AND full-frame failure consistently.
                from neost_mcp.core.screen import read_ppm as real_read_ppm
                with mock.patch("neost_mcp.server.read_ppm", wraps=real_read_ppm) as read_spy:
                    combined = await client.call_tool(
                        "diff_screenshots",
                        {
                            "first_path": str(base),
                            "second_path": str(both),
                            "region": box,
                            "expected_region": box,
                        },
                    )
                self.assertEqual(read_spy.call_count, 2)
                self.assertFalse(combined.is_error)
                assert combined.structured_content is not None
                self.assertEqual(combined.structured_content["diff_pixels"], 1)
                self.assertEqual(combined.structured_content["bbox"], [12, 12, 12, 12])
                self.assertEqual(combined.structured_content["full_diff_pixels"], 2)
                self.assertEqual(combined.structured_content["full_bbox"], [12, 12, 25, 25])
                self.assertFalse(combined.structured_content["inside_expected_region"])

                # 2. Inside-only change passes full-frame containment.
                contained_ok = await client.call_tool(
                    "diff_screenshots",
                    {"first_path": str(base), "second_path": str(inside_only), "expected_region": box},
                )
                self.assertFalse(contained_ok.is_error)
                assert contained_ok.structured_content is not None
                self.assertEqual(contained_ok.structured_content["diff_pixels"], 1)
                self.assertFalse(contained_ok.structured_content["identical"])
                self.assertEqual(contained_ok.structured_content["bbox"], [12, 12, 12, 12])
                self.assertTrue(contained_ok.structured_content["inside_expected_region"])

                # 3. No-change (identical) passes full-frame containment.
                no_change = await client.call_tool(
                    "diff_screenshots",
                    {"first_path": str(base), "second_path": str(base), "expected_region": box},
                )
                self.assertFalse(no_change.is_error)
                assert no_change.structured_content is not None
                self.assertEqual(no_change.structured_content["diff_pixels"], 0)
                self.assertTrue(no_change.structured_content["identical"])
                self.assertIsNone(no_change.structured_content["bbox"])
                self.assertTrue(no_change.structured_content["inside_expected_region"])

                # 4. Invalid negative/inverted region or expected_region returns tool error.
                bad_expected = await client.call_tool(
                    "diff_screenshots",
                    {
                        "first_path": str(base),
                        "second_path": str(base),
                        "expected_region": [-1, 0, 10, 10],
                    },
                )
                self.assertTrue(bad_expected.is_error)

        anyio.run(_scenario)

    def test_stdio_console_entrypoint_handshakes_over_pipes(self):
        async def _scenario() -> None:
            script = Path(sys.executable).parent / "neost-mcp"
            if not script.is_file():
                self.skipTest("neost-mcp console script not installed in current interpreter")
            env = dict(os.environ)
            env["NEOST_ARTIFACT_ROOT"] = str(self.artifact_root)
            params = StdioServerParameters(command=str(script), env=env)
            async with Client(params) as client:
                tools = await client.list_tools()
                self.assertEqual({t.name for t in tools.tools}, EXPECTED_TOOLS)
                info_res = await client.call_tool("neost_info", {})
                self.assertFalse(info_res.is_error)
                assert info_res.structured_content is not None
                self.assertEqual(info_res.structured_content["neost_mode"], "binary")

        anyio.run(_scenario)


if __name__ == "__main__":
    unittest.main()
