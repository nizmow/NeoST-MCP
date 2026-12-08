---
name: neost-mcp
description: Operate headless Atari ST/STE/MegaSTE emulation via the neost-mcp MCP tools for interactive testing, UI verification, disk staging, and debugging.
---

# Debugging Atari ST Software with `neost-mcp`

Use this workflow when driving headless NeoST sessions through the `neost-mcp` MCP server.

## 1. Check Environment & Pick a Profile

Start by calling `neost_info` if you don't know which ROMs or named profiles are available.

- Use a named profile (`emutos-st`, `emutos-ste`, `emutos-mono`, `emutos-megaste`, or a custom profile from `config.toml`) or pass explicit `machine`, `mem`, `mono`, and `rom` arguments to `session_start`.
- Record the exact ROM, machine, memory, and disk image used — frame counts and input timing only transfer across identical configurations.
- Always call `session_close` when finished so the emulator exits cleanly and releases its concurrency slot.

## 2. Fast Iteration with State Slots

Booting TOS or MagiC takes hundreds to thousands of frames. Avoid re-booting on every test step:

1. Start the session and advance through boot: use `run_until_change` first when waiting for an app launch or initial screen draw, then `run_until_stable(session_id, return_image=True)` to wait for redraws to settle and inspect the PNG in a single tool call.
2. Verify boot visually from the screenshot (don't assume a frame count alone proves the desktop or application loaded).
3. Save a checkpoint with `save_state(session_id, slot=0)`.
4. Iterate by restoring with `load_state(session_id, slot=0)` between experiments.

> **Important:** `save_state` / `load_state` snapshot machine RAM and hardware registers only — they do **not** revert writes made to an ACSI disk image or GEMDOS host directory. If a test mutates disk media, re-stage a fresh clone before starting a new session.

## 3. Safe Disk & Floppy Staging

Never try to mount master disk images writable. Follow the clone-stage-boot-extract loop:

1. `disk_clone(source="/path/to/master.img")` → returns a tracked cloned `path` inside `artifact_root`.
2. Stage binaries or fixtures onto that clone with `disk_mkdir`, `disk_copy_in`, or `disk_remove` (all `guest_path` arguments must start with `::`, e.g., `"::/AUTO/APP.PRG"`, using 8.3 TOS filenames).
3. Start the emulator with `session_start(..., acsi_source=<cloned_path>)` — `session_start` makes a fresh per-session clone so your staged image stays reusable.
4. Run your test and call `session_close(session_id)` before mutating or inspecting the session's `cloned_disk` with `disk_ls` / `disk_copy_out`.
5. For floppies, use `floppy_insert(session_id, drive="A", path="/path/to/disk.st")` — the server automatically clones the `.st` into `<session>/floppies/` before inserting so the source floppy is never modified.

## 4. Visual Verification

A clean emulator exit or elapsed frame count does not prove a guest program worked.

- Call `screenshot(session_id, name="before.ppm")` and `screenshot(session_id, name="after.ppm")` to inspect rendered PNGs directly.
- Pass `grid=True` (with optional `grid_step=50`) to `screenshot(session_id, grid=True)`, or `grid=True, return_image=True` to `run_until_stable` / `run_until_change` (which default to `return_image=False`), when you need exact `(x, y)` pixel coordinates for clicking GEM desktop icons, menus, or dialog buttons — the coordinate grid is rendered into a separate `screenshots-grid/` PNG while keeping raw `.ppm`, `.png`, and `screen` hashes untouched for `diff_screenshots`.
- Use `diff_screenshots(first_path, second_path, region=[left, top, right, bottom])` to verify whether a UI region actually changed and check whether changes stayed inside an expected bounding box.

## 5. Input Discipline (IKBD Mouse & Keyboard)

- **Mouse:** NeoST exposes relative IKBD mouse packets only. `mouse_move(x, y)`, `mouse_click(x, y)`, and `mouse_drag(x1, y1, x2, y2)` automatically calibrate against the live framebuffer resolution on first use (and re-calibrate automatically after `load_state` or a resolution change). Call `calibrate_mouse(session_id)` explicitly if you need to re-sync (omit `width`/`height` to auto-detect live dimensions, or pass them explicitly).
- **Buttons, double-clicks, and drags:** `mouse_click` and `mouse_drag` accept `"left"`/`"right"`/`"both"` as well as `1`/`2`/`3`. Use `mouse_click(..., clicks=2, gap_frames=3)` for GEM double-clicks (e.g. opening desktop icons or files) and `mouse_drag(session_id, x1, y1, x2, y2)` for rubber-band selection, moving windows, or dragging icons.
- **Relative moves:** Prefer `mouse_move_rel` with default `step=8` — large single relative deltas can be clamped by TOS/IKBD.
- **Typing:** `type_text` and `key_press` default to the session's effective `keyboard_layout` (precedence: per-call `layout` > `session_start(keyboard_layout=...)` > profile `keyboard_layout` > TOS ROM header `os_conf` auto-detection > `"us"`). Pass an explicit `layout` (`"us"`, `"uk"`, or `"de"`) or set `keyboard_layout` at `session_start` when running an OS override like German MagiC (`KEYB_SYS`) on top of a different base ROM.
- **Named keys & chords:** Use `key_press(session_id, key="Return")` (or `"Escape"`, `"Tab"`, `"Backspace"`, `"F1"`–`"F10"`, `"Up"`/`"Down"`/`"Left"`/`"Right"`, `"Undo"`, `"Help"`, `"Ctrl+C"`, `"Alt+F4"`). Use `key_press(session_id, scancode=...)` or `key_chord` when you need raw Atari ST scancodes (`1..127`).

## 6. Memory Inspection & Crash/Hang Triage

- Use `probe_add(session_id, name, address, length)` (1, 2, or 4 bytes) to watch key guest variables (e.g., `_frclock` at `0x466`, `_hz_200` at `0x4BA`, or app status words) on every `Observation` without side effects.
- Use `peek(session_id, address, length)` (`1..4096` bytes) to inspect guest RAM buffers, basepages, or screen memory.
- If a command times out or the emulator exits unexpectedly, the session is marked dead and its logs are preserved: immediately call `read_logs(session_id, stream="diagnostics")` and `read_logs(session_id, stream="protocol")` to see what happened.
