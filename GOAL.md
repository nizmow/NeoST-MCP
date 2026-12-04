# NeoST-MCP — Goal & Handoff Document

## Goal

Build a standalone local Python package and **Model Context Protocol (MCP)** server (`neost-mcp`) that exposes headless [NeoST](https://github.com/habib256/neost) Atari ST/STE/MegaSTE emulation sessions to AI agents across multiple projects, while also providing a clean reusable Python library (`neost_harness` / `neost_mcp.client`) for deterministic scripts and CI tests.

This project extracts and generalizes the reusable NeoST harness originally developed in `AKM` (`/home/nizmow/Code/AKM`).

---

## Source Material to Import

Before starting implementation in the new repo, stage these reference files from `/home/nizmow/Code/AKM`:

| Source file in `AKM` | Role | Keep / Adapt |
|---|---|---|
| `scripts/neost_server.py` | Synchronous client for NeoST `0.6.5` `--server` protocol | Keep core intact; minor generalization |
| `scripts/neost_common.py` | `neost-headless` & ROM discovery, fresh output dirs, logged subprocesses | Keep & adapt for configurable defaults |
| `scripts/neost_host.py` | Session lifecycle, media wiring, tracked relative mouse coords | Generalize beyond MagiC |
| `scripts/neost_image.py` | Reflink image cloning & `mtools` FAT partition manipulation | Rename `MagiCImage` → `DiskImage`; make `verify_magic()` generic (`require_paths()`) |
| `scripts/neost_screen.py` | P6 PPM parsing, `diff_stats`, `bbox_inside` | Keep + add PPM→PNG encoding for MCP `ImageContent` |
| `scripts/test_neost_{server,host,image,screen,common}.py` | Unit + real-process protocol regression tests | Port into `tests/` |
| `docs/porting/NeoST_HOST.md` | Session boundary & non-goals contract | Adapt as architecture doc |
| `.agents/skills/neost/SKILL.md` | Operational gotchas (IKBD mouse, ROMs, cloning, frame timing) | Reference for tool docs/descriptions |

**Explicitly excluded (project-specific to AKM):**
- `scripts/neost_console.py` (coupled to AKM's `RUNARG.PRG` and `atari-text`)
- All `neost-*-smoke.py` scenario scripts
- Proprietary TOS ROMs or bootable MagiC/HDDRIVER disk images

---

## Target Architecture

Keep a strict two-layer separation so CI/test runners can import the Python library directly without MCP overhead:

```text
MCP Client (Claude / Antigravity / Cursor / etc.)
  └─ neost_mcp/server.py        Thin stdio MCP server (FastMCP / mcp SDK)
       ├─ neost_mcp/sessions.py Multi-session manager, per-session locks, TTL & reaper
       ├─ neost_mcp/keymap.py   Optional ASCII / named-key -> Atari ST scancode mapper
       └─ neost_mcp/core/       Reusable library (pure stdlib + optional mtools)
            ├─ server.py        NeoSTServer (--server protocol client)
            ├─ host.py          NeoSTHost (session lifecycle + mouse tracking)
            ├─ image.py         DiskImage (reflink clone + mtools ops)
            ├─ screen.py        PPM parser, pixel diff, PPM -> PNG encoder
            └─ common.py        Binary/ROM discovery, profiles, artifact dirs
```

### Runtime & Tooling Baseline
- **Python:** 3.11+ (tested on 3.13)
- **NeoST:** `0.6.5` (`neost-headless`, SHA-256 `a37c54c65ef882be8ed8cb1f75f87b548692d53bad13849b6244f0e8a24d3af8` from `github:habib256/neost`; `mise.toml` can mirror AKM's AppImage install/extract)
- **Transport:** `stdio` (local MCP server invoked via `uv run` / `uvx` / installed console script `neost-mcp`)
- **Host dependency:** `mtools` (`mdir`, `mmd`, `mcopy`, `mdel`, `mdeltree`) only when disk image tools are called

---

## Core Safety & Operational Invariants

Preserve every safety guarantee already established in AKM's harness:

1. **Never mutate source disk images.** Any `--acsi` image passed to a session must be cloned first (`cp --reflink=auto` with fallback) into the session's artifact directory. Never expose a flag that mounts a caller's source `.img` writable in place.
2. **Fresh artifact directory per session.** Never reuse an existing directory; always keep `protocol.log` and `diagnostics.log` separate and preserved on failure/timeout.
3. **Bounded execution.** Enforce upper bounds on `run_frames` and per-command timeouts; on timeout or transport error, terminate/reap the `neost-headless` process cleanly and mark the session dead.
4. **No leaked emulator processes.** Track all active sessions in a registry with `atexit` + `SIGTERM`/`SIGINT` cleanup and an optional idle session timeout.
5. **Lockstep serialization.** Each `NeoSTServer` owns a synchronous stdin/stdout pipe; guard every session with a lock so concurrent MCP tool calls cannot interleave protocol lines.
6. **Protocol hygiene.** Validate all arguments (no CR/LF/NUL injection, scancodes `1..127`, valid addresses/slots) before writing to stdin so protocol errors never desynchronize the stream.
7. **Relative IKBD mouse discipline.** Never send large single relative deltas; split via `move(dx, dy, step=8, frames=1)`, synthesize clicks as press → frame → release, and require explicit calibration before absolute `move_to(x, y)`.

---

## Proposed MCP Tool Surface

### 1. Discovery & Session Lifecycle
- `neost_info` — Report discovered `neost-headless` path/version, available ROMs/presets, `mtools` availability, and artifact root.
- `session_start` — Start a headless NeoST session with explicit options (`machine`, `mem`, `mono`, `rom` or preset name, `gemdos_dir`, `acsi_source` + `partition_offset` [auto-cloned], `auto`, `extra_options`, `slots`, `timeout`). Returns `session_id`, NeoST `hello` identity, artifact directory, and cloned disk path if any.
- `session_list` — List active sessions (ID, frame count, machine/ROM, uptime, artifact dir).
- `session_close` — Cleanly send `quit`, verify zero exit status, release resources (keep artifacts on disk unless `delete_artifacts=True`).

### 2. Execution & State Slots
- `run_frames(session_id, count, timeout?)` — Advance `count` frames; returns `Observation` (`frame`, `screen` hash, `ram` hash, `probes`).
- `observe(session_id)` — Query current `Observation` without advancing frames.
- `save_state(session_id, slot)` / `load_state(session_id, slot)` — Instant RAM/device snapshotting for fast interactive iteration (note in tool docstring: does *not* snapshot disk media).
- `export_state(session_id, slot, path)` / `import_state(session_id, slot, path)` — Persist/restore state files.

### 3. Input
- `calibrate_mouse(session_id, width=640, height=400)` — Sweep to bottom-left origin for tracked absolute coordinates.
- `mouse_move(session_id, x, y)` / `mouse_move_rel(session_id, dx, dy, step=8, frames=1)` — Absolute (post-calibration) or relative movement.
- `mouse_click(session_id, x?, y?, button=1, frames=1)` — Optional move + press/hold/release click.
- `key_press(session_id, scancode, frames=1)` / `key_chord(session_id, scancodes, frames=1)` — Raw Atari ST scancode input.
- `type_text(session_id, text, layout="us", key_frames=1, gap_frames=1)` — Ergonomic text typing mapped to ST scancodes (plus named keys like `Return`, `Escape`, `Tab`, `Backspace`, `F1`–`F10`, arrows).
- `joy_set(session_id, port1, port0?)` — Joystick state.
- `play_script(session_id, script)` — Raw NeoST `play` script.

### 4. Inspection & Vision
- `screenshot(session_id, name?, return_image=True)` — Capture P6 PPM, convert to PNG, return MCP `ImageContent` (`image/png`) plus saved file path and dimensions.
- `diff_screenshots(first_path, second_path, region?)` — Pixel diff count and inclusive bounding box (`diff_stats`), optionally checked against a region (`bbox_inside`).
- `peek(session_id, address, length)` — Read 1..4096 bytes of guest RAM (hex + printable ASCII preview).
- `probe_add(session_id, name, address, length)` — Register a 1/2/4-byte memory probe returned in every `Observation`.
- `read_logs(session_id, stream="diagnostics", tail_lines=100)` — Inspect `protocol.log` or `diagnostics.log`.

### 5. Media & Disk Preparation
- `disk_clone(source, destination?, partition_offset=1024, require_paths?)` — Clone a disk image into the scratch/artifact area so it can be staged before `session_start`.
- `disk_ls(image_path, guest_path="::/", partition_offset=1024)` — List files in a cloned image.
- `disk_copy_in(image_path, local_path, guest_path, partition_offset=1024)` — Copy host file into a cloned image (reject mutating non-cloned images or require cloned/managed image tracking).
- `disk_copy_out(image_path, guest_path, local_path, partition_offset=1024)` — Extract file from a disk image.
- `disk_mkdir` / `disk_remove` — Directory/file management on a cloned image.
- `floppy_insert(session_id, drive, path)` / `floppy_eject(session_id, drive)` — Live A:/B: floppy swap.

---

## Configuration

Support zero-config defaults (auto-discover `neost-headless` on `PATH` and bundled EmuTOS ROMs) plus overrides via environment variables and an optional TOML config file (`NEOST_MCP_CONFIG` or `~/.config/neost-mcp/config.toml`):

- `NEOST_HEADLESS` — Explicit path to `neost-headless`
- `NEOST_APPIMAGE` — Optional fallback AppImage path
- `NEOST_ROM_DIR` — Directory searched for named ROMs
- `NEOST_ARTIFACT_ROOT` — Base directory for per-session artifact folders (default: OS temp dir or `~/.cache/neost-mcp/runs`)
- `NEOST_MAX_SESSIONS` — Concurrency cap (e.g., `4`)
- `NEOST_IDLE_TIMEOUT` — Auto-close idle sessions after N seconds (e.g., `900`)
- Named machine/ROM profiles in TOML (e.g., `emutos-st`, `tos206-megaste`) so projects don't repeat boilerplate flags

---

## Milestones

1. **Bootstrap & Core Library Extraction**
   - Set up `pyproject.toml` (`uv` / `hatchling` or `setuptools`), `mise.toml` (pinning NeoST `0.6.5`), and `src/neost_mcp/core/`.
   - Port `neost_{server,common,host,image,screen}.py` and generalize `MagiCImage` → `DiskImage`.
   - Add pure-Python stdlib PPM→PNG encoder (no Pillow required) to `screen.py`.
   - Port and pass all unit tests + real-process `test_neost_server.py`.

2. **Session Manager & Ergonomics**
   - Implement `SessionManager` (IDs, per-session locks, cloned-image tracking, idle TTL, signal/`atexit` teardown).
   - Implement Atari ST scancode table (`keymap.py`) for `us`, `uk`, and `de` layouts with unit tests.
   - Implement config/profile loader.

3. **MCP Server Layer**
   - Wire tools using the official Python `mcp` SDK (`FastMCP`, stdio transport).
   - Return `ImageContent` (`image/png`) from `screenshot`.
   - Write MCP-level integration tests (in-process client calling tools against a real `neost-headless` + bundled EmuTOS boot, screenshot, save/load, peek, and clean close).

4. **Packaging & Local Registration**
   - Provide `README.md` with installation and MCP client configuration snippets (`uvx` / local path).
   - Add a companion `SKILL.md` (optional) teaching agents best practices for interactive Atari debugging via the MCP tools.
   - Verify end-to-end from a real MCP client session.

---

## Open Decisions for the New Session

1. **Package/tool manager:** `uv` + `pyproject.toml` (recommended for easy `uvx` / `uv run --directory` MCP registration) vs. `mise` + venv?
2. **Disk write guard:** Should `disk_copy_in`/`disk_mkdir`/`disk_remove` *only* operate on images created by `disk_clone` (or inside `NEOST_ARTIFACT_ROOT`) to guarantee an agent can never modify an external master `.img`? (Recommended: yes.)
3. **Keyboard layouts for `type_text`:** Start with `us` + `uk` + `de` (matching AKM's locales), or `us` first?
4. **Repository relationship to AKM:** Once `neost-mcp` stabilizes, AKM can optionally depend on its core library instead of maintaining duplicate `scripts/neost_*.py` files—keep the core API compatible enough to make that painless.
