---
name: neost-mcp
description: Operate headless Atari ST/STE/MegaSTE emulation via the neost-mcp MCP tools for interactive testing, UI verification, disk staging, and debugging.
---

# Debugging Atari ST Software with `neost-mcp`

Use this workflow when driving headless NeoST sessions through the `neost-mcp` MCP server.

## 1. Default Workflow

Follow the core loop **start → advance/wait → screenshot → interact → close**:

1. **Start:** Call `session_start(profile="emutos-st")` (built-in profiles: `emutos-st`, `emutos-ste`, `emutos-mono`, `emutos-megaste`, or explicit `machine`/`mem`/`mono`/`rom`). Call `neost_info` first if you don't know which ROMs or custom profiles are available.
2. **Advance / wait:** Use `run_until_change` when waiting for an app launch or initial draw, `run_until_stable(session_id, return_image=True)` to wait for redraws to settle and inspect the PNG in one call, or `run_frames` for fixed frame steps.
3. **Inspect:** Call `screenshot(session_id, grid=True)` (or pass `grid=True, return_image=True` to `run_until_stable` / `run_until_change`) when you need exact `(x, y)` coordinates for clicking GEM desktop icons, menus, or dialog buttons.
4. **Interact:** Use `mouse_click`, `mouse_drag`, `mouse_move`, `key_press`, and `type_text`. Absolute mouse tools auto-calibrate against the live framebuffer resolution on first use and after `load_state` or mode switches.
5. **Close:** Always call `session_close(session_id)` when finished so the emulator exits cleanly and releases its concurrency slot.

Record the exact ROM, machine, memory, and disk image used — frame counts and input timing only transfer across identical configurations.

## 2. Fast Iteration with State Slots

Booting TOS or MagiC takes hundreds to thousands of frames. Avoid re-booting on every test step:

1. Boot to your ready state: use `run_until_change` if you need to wait for boot or an app launch to start drawing (note it stops on the first screen change and returns no image by default), then wait for redraws to settle with `run_until_stable(session_id, return_image=True)` (or take a `screenshot(session_id)`). Visually confirm from the returned PNG that the desktop or application is actually ready — don't assume a frame count or a single screen change proves boot completed.
2. Once visually confirmed ready, save a checkpoint with `save_state(session_id, slot=0)`.
3. Iterate by restoring with `load_state(session_id, slot=0)` between experiments.

> **Important:** `save_state` / `load_state` snapshot machine RAM and hardware registers only — they do **not** revert writes made to an ACSI disk image or GEMDOS host directory. If a test mutates disk media, re-stage a fresh clone before starting a new session.

## 3. Safe Disk & Floppy Staging

Never try to mount master disk images writable. Follow the exact path handoff:

1. `disk_clone(source="/path/to/master.img")` or `disk_create_ahdi(...)` → returns a tracked cloned `path` (also `image_path`) inside `artifact_root` plus its `partition_offset`.
2. Stage binaries or fixtures onto that clone by passing that `path` as `image_path` to `disk_mkdir`, `disk_copy_in`, `disk_remove`, or `disk_ls` (all `guest_path` arguments must start with `::`, e.g., `"::/AUTO/APP.PRG"`, using 8.3 TOS filenames; `disk_ls` reports the effective `partition_offset`, including when auto-detected). If you selected a non-default partition with an explicit `partition_offset`, pass that same `partition_offset` to subsequent `disk_*` calls so they target the same partition instead of re-running auto-detection.
3. Start the emulator with `session_start(..., acsi_source=<cloned_path>)` — `session_start` makes a fresh per-session clone and returns its path as `cloned_disk` so your staged image stays reusable.
4. Run your test and call `session_close(session_id)` before passing `cloned_disk` as `image_path` (plus the same `partition_offset` if you targeted a non-default partition) to `disk_ls` / `disk_copy_out` (note `disk_copy_out` can overwrite an existing host file at `local_path`).
5. For floppies, pass `floppy_a` and/or `floppy_b` directly to `session_start` when the guest needs the floppy present at boot, or swap at runtime with `floppy_insert(session_id, drive="A", path="/path/to/disk.st")` and `floppy_eject`. Passing `floppy_a` overrides only the default/profile `no_disk=True` (explicit `no_disk=True` or `--no-disk` in `extra_options` is rejected as a conflict). Both `session_start(floppy_a/b=...)` and `floppy_insert` clone the `.st`/`.msa`/`.dim` into `<session>/floppies/` so the source floppy is never modified; `floppy_eject` simply ejects the drive without cloning.

