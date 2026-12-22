# NeoST-MCP

A local **Model Context Protocol (MCP)** server (`neost-mcp`) and reusable pure-stdlib Python harness (`neost_mcp.core`) for driving headless [NeoST](https://github.com/habib256/neost) Atari ST/STE/MegaSTE emulation sessions.

## Quickstart

### 1. Prerequisites
- **[uv](https://docs.astral.sh/uv/)** (`uvx` on your `PATH`)
- **NeoST `0.7.2`** (`neost-headless` on `PATH`, or the NeoST AppImage)
- **`mtools`** *(optional — only needed for `disk_*` FAT image tools)*

### 2. Add `neost-mcp` to your MCP client with `uvx`

Run directly from GitHub without cloning the repo (pin `@v0.3.0[mcp]` for reproducible runs, or omit `@v0.3.0` to track `main`; the `[mcp]` extra installs the MCP server dependencies):

**Antigravity (`~/.gemini/config/mcp_config.json`) / Claude Desktop / Cursor:**

```json
{
  "mcpServers": {
    "neost": {
      "command": "uvx",
      "args": [
        "--from",
        "git+https://github.com/nizmow/NeoST-MCP@v0.3.0[mcp]",
        "neost-mcp"
      ],
      "env": {
        "NEOST_HEADLESS": "/path/to/neost-headless"
      }
    }
  }
}
```

*(Omit `"env"` if `neost-headless` is already on `PATH` or configured in `~/.config/neost-mcp/config.toml`. You can also set `"NEOST_APPIMAGE": "/path/to/NeoST-0.7.2-x86_64.AppImage"` instead of `NEOST_HEADLESS`.)*

**Claude Code:**

```bash
claude mcp add neost -- uvx --from 'git+https://github.com/nizmow/NeoST-MCP@v0.3.0[mcp]' neost-mcp
```

**Python CI / Test Harnesses (zero dependencies):**

Installing without `[mcp]` pulls **zero third-party packages** — only pure-stdlib `neost_mcp.core`, `keymap`, `config`, and `sessions`:

```bash
pip install git+https://github.com/nizmow/NeoST-MCP@v0.3.0
# or with uv:
uv add git+https://github.com/nizmow/NeoST-MCP@v0.3.0
```

### 3. Default Workflow (Verify it works)

The standard interactive loop is **start → advance/wait → screenshot → interact → close**:

1. `session_start(profile="emutos-st")` → launches a headless Atari ST (call `neost_info` first if unsure which ROMs or profiles exist)
2. `run_until_stable(session_id, return_image=True)` (or `run_until_change` / `run_frames`) → waits for boot or UI redraws to settle
3. `screenshot(session_id, grid=True)` → returns a PNG `ImageContent` with an optional coordinate-grid overlay for reading exact `(x, y)` coordinates
4. `mouse_click` / `mouse_drag` / `key_press` / `type_text` → interact with the guest (absolute mouse tools auto-calibrate on first use)
5. `session_close(session_id)` → cleanly exits NeoST and releases the session slot

---

## Configuration & Profiles

NeoST-MCP works with zero configuration (auto-discovering `neost-headless` on `PATH` and its bundled EmuTOS ROM `etos192us.img`). You can customize defaults via an optional TOML file (`NEOST_MCP_CONFIG` or `~/.config/neost-mcp/config.toml`) and environment variables (env vars take precedence over TOML).

### Example `~/.config/neost-mcp/config.toml`

```toml
headless = "~/.local/share/mise/installs/github-habib256-neost/0.7.2/squashfs-root/usr/bin/neost-headless"
rom_dir = "~/atari/roms"
artifact_root = "~/.cache/neost-mcp/runs"
max_sessions = 4
idle_timeout = 900
default_timeout = 180
max_run_frames = 500000

[profiles.tos206-megaste]
machine = "megaste"
mem = "4m"
mono = true
rom = "tos206uk.img"
extra_options = ["--fastfdc"]
slots = 64
timeout = 120
```

Built-in presets (always available): `emutos-st`, `emutos-ste`, `emutos-mono`, `emutos-megaste`.

### Environment Variables

| Variable | Purpose | Default |
|---|---|---|
| `NEOST_MCP_CONFIG` | Explicit path to TOML config file | `~/.config/neost-mcp/config.toml` (if present) |
| `NEOST_HEADLESS` | Explicit path to `neost-headless` | Discovered on `PATH` |
| `NEOST_APPIMAGE` | Fallback NeoST AppImage path | None |
| `NEOST_ROM_DIR` | Directory searched for named `.img`/`.rom` files | None (bundled EmuTOS used) |
| `NEOST_ARTIFACT_ROOT` | Base directory for per-session artifacts & cloned disks | `<tempdir>/neost-mcp/runs` |
| `NEOST_MAX_SESSIONS` | Maximum concurrent active sessions | `4` |
| `NEOST_IDLE_TIMEOUT` | Auto-close idle sessions after N seconds (`0` disables) | `900` |
| `NEOST_DEFAULT_TIMEOUT` | Default per-command timeout in seconds | `180` |
| `NEOST_MAX_RUN_FRAMES` | Upper bound on frames per tool call | `500000` |

---

## MCP Tool Reference (36 Tools)

Execution, state-load, screenshot, keyboard, and mouse tools return normalized observation fields: `frame`, `screen_hash` (16-hex framebuffer hash), legacy `screen` (framebuffer hash, except `calibrate_mouse` where legacy `screen` remains `[width, height]`), and optional `ram` / `probes`. Tools that report framebuffer dimensions expose explicit `width`, `height`, and `screen_size: [width, height]`. All 36 tools publish MCP `ToolAnnotations` (`readOnlyHint`, `destructiveHint`, `idempotentHint`, `openWorldHint`) in `tools/list`.

### 1. Discovery & Session Lifecycle
| Tool | Description |
|---|---|
| `session_start` | Start an isolated headless session (auto-clones `acsi_source` into `cloned_disk` and optional `floppy_a`/`floppy_b` into `<session>/floppies/`; sets `keyboard_layout` via explicit arg > profile > TOS ROM `os_conf` > `us`) |
| `session_close` | Send `quit`, verify zero exit status, release slot (keeps artifacts unless `delete_artifacts=True`) |
| `session_list` | List active sessions with frame count, machine/ROM, uptime, and artifact directory |
| `neost_info` | Report discovered `neost-headless` / AppImage, version, ROMs, profiles, `mtools`, and limits |

### 2. Execution & State Slots
| Tool | Description |
|---|---|
| `run_until_stable` | Advance in `step`-frame chunks until screen hash stays unchanged for `stable_steps` steps (optional `return_image=True` PNG and `grid=True`/`grid_step` overlay) |
| `run_until_change` | Advance in `step`-frame chunks until screen hash differs from the starting frame (optional `return_image=True` PNG and `grid=True`/`grid_step` overlay) |
| `run_frames` | Advance `count` frames (bounded by `max_run_frames`) and return normalized `Observation` |
| `observe` | Query current `Observation` (`frame`, `screen_hash`, legacy `screen`, optional `ram` and `probes`) |
| `save_state` | Snapshot machine RAM/device state to an in-memory slot (does **not** snapshot disk media) |
| `load_state` | Restore machine RAM/device state from an in-memory slot |
| `export_state` | Export an in-memory state slot to a file inside `artifact_root` (overwrites existing target file) |
| `import_state` | Import a state file into an in-memory slot |

### 3. Input (Primary & Advanced)
| Tool | Description |
|---|---|
| `mouse_click` | Optional move to `(x, y)` + click (`button`: `1`/`"left"`, `2`/`"right"`, `3`/`"both"`; `clicks=2` + `gap_frames` for double-click; lazy `auto_calibrate`) |
| `mouse_drag` | Move to `(x1, y1)`, hold `button` (`1`/`"left"`, `2`/`"right"`, `3`/`"both"`), drag smoothly to `(x2, y2)`, and release (lazy `auto_calibrate`) |
| `mouse_move` | Move to absolute `(x, y)` coordinates (bounds-checked; lazy `auto_calibrate`) |
| `key_press` | Press/release either named `key` (`Return`, `F1`, `Up`, `Ctrl+C`, etc.) or raw `scancode` (`1..127`); `layout` defaults to the session's `keyboard_layout` |
| `type_text` | Type literal text mapped to ST scancodes (`layout` defaults to the session's `keyboard_layout`: explicit `session_start` > profile > TOS ROM `os_conf` > `us`; override with `us`, `uk`, `de`) |
| `calibrate_mouse` | *Advanced:* manually sweep IKBD mouse to bottom-left origin (auto-detects live screen size when both `width` and `height` are omitted; single dimension defaults the other to `640` / `400`; returns `width`/`height`/`screen_size`/`screen_hash` plus legacy `screen: [w, h]`) |
| `mouse_move_rel` | *Advanced:* move relatively by `(dx, dy)` in small IKBD steps (`step=8`) |
| `key_chord` | *Advanced:* hold a sequence of raw Atari ST scancodes (`1..127`) together, then release in reverse |
| `joy_set` | *Advanced:* set port 1 (and optional port 0) Atari joystick bitmask (`0..255`) |
| `play_script` | *Advanced:* execute a raw NeoST `play` input script |

### 4. Inspection & Vision
| Tool | Description |
|---|---|
| `screenshot` | Capture raw P6 PPM + PNG artifacts (even when `return_image=False`) and optionally return MCP `ImageContent` (`image/png`) + metadata (set `grid=True`, `grid_step=50` for a separate `screenshots-grid/` overlay without altering raw `.ppm`/`.png`) |
| `diff_screenshots` | Compare two P6 PPMs: use half-open `region=[left, top, right, bottom]` to filter pixel counts/inclusive `bbox` inside a box, or `expected_region=[left, top, right, bottom]` for a full-frame containment check (`inside_expected_region`) proving nothing changed outside the box |
| `peek` | Read `1..4096` bytes of guest RAM (`0..0xFFFFFF`) as hex + printable ASCII preview |
| `probe_add` | Register a 1/2/4-byte memory probe included in every subsequent `Observation` |
| `read_logs` | Tail `diagnostics.log` or `protocol.log` (works for active and recently closed/dead sessions) |

### 5. Media & Disk Preparation
Disk handoff: `disk_create_ahdi` and `disk_clone` return `path` (also `image_path`) and `partition_offset` to pass as `image_path` to `disk_*` tools and as `acsi_source` to `session_start`. `session_start` clones `acsi_source` into a per-session `cloned_disk` — after `session_close`, pass `cloned_disk` as `image_path` to `disk_ls` / `disk_copy_out`. When a clone or session targeted a non-default partition via an explicit `partition_offset`, pass that same `partition_offset` to subsequent `disk_*` calls so they inspect or modify the same partition instead of re-running auto-detection.

| Tool | Description |
|---|---|
| `disk_create_ahdi` | Create a disposable non-bootable Atari AHDI + FAT16 ACSI image inside `artifact_root` (returns `path` / `image_path` and `partition_offset`) |
| `disk_clone` | Atomically clone a disk image into `artifact_root` (reflink when supported) and register it writable (returns `path` / `image_path` and `partition_offset`) |
| `disk_ls` | List files inside a FAT image via `mtools` (read-only; `guest_path` must use `::` prefix; returns the effective `partition_offset`, including when auto-detected) |
| `disk_copy_in` | Copy a host file into a tracked cloned disk image (may overwrite target `guest_path`) |
| `disk_copy_out` | Extract a guest file from a disk image to an explicit host `local_path` (read-only on image; may overwrite existing host file) |
| `disk_mkdir` | Create a directory inside a tracked cloned disk image |
| `disk_remove` | Remove a file or directory tree inside a tracked cloned disk image |
| `floppy_insert` | Clone a floppy image into `<session>/floppies/` and insert into drive A or B |
| `floppy_eject` | Eject floppy from drive A or B |

---

## Core Safety Guarantees

- **Source images are never mutated in place:** ACSI images (`acsi_source`) and boot floppies (`floppy_a`/`floppy_b`) passed to `session_start`, as well as runtime floppies passed to `floppy_insert`, are always cloned into the session artifact directory. Raw `--acsi`, `--hd`, `--sd1`, `--sd2`, `--from-cfg`, writable `--usb1`/`--usb2`, and `--disk`/`--diskb`/`--disk-at` without `--disk-ro` are rejected.
- **Strict disk write guard:** `disk_copy_in`, `disk_mkdir`, and `disk_remove` only operate on tracked clones inside `NEOST_ARTIFACT_ROOT` that are not mounted by any active or closing session, and every `mtools` guest operand must use the `::` namespace.
- **Bounded execution & process cleanup:** Commands share a single deadline across non-blocking stdin writes and stdout replies; transport errors, timeouts, idle expiry, client disconnect, `atexit`, and `SIGTERM`/`SIGINT` all reap `neost-headless` cleanly while preserving `protocol.log` and `diagnostics.log`.

---

## Architecture

NeoST-MCP keeps a strict two-layer separation so CI and regression scripts can import `neost_mcp.core` directly without MCP dependencies:

```text
MCP Client (Antigravity / Claude / Cursor / etc.)
  └─ neost_mcp/server.py      Thin stdio MCP server (MCP SDK v2, 36 tools)
       ├─ neost_mcp/sessions.py  Multi-session manager, per-session locks, idle reaper, disk guard
       ├─ neost_mcp/keymap.py    Atari ST IKBD scancode tables (us, uk, de) + named keys/chords
       ├─ neost_mcp/config.py    Zero-config defaults + TOML config + env overrides + profiles
       └─ neost_mcp/core/        Reusable pure-stdlib library (optional host mtools)
            ├─ server.py         NeoSTServer (--server protocol client)
            ├─ host.py           NeoSTHost (session lifecycle + calibrated mouse tracking)
            ├─ image.py          DiskImage (atomic reflink clone + mtools FAT ops)
            ├─ screen.py         P6 PPM parser, pixel diff/bbox, pure-stdlib PPM → PNG encoder
            └─ common.py         Binary/ROM discovery, fresh artifact dirs, logged subprocesses
```

## Using the Python Core Library Directly

`neost_mcp.core` depends only on the Python standard library:

```python
from pathlib import Path
from neost_mcp.core import (
    NeoSTHost,
    acquire_headless,
    create_output,
    ppm_to_png,
    resolve_rom,
)

headless, app_root = acquire_headless()
rom = resolve_rom(None, app_root)
output = create_output(None, parent=Path("/tmp/neost-runs"), prefix="demo")

with NeoSTHost(headless, rom, output, options=["--machine", "st", "--mem", "4m", "--no-disk"]) as host:
    host.boot(120)
    ppm = host.screenshot("desktop.ppm")
    png = ppm_to_png(ppm)
    print(f"Captured {png}")
```

## Optional Companion Agent Skill

An optional companion skill lives at [skills/neost-mcp/SKILL.md](skills/neost-mcp/SKILL.md). The MCP server works standalone without it, but symlinking it teaches agents multi-step Atari debugging workflows (state-slot checkpoint loops, visual diff verification, localized typing, and crash triage):

```bash
# Antigravity (global across all projects)
mkdir -p ~/.gemini/config/skills
ln -s /path/to/NeoST-MCP/skills/neost-mcp ~/.gemini/config/skills/neost-mcp

# Claude Code / generic .agents clients
mkdir -p ~/.agents/skills
ln -s /path/to/NeoST-MCP/skills/neost-mcp ~/.agents/skills/neost-mcp
```

## Upgrading NeoST from 0.6.5

NeoST 0.7.2 cannot restore emulator save states made by 0.6.5 (state format v89 vs. v67).
Before upgrading, save from inside the Atari application, close the session, and keep a copy
of the guest disk and the old emulator if you need to return to an old state.

The 68000 CPU core changed between these releases. Start a fresh timing baseline on 0.7.2
rather than comparing absolute benchmark timings with 0.6.5.

## Local Development & Tests

With [mise](https://mise.jdx.dev/) (pins Python, `uv`, and NeoST `0.7.2` with AppImage extraction):

```bash
mise install
mise exec -- uv sync

# Full test suite (unit + real neost-headless protocol & MCP integration tests)
mise run test

# Pure-stdlib unit tests only (no emulator required)
mise run test:unit

# Real-process NeoST server & session integration tests
mise run test:neost-server
```

To run from a local checkout instead of GitHub:

```bash
uv run --directory /path/to/NeoST-MCP neost-mcp
```

## License

MIT — see [LICENSE](LICENSE).