## 4. Visual Verification & Diff Conventions

A clean emulator exit or elapsed frame count does not prove a guest program worked.

- Call `screenshot(session_id, name="before.ppm")` and `screenshot(session_id, name="after.ppm")` to inspect rendered PNGs directly (note `screenshot` always writes `.ppm`/`.png` artifacts even when `return_image=False`).
- Pass `grid=True` (with optional `grid_step=50`) to `screenshot(session_id, grid=True)`, or `grid=True, return_image=True` to `run_until_stable` / `run_until_change` (which default to `return_image=False`), to render a coordinate grid into a separate `screenshots-grid/` PNG while keeping raw `.ppm`, `.png`, and `screen_hash` untouched for `diff_screenshots`.
- **`diff_screenshots` modes & coordinates:** Input boxes are half-open `[left, top, right, bottom]` (`0 <= left < right`, `0 <= top < bottom`), while returned `bbox` is inclusive `[min_x, min_y, max_x, max_y]` (or `null` when identical):
  - Use `diff_screenshots(first_path, second_path, expected_region=[left, top, right, bottom])` for a **full-frame containment check** (`inside_expected_region: true`) proving nothing changed outside the expected box.
  - Use `diff_screenshots(first_path, second_path, region=[left, top, right, bottom])` for a **region-filtered comparison** that counts changes only inside that box (ignoring pixels outside it).

## 5. Input Controls (Primary & Advanced)

- **Primary mouse gestures:** `mouse_click(session_id, x=..., y=..., button="left")` (supports `"left"`/`"right"`/`"both"` or `1`/`2`/`3`, plus `clicks=2, gap_frames=3` for GEM double-clicks), `mouse_drag(session_id, x1, y1, x2, y2)` (for rubber-band selection, moving windows, or dragging icons), and `mouse_move(session_id, x, y)`. All three auto-calibrate against the live framebuffer size on first use and after `load_state` or resolution changes.
- **Typing & named keys:** `type_text` and `key_press` default to the session's effective `keyboard_layout` (precedence: per-call `layout` > `session_start(keyboard_layout=...)` > profile `keyboard_layout` > TOS ROM header `os_conf` auto-detection > `"us"`). Pass an explicit `layout` (`"us"`, `"uk"`, or `"de"`) or set `keyboard_layout` at `session_start` when running an OS override like German MagiC (`KEYB_SYS`) on top of a different base ROM. Use `key_press(session_id, key="Return")` (or `"Escape"`, `"Tab"`, `"Backspace"`, `"F1"`–`"F10"`, `"Up"`/`"Down"`/`"Left"`/`"Right"`, `"Undo"`, `"Help"`, `"Ctrl+C"`, `"Alt+F4"`).
- **Advanced controls:** Call `calibrate_mouse` only when you need to force a re-sync or override screen dimensions (returns `width`, `height`, `screen_size`, `screen_hash`, plus legacy `screen: [w, h]`); use `mouse_move_rel` (`step=8`), `key_press(scancode=...)`, raw `key_chord`, `joy_set`, or `play_script` when you need low-level IKBD/scripted control.

## 6. Memory Inspection & Crash/Hang Triage

- Use `probe_add(session_id, name, address, length)` (1, 2, or 4 bytes) to watch key guest variables (e.g., `_frclock` at `0x466`, `_hz_200` at `0x4BA`, or app status words) on every `Observation` without side effects.
- Use `peek(session_id, address, length)` (`1..4096` bytes) to inspect guest RAM buffers, basepages, or screen memory.
- If a command times out or the emulator exits unexpectedly, the session is marked dead and its logs are preserved: immediately call `read_logs(session_id, stream="diagnostics")` and `read_logs(session_id, stream="protocol")` to see what happened.
