"""Thin stdio Model Context Protocol (MCP) server for headless NeoST sessions."""

from __future__ import annotations

import base64
from collections.abc import Callable
from contextlib import asynccontextmanager
import functools
import json
from pathlib import Path
import sys
from typing import Any, TypeVar

_MCP_INSTALL_HINT = (
    "neost-mcp server requires the optional 'mcp' extra.\n"
    "Run with:\n"
    "  uvx --from 'git+https://github.com/nizmow/NeoST-MCP@v0.2.0[mcp]' neost-mcp\n"
    "or install:\n"
    "  pip install 'neost-mcp[mcp]'"
)

try:
    import anyio
    from mcp import types
    from mcp.server.mcpserver import MCPServer
    _MCP_IMPORT_ERROR: ModuleNotFoundError | None = None
except ModuleNotFoundError as _error:
    anyio = None  # type: ignore[assignment]
    types = None  # type: ignore[assignment]
    MCPServer = None  # type: ignore[assignment,misc]
    _MCP_IMPORT_ERROR = _error

from . import __version__
from .config import Config, load_config
from .core.host import _bounded_floppy_clone_name
from .core.image import DiskImage
from .core.screen import (
    Box,
    bbox_inside,
    diff_rgb_stats,
    encode_png,
    overlay_coordinate_grid,
    read_ppm,
    validate_grid_step,
)
from .core.server import Observation, normalize_mouse_button
from .sessions import DiskGuardError, SessionManager, SessionRecord

T = TypeVar("T")

_SERVER_INSTRUCTIONS = """\
Headless NeoST Atari ST/STE/MegaSTE emulation server.

Default workflow:
1. session_start (profiles: emutos-st, emutos-ste, emutos-mono, emutos-megaste,
   or explicit machine/mem/mono/rom; call neost_info first if unsure what ROMs
   or profiles exist).
2. Advance/wait with run_until_change, run_until_stable, or run_frames.
3. Inspect visually with screenshot (pass grid=True for a coordinate-grid
   overlay in a separate screenshots-grid/ PNG; raw .ppm/.png stay untouched),
   or pass return_image=True, grid=True directly to run_until_stable /
   run_until_change. Use diff_screenshots(expected_region=...) for full-frame
   containment assertions and region=... for region-filtered pixel counts.
4. Interact with mouse_click (supports "left"/"right"/"both" and clicks=2 for
   double-click), mouse_drag, mouse_move, key_press, and type_text. Absolute
   mouse tools auto-calibrate against the live framebuffer resolution on first
   use and after load_state or mode switches.
5. Always call session_close when finished to verify clean emulator exit and
   release the concurrency slot.

Advanced controls & safety notes:
- Manual calibrate_mouse, mouse_move_rel, raw key_chord, joy_set, and
  play_script are available when fine-grained low-level control is needed.
- Disk handoff: disk_create_ahdi / disk_clone return path (also image_path) to
  stage files via disk_*(image_path=...) and pass to session_start(acsi_source=...).
  session_start clones acsi_source into a fresh per-session copy (cloned_disk),
  which you can inspect with disk_ls / disk_copy_out after session_close.
- save_state / load_state snapshot machine RAM and device state only — they do
  NOT snapshot ACSI or GEMDOS disk media.
"""


def _sanitize_relative_path(base_dir: Path, requested: str, *, label: str) -> Path:
    """Resolve a relative path strictly inside ``base_dir`` (no escape)."""
    if not isinstance(requested, str) or not requested.strip():
        raise ValueError(f"{label} must be a non-empty relative path")
    if any(ch in requested for ch in "\r\n\0"):
        raise ValueError(f"{label} must not contain CR, LF, or NUL")
    candidate = Path(requested)
    if candidate.is_absolute():
        raise ValueError(f"{label} must be a relative path, not absolute: {requested!r}")
    base_resolved = base_dir.resolve()
    target = (base_resolved / candidate).resolve()
    if not target.is_relative_to(base_resolved) or target == base_resolved:
        raise ValueError(f"{label} escapes target directory: {requested!r}")
    return target


def _resolve_state_export_path(
    artifact_root: Path, record: SessionRecord, requested: str
) -> Path:
    """Resolve an export_state destination strictly inside ``artifact_root``."""
    if not isinstance(requested, str) or not requested.strip():
        raise ValueError("path must be a non-empty string")
    if any(ch in requested for ch in "\r\n\0"):
        raise ValueError("path must not contain CR, LF, or NUL")
    raw = Path(requested).expanduser()
    root_resolved = artifact_root.resolve()
    if raw.is_absolute():
        target = raw.resolve()
        if not target.is_relative_to(root_resolved) or target == root_resolved:
            raise DiskGuardError(
                f"export_state path must reside inside artifact_root {root_resolved}: {requested}"
            )
    else:
        states_dir = record.artifact_dir / "states"
        target = _sanitize_relative_path(states_dir, requested, label="state path")
    if target.is_dir():
        raise ValueError(f"export_state path must be a file path, not a directory: {target}")
    target.parent.mkdir(parents=True, exist_ok=True)
    return target


def _resolve_state_import_path(record: SessionRecord, requested: str) -> Path:
    """Resolve an existing state file for import_state."""
    if not isinstance(requested, str) or not requested.strip():
        raise ValueError("path must be a non-empty string")
    if any(ch in requested for ch in "\r\n\0"):
        raise ValueError("path must not contain CR, LF, or NUL")
    raw = Path(requested).expanduser()
    if raw.is_absolute():
        target = raw.resolve()
    else:
        states_dir = record.artifact_dir / "states"
        target = _sanitize_relative_path(states_dir, requested, label="state path")
    if not target.is_file():
        raise FileNotFoundError(f"state file not found: {target}")
    return target


def _ascii_preview(data: bytes) -> str:
    return "".join(chr(b) if 0x20 <= b <= 0x7E else "." for b in data)


def _parse_region(region: list[int] | None, *, label: str = "region") -> Box | None:
    if region is None:
        return None
    if len(region) != 4 or any(isinstance(v, bool) or not isinstance(v, int) for v in region):
        raise ValueError(f"{label} must be a 4-integer list [left, top, right, bottom]")
    left, top, right, bottom = region
    if left < 0 or top < 0 or left >= right or top >= bottom:
        raise ValueError(f"{label} must satisfy 0 <= left < right and 0 <= top < bottom")
    return (left, top, right, bottom)


def _observation_payload(obs: Observation) -> dict[str, Any]:
    """Build a normalized MCP observation dict with explicit ``screen_hash``."""
    data = obs.to_dict()
    data["screen_hash"] = obs.screen
    return data


def _validate_grid_options(grid: bool, grid_step: int) -> None:
    if not isinstance(grid, bool):
        raise ValueError("grid must be a boolean")
    validate_grid_step(grid_step)


def _capture_record_screenshot(
    record: SessionRecord,
    *,
    frame: int,
    name: str | None,
    grid: bool = False,
    grid_step: int = 50,
) -> tuple[dict[str, Any], bytes]:
    """Capture raw PPM + PNG (and optional grid-overlaid PNG) under ``record.artifact_dir/screenshots``."""
    _validate_grid_options(grid, grid_step)
    shots_dir = record.artifact_dir / "screenshots"
    shots_dir.mkdir(parents=True, exist_ok=True)
    if name is None:
        record.screenshot_counter += 1
        ppm_path = shots_dir / f"frame-{frame:06d}-{record.screenshot_counter:04d}.ppm"
    else:
        requested = _sanitize_relative_path(shots_dir, name, label="screenshot name")
        ppm_path = (
            requested if requested.suffix.lower() == ".ppm"
            else requested.with_suffix(".ppm")
        )
        ppm_path.parent.mkdir(parents=True, exist_ok=True)
    png_path = ppm_path.with_suffix(".png")
    record.host.server.screenshot(ppm_path)
    width, height, rgb = read_ppm(ppm_path)
    record.host.note_screen_size(width, height)
    raw_png_bytes = encode_png(width, height, rgb)
    png_path.write_bytes(raw_png_bytes)
    metadata: dict[str, Any] = {
        "width": width,
        "height": height,
        "screen_size": [width, height],
        "ppm_path": str(ppm_path),
        "png_path": str(png_path),
    }
    image_bytes = raw_png_bytes
    if grid:
        grid_dir = record.artifact_dir / "screenshots-grid"
        rel_png = png_path.resolve().relative_to(shots_dir.resolve())
        grid_png_path = grid_dir / rel_png
        grid_png_path.parent.mkdir(parents=True, exist_ok=True)
        grid_rgb = overlay_coordinate_grid(width, height, rgb, step=grid_step)
        grid_png_bytes = encode_png(width, height, grid_rgb)
        grid_png_path.write_bytes(grid_png_bytes)
        metadata["grid"] = True
        metadata["grid_step"] = grid_step
        metadata["grid_png_path"] = str(grid_png_path)
        image_bytes = grid_png_bytes
    return metadata, image_bytes


def _build_image_tool_result(
    metadata: dict[str, Any],
    png_bytes: bytes | None,
    *,
    return_image: bool,
) -> types.CallToolResult:
    content: list[types.TextContent | types.ImageContent] = [
        types.TextContent(type="text", text=json.dumps(metadata, indent=2))
    ]
    if return_image and png_bytes is not None:
        content.append(
            types.ImageContent(
                type="image",
                data=base64.b64encode(png_bytes).decode("ascii"),
                mime_type="image/png",
            )
        )
    return types.CallToolResult(content=content, structured_content=metadata)


async def _run_sync(func: Callable[..., T], /, *args: Any, **kwargs: Any) -> T:
    return await anyio.to_thread.run_sync(functools.partial(func, *args, **kwargs))


def create_server(
    manager: SessionManager | None = None,
    *,
    config: Config | None = None,
    register_signals: bool = False,
) -> MCPServer:
    """Construct the ``neost-mcp`` ``MCPServer`` bound to a ``SessionManager``.

    If ``manager`` is omitted, a dedicated ``SessionManager`` is created and
    automatically shut down when the MCP server lifespan exits.
    """
    if _MCP_IMPORT_ERROR is not None:
        raise ImportError(_MCP_INSTALL_HINT) from _MCP_IMPORT_ERROR
    owns_manager = manager is None
    active_manager: SessionManager | None = manager

    def _get_manager() -> SessionManager:
        if active_manager is None:
            raise RuntimeError("NeoST MCP server is not running")
        return active_manager

    def _check_frame_budget(frames: int, label: str = "frames") -> None:
        limit = _get_manager().config.max_run_frames
        if isinstance(frames, bool) or not isinstance(frames, int) or frames < 0 or frames > limit:
            raise ValueError(f"{label} must be 0..{limit}")

    @asynccontextmanager
    async def _lifespan(_server: MCPServer):
        nonlocal active_manager
        if owns_manager:
            active_manager = SessionManager(
                config=config if config is not None else load_config(),
                start_reaper=True,
                register_atexit=True,
                register_signals=register_signals,
            )
        try:
            yield {"manager": _get_manager()}
        finally:
            if owns_manager and active_manager is not None:
                mgr = active_manager
                active_manager = None
                await _run_sync(mgr.shutdown)

    mcp = MCPServer(
        name="neost-mcp",
        title="NeoST Headless Atari ST Emulator",
        description="Expose headless NeoST Atari ST/STE/MegaSTE sessions over MCP",
        instructions=_SERVER_INSTRUCTIONS,
        version=__version__,
        lifespan=_lifespan,
    )

    _ANNOT_READ_ONLY = types.ToolAnnotations(
        read_only_hint=True,
        destructive_hint=False,
        idempotent_hint=True,
        open_world_hint=False,
    )
    _ANNOT_MUTATE_SAFE = types.ToolAnnotations(
        read_only_hint=False,
        destructive_hint=False,
        idempotent_hint=False,
        open_world_hint=False,
    )
    _ANNOT_MUTATE_IDEMPOTENT = types.ToolAnnotations(
        read_only_hint=False,
        destructive_hint=False,
        idempotent_hint=True,
        open_world_hint=False,
    )
    _ANNOT_DESTRUCTIVE = types.ToolAnnotations(
        read_only_hint=False,
        destructive_hint=True,
        idempotent_hint=False,
        open_world_hint=False,
    )
    _ANNOT_DESTRUCTIVE_IDEMPOTENT = types.ToolAnnotations(
        read_only_hint=False,
        destructive_hint=True,
        idempotent_hint=True,
        open_world_hint=False,
    )

    # ------------------------------------------------------------------
    # 1. Discovery & Session Lifecycle
    # ------------------------------------------------------------------

    @mcp.tool(annotations=_ANNOT_READ_ONLY)
    async def neost_info() -> dict[str, Any]:
        """Report discovered neost-headless binary/AppImage, version, ROMs, profiles, mtools, and limits."""
        return await _run_sync(_get_manager().info)

    @mcp.tool(annotations=_ANNOT_MUTATE_SAFE)
    async def session_start(
        profile: str | None = None,
        machine: str | None = None,
        mem: str | None = None,
        mono: bool | None = None,
        rom: str | None = None,
        no_disk: bool | None = None,
        gemdos_dir: str | None = None,
        enable_gemdos: bool | None = None,
        acsi_source: str | None = None,
        partition_offset: int | None = None,
        require_paths: list[str] | None = None,
        floppy_a: str | None = None,
        floppy_b: str | None = None,
        auto: str | None = None,
        extra_options: list[str] | None = None,
        slots: int | None = None,
        timeout: float | None = None,
        keyboard_layout: str | None = None,
    ) -> dict[str, Any]:
        """Start an isolated headless NeoST session.

        Pass a prepared disk's ``path`` (from ``disk_create_ahdi`` or
        ``disk_clone``) or a master image path as ``acsi_source``; it is
        automatically cloned into the session's fresh artifact directory and
        never mutated in place. The session's disposable copy is returned as
        ``cloned_disk`` (inspect it with ``disk_ls`` / ``disk_copy_out`` using
        ``image_path=cloned_disk`` after ``session_close``).

        Optional ``floppy_a`` and ``floppy_b`` paths are similarly cloned into
        ``<session>/floppies/`` and mounted at boot (``--disk`` / ``--diskb``)
        so TOS/MagiC detect them during boot without modifying the source
        images. Passing ``floppy_a`` automatically disables the default
        ``--no-disk`` flag unless ``no_disk=True`` was explicitly requested
        (which is rejected). Raw disk-mounting flags in ``extra_options``
        (``--acsi``, ``--hd``, ``--sd1``, ``--sd2``, ``--from-cfg``, writable
        ``--usb1``/``--usb2``, or ``--disk`` without ``--disk-ro``) are
        rejected.

        The session's effective ``keyboard_layout`` is resolved in order:
        explicit ``keyboard_layout`` argument > profile ``keyboard_layout`` >
        TOS ROM header ``os_conf`` at offset ``0x1C`` > ``"us"``.
        """
        return await _run_sync(
            _get_manager().start_session,
            profile=profile,
            machine=machine,
            mem=mem,
            mono=mono,
            rom=rom,
            no_disk=no_disk,
            gemdos_dir=gemdos_dir,
            enable_gemdos=enable_gemdos,
            acsi_source=acsi_source,
            partition_offset=partition_offset,
            require_paths=tuple(require_paths) if require_paths else (),
            floppy_a=floppy_a,
            floppy_b=floppy_b,
            auto=auto,
            extra_options=tuple(extra_options) if extra_options else (),
            slots=slots,
            timeout=timeout,
            keyboard_layout=keyboard_layout,
        )

    @mcp.tool(annotations=_ANNOT_READ_ONLY)
    async def session_list() -> dict[str, Any]:
        """List active headless NeoST sessions with frame count, machine/ROM, uptime, and artifact dir."""
        sessions = await _run_sync(_get_manager().list_sessions)
        return {"sessions": sessions, "count": len(sessions)}

    @mcp.tool(annotations=_ANNOT_DESTRUCTIVE)
    async def session_close(
        session_id: str,
        delete_artifacts: bool = False,
    ) -> dict[str, Any]:
        """Cleanly send quit to a session, verify zero exit status, and release resources.

        Artifacts (screenshots, logs, cloned disks) are kept on disk unless
        ``delete_artifacts=True`` (and are always preserved if shutdown fails).
        """
        return await _run_sync(
            _get_manager().close_session,
            session_id,
            delete_artifacts=delete_artifacts,
        )

    # ------------------------------------------------------------------
    # 2. Execution & State Slots
    # ------------------------------------------------------------------

    @mcp.tool(annotations=_ANNOT_MUTATE_SAFE)
    async def run_frames(
        session_id: str,
        count: int,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        """Advance the emulated Atari by ``count`` frames and return the resulting Observation."""
        obs = await _run_sync(
            _get_manager().run_frames, session_id, count, timeout=timeout
        )
        return _observation_payload(obs)

    @mcp.tool(annotations=_ANNOT_MUTATE_SAFE)
    async def run_until_stable(
        session_id: str,
        step: int = 15,
        stable_steps: int = 2,
        max_frames: int = 2_000,
        timeout: float | None = None,
        return_image: bool = False,
        screenshot_name: str | None = None,
        grid: bool = False,
        grid_step: int = 50,
    ) -> types.CallToolResult:
        """Advance in ``step``-frame chunks until the screen hash stays identical for ``stable_steps`` consecutive steps.

        Returns ``stable`` (bool), ``frames_advanced``, and normalized
        Observation fields (``frame``, ``screen_hash``, legacy ``screen`` hash,
        optional ``ram``/``probes``). If ``max_frames`` is reached without
        stabilizing (e.g., an animation or blinking cursor), returns
        ``stable: false`` without closing the session.

        Set ``return_image=True`` (and optionally ``screenshot_name`` and
        ``grid=True`` / ``grid_step``) to capture and return a PNG
        ``ImageContent`` atomically from the final frame. When ``grid=True``,
        the coordinate grid is written under a separate ``screenshots-grid/``
        directory while keeping the raw ``.ppm`` and ``.png`` untouched.
        """
        _validate_grid_options(grid, grid_step)
        mgr = _get_manager()
        mgr._validate_step_bounds(
            step=step, stable_steps=stable_steps, max_frames=max_frames, timeout=timeout
        )

        def _step_and_capture(record: SessionRecord) -> tuple[dict[str, Any], bytes | None]:
            if screenshot_name is not None:
                _sanitize_relative_path(
                    record.artifact_dir / "screenshots",
                    screenshot_name,
                    label="screenshot name",
                )
            result = mgr._run_until_stable_locked(
                record,
                step=step,
                stable_steps=stable_steps,
                max_frames=max_frames,
                timeout=timeout,
            )
            result["screen_hash"] = result["screen"]
            png_bytes: bytes | None = None
            if return_image or screenshot_name is not None or grid:
                shot_meta, png_bytes = _capture_record_screenshot(
                    record,
                    frame=int(result["frame"]),
                    name=screenshot_name,
                    grid=grid,
                    grid_step=grid_step,
                )
                result.update(shot_meta)
            return result, png_bytes

        metadata, png_bytes = await _run_sync(
            mgr.execute, session_id, _step_and_capture
        )
        return _build_image_tool_result(metadata, png_bytes, return_image=return_image)

    @mcp.tool(annotations=_ANNOT_MUTATE_SAFE)
    async def run_until_change(
        session_id: str,
        step: int = 15,
        max_frames: int = 2_000,
        timeout: float | None = None,
        return_image: bool = False,
        screenshot_name: str | None = None,
        grid: bool = False,
        grid_step: int = 50,
    ) -> types.CallToolResult:
        """Advance in ``step``-frame chunks until the screen hash differs from the starting frame.

        Returns ``changed`` (bool), ``initial_screen_hash`` (legacy
        ``initial_screen``), ``frames_advanced``, and normalized Observation
        fields (``frame``, ``screen_hash``, legacy ``screen`` hash, optional
        ``ram``/``probes``). If ``max_frames`` is reached without a screen
        change, returns ``changed: false`` without closing the session.

        Set ``return_image=True`` (and optionally ``screenshot_name`` and
        ``grid=True`` / ``grid_step``) to capture and return a PNG
        ``ImageContent`` atomically from the final frame. When ``grid=True``,
        the coordinate grid is written under a separate ``screenshots-grid/``
        directory while keeping the raw ``.ppm`` and ``.png`` untouched.
        """
        _validate_grid_options(grid, grid_step)
        mgr = _get_manager()
        mgr._validate_step_bounds(step=step, max_frames=max_frames, timeout=timeout)

        def _step_and_capture(record: SessionRecord) -> tuple[dict[str, Any], bytes | None]:
            if screenshot_name is not None:
                _sanitize_relative_path(
                    record.artifact_dir / "screenshots",
                    screenshot_name,
                    label="screenshot name",
                )
            result = mgr._run_until_change_locked(
                record,
                step=step,
                max_frames=max_frames,
                timeout=timeout,
            )
            result["screen_hash"] = result["screen"]
            result["initial_screen_hash"] = result["initial_screen"]
            png_bytes: bytes | None = None
            if return_image or screenshot_name is not None or grid:
                shot_meta, png_bytes = _capture_record_screenshot(
                    record,
                    frame=int(result["frame"]),
                    name=screenshot_name,
                    grid=grid,
                    grid_step=grid_step,
                )
                result.update(shot_meta)
            return result, png_bytes

        metadata, png_bytes = await _run_sync(
            mgr.execute, session_id, _step_and_capture
        )
        return _build_image_tool_result(metadata, png_bytes, return_image=return_image)

    @mcp.tool(annotations=_ANNOT_READ_ONLY)
    async def observe(session_id: str) -> dict[str, Any]:
        """Query the current Observation (``frame``, ``screen_hash``, legacy ``screen``, optional ``ram`` and ``probes``) without advancing frames."""
        obs = await _run_sync(_get_manager().observe, session_id)
        return _observation_payload(obs)

    @mcp.tool(annotations=_ANNOT_MUTATE_IDEMPOTENT)
    async def save_state(session_id: str, slot: int = 0) -> dict[str, Any]:
        """Save machine RAM and device state into an in-memory slot.

        Note: Save states do NOT snapshot ACSI or GEMDOS disk media.
        """
        def _save(record: SessionRecord) -> dict[str, Any]:
            record.host.save_state(slot)
            return {"session_id": session_id, "slot": slot, "saved": True}

        return await _run_sync(_get_manager().execute, session_id, _save)

    @mcp.tool(annotations=_ANNOT_DESTRUCTIVE_IDEMPOTENT)
    async def load_state(session_id: str, slot: int = 0) -> dict[str, Any]:
        """Restore machine RAM and device state from an in-memory slot and return the Observation.

        Note: Discards unsaved guest RAM/device state and does NOT revert
        changes written to ACSI or GEMDOS disk media.
        """
        obs = await _run_sync(
            _get_manager().execute,
            session_id,
            lambda record: record.host.load_state(slot),
        )
        return _observation_payload(obs)

    @mcp.tool(annotations=_ANNOT_DESTRUCTIVE_IDEMPOTENT)
    async def export_state(session_id: str, slot: int, path: str) -> dict[str, Any]:
        """Export an in-memory state slot to a file inside ``artifact_root`` (relative paths go under ``<session>/states/``; overwrites existing target file)."""
        mgr = _get_manager()

        def _export(record: SessionRecord) -> dict[str, Any]:
            dest = _resolve_state_export_path(
                mgr.config.artifact_root, record, path
            )
            record.host.server.export_state(slot, dest)
            return {
                "session_id": session_id,
                "slot": slot,
                "path": str(dest),
                "size_bytes": dest.stat().st_size if dest.is_file() else 0,
            }

        return await _run_sync(mgr.execute, session_id, _export)

    @mcp.tool(annotations=_ANNOT_MUTATE_IDEMPOTENT)
    async def import_state(session_id: str, slot: int, path: str) -> dict[str, Any]:
        """Import a previously exported state file into an in-memory slot (call ``load_state`` to activate it)."""
        def _import(record: SessionRecord) -> dict[str, Any]:
            src = _resolve_state_import_path(record, path)
            record.host.server.import_state(slot, src)
            return {
                "session_id": session_id,
                "slot": slot,
                "path": str(src),
                "imported": True,
            }

        return await _run_sync(_get_manager().execute, session_id, _import)

    # ------------------------------------------------------------------
    # 3. Input
    # ------------------------------------------------------------------

    @mcp.tool(annotations=_ANNOT_MUTATE_SAFE)
    async def calibrate_mouse(
        session_id: str,
        width: int | None = None,
        height: int | None = None,
    ) -> dict[str, Any]:
        """Advanced: manually sweep the IKBD mouse to the bottom-left screen origin to sync tracked absolute coordinates.

        Normally unnecessary because ``mouse_move``, ``mouse_click(x, y)``, and
        ``mouse_drag`` auto-calibrate on first use and after resolution changes.
        When both ``width`` and ``height`` are omitted, probes the live
        framebuffer dimensions automatically. When only one is supplied, the
        omitted dimension defaults to ``640`` (width) or ``400`` (height).

        Returns explicit ``width``, ``height``, ``screen_size`` (``[w, h]``),
        ``origin``, ``frame``, ``screen_hash``, and optional ``ram``/``probes``.
        Legacy ``screen`` (``[w, h]``) is preserved for backward compatibility;
        prefer ``width``/``height``/``screen_size`` for dimensions and
        ``screen_hash`` for the framebuffer hash.
        """
        mgr = _get_manager()
        screen_arg: tuple[int, int] | None = None
        if width is not None or height is not None:
            resolved_width = 640 if width is None else width
            resolved_height = 400 if height is None else height
            if (isinstance(resolved_width, bool) or isinstance(resolved_height, bool) or
                    not isinstance(resolved_width, int) or not isinstance(resolved_height, int) or
                    resolved_width <= 0 or resolved_height <= 0):
                raise ValueError("screen dimensions must be positive integers")
            sweep_frames = (max(resolved_width, resolved_height) + 7) // 8
            _check_frame_budget(sweep_frames, "calibration sweep frames")
            screen_arg = (resolved_width, resolved_height)

        def _calibrate(record: SessionRecord) -> dict[str, Any]:
            origin = record.host.calibrate_mouse(
                screen_arg, max_frames=mgr.config.max_run_frames
            )
            screen = record.host.screen_size
            assert screen is not None
            obs = record.host.server.observe()
            record.last_observation = obs
            result = _observation_payload(obs)
            result["origin"] = [origin[0], origin[1]]
            result["width"] = screen[0]
            result["height"] = screen[1]
            result["screen_size"] = [screen[0], screen[1]]
            # Legacy alias preserved for existing clients expecting [width, height].
            result["screen"] = [screen[0], screen[1]]
            return result

        return await _run_sync(mgr.execute, session_id, _calibrate)

    @mcp.tool(annotations=_ANNOT_MUTATE_SAFE)
    async def mouse_move(
        session_id: str,
        x: int,
        y: int,
        auto_calibrate: bool = True,
    ) -> dict[str, Any]:
        """Move the mouse to absolute guest screen coordinates ``(x, y)`` and return the resulting Observation.

        Auto-calibrates against the live framebuffer size on first use (and
        after resolution changes) when ``auto_calibrate=True`` (the default).
        """
        mgr = _get_manager()

        def _move(record: SessionRecord) -> dict[str, Any]:
            cal_before = record.host.calibration_count
            pos = record.host.move_to(
                x, y, auto_calibrate=auto_calibrate, max_frames=mgr.config.max_run_frames
            )
            obs = record.host.server.observe()
            record.last_observation = obs
            result = _observation_payload(obs)
            result["position"] = [pos[0], pos[1]]
            result["auto_calibrated"] = record.host.calibration_count > cal_before
            return result

        return await _run_sync(mgr.execute, session_id, _move)

    @mcp.tool(annotations=_ANNOT_MUTATE_SAFE)
    async def mouse_move_rel(
        session_id: str,
        dx: int,
        dy: int,
        step: int = 8,
        frames: int = 1,
    ) -> dict[str, Any]:
        """Advanced: move the IKBD mouse relatively by ``(dx, dy)`` in small safe steps and return the Observation."""
        _check_frame_budget(frames, "frames")
        if (not isinstance(step, bool) and isinstance(step, int) and step >= 1 and
                not isinstance(dx, bool) and isinstance(dx, int) and
                not isinstance(dy, bool) and isinstance(dy, int)):
            steps = (max(abs(dx), abs(dy)) + step - 1) // step
            _check_frame_budget(steps * frames, "total mouse move frames")

        def _move_rel(record: SessionRecord) -> dict[str, Any]:
            record.host.move_rel(dx, dy, step=step, frames=frames)
            obs = record.host.server.observe()
            record.last_observation = obs
            pos = record.host.mouse_position
            result = _observation_payload(obs)
            result["dx"] = dx
            result["dy"] = dy
            result["position"] = [pos[0], pos[1]] if pos is not None else None
            return result

        return await _run_sync(_get_manager().execute, session_id, _move_rel)

    @mcp.tool(annotations=_ANNOT_MUTATE_SAFE)
    async def mouse_click(
        session_id: str,
        x: int | None = None,
        y: int | None = None,
        button: int | str = 1,
        frames: int = 1,
        clicks: int = 1,
        gap_frames: int = 3,
        auto_calibrate: bool = True,
    ) -> dict[str, Any]:
        """Click mouse button (``1``/``"left"``, ``2``/``"right"``, ``3``/``"both"``), optionally moving to ``(x, y)`` first.

        Set ``clicks=2`` for a GEM double-click (with ``gap_frames`` between
        consecutive clicks). When ``(x, y)`` is given and the mouse is not yet
        calibrated (or resolution changed), auto-calibrates if ``auto_calibrate=True``.
        """
        mgr = _get_manager()
        btn = normalize_mouse_button(button)
        if (any(not isinstance(v, int) or isinstance(v, bool) for v in (frames, clicks, gap_frames)) or
                frames < 1 or clicks < 1 or gap_frames < 0):
            raise ValueError("invalid click arguments")
        total_click_frames = clicks * 2 * frames + (clicks - 1) * gap_frames
        _check_frame_budget(total_click_frames, "click frames")
        if (x is None) != (y is None):
            raise ValueError("pass both x and y, or neither")

        def _click(record: SessionRecord) -> dict[str, Any]:
            cal_before = record.host.calibration_count
            obs = record.host.click(
                x=x,
                y=y,
                button=btn,
                frames=frames,
                clicks=clicks,
                gap_frames=gap_frames,
                auto_calibrate=auto_calibrate,
                max_frames=mgr.config.max_run_frames,
            )
            record.last_observation = obs
            pos = record.host.mouse_position
            result = _observation_payload(obs)
            result["position"] = [pos[0], pos[1]] if pos is not None else None
            result["button"] = btn
            result["clicks"] = clicks
            result["auto_calibrated"] = record.host.calibration_count > cal_before
            return result

        return await _run_sync(mgr.execute, session_id, _click)

    @mcp.tool(annotations=_ANNOT_MUTATE_SAFE)
    async def mouse_drag(
        session_id: str,
        x1: int,
        y1: int,
        x2: int,
        y2: int,
        button: int | str = 1,
        step: int = 8,
        frames: int = 1,
        hold_frames: int = 1,
        auto_calibrate: bool = True,
    ) -> dict[str, Any]:
        """Move to ``(x1, y1)``, hold ``button`` (``1``/``"left"``, ``2``/``"right"``, ``3``/``"both"``), drag smoothly to ``(x2, y2)``, and release.

        Auto-calibrates against the live framebuffer size on first use (and
        after resolution changes) when ``auto_calibrate=True`` (the default).
        """
        mgr = _get_manager()
        btn = normalize_mouse_button(button)
        if (any(not isinstance(v, int) or isinstance(v, bool)
                for v in (x1, y1, x2, y2, step, frames, hold_frames)) or
                not 1 <= step <= 127 or frames < 0 or hold_frames < 1):
            raise ValueError("invalid drag arguments")
        drag_steps = (max(abs(x2 - x1), abs(y2 - y1)) + step - 1) // step
        _check_frame_budget(2 * hold_frames + drag_steps * frames, "drag frames")

        def _drag(record: SessionRecord) -> dict[str, Any]:
            cal_before = record.host.calibration_count
            obs = record.host.drag(
                x1,
                y1,
                x2,
                y2,
                button=btn,
                step=step,
                frames=frames,
                hold_frames=hold_frames,
                auto_calibrate=auto_calibrate,
                max_frames=mgr.config.max_run_frames,
            )
            record.last_observation = obs
            pos = record.host.mouse_position
            result = _observation_payload(obs)
            result["from"] = [x1, y1]
            result["to"] = [x2, y2]
            result["position"] = [pos[0], pos[1]] if pos is not None else None
            result["button"] = btn
            result["auto_calibrated"] = record.host.calibration_count > cal_before
            return result

        return await _run_sync(mgr.execute, session_id, _drag)

    @mcp.tool(annotations=_ANNOT_MUTATE_SAFE)
    async def key_press(
        session_id: str,
        scancode: int | None = None,
        key: str | None = None,
        layout: str | None = None,
        frames: int = 1,
    ) -> dict[str, Any]:
        """Press and release either a named ``key`` (e.g. ``Return``, ``Escape``, ``F1``, ``Up``, ``Ctrl+C``) or a raw Atari ST ``scancode`` (1..127).

        When ``layout`` is omitted, uses the session's effective
        ``keyboard_layout`` (explicit ``session_start`` > profile > TOS ROM
        ``os_conf`` > ``"us"``).
        """
        if (scancode is None) == (key is None):
            raise ValueError("provide exactly one of 'scancode' or 'key'")
        _check_frame_budget(frames, "frames")
        if key is not None:
            obs = await _run_sync(
                _get_manager().press_named_key,
                session_id,
                key,
                layout=layout,
                frames=frames,
            )
            return _observation_payload(obs)
        assert scancode is not None
        obs = await _run_sync(
            _get_manager().execute,
            session_id,
            lambda record: record.host.press_key(scancode, frames=frames),
        )
        return _observation_payload(obs)

    @mcp.tool(annotations=_ANNOT_MUTATE_SAFE)
    async def key_chord(
        session_id: str,
        scancodes: list[int],
        frames: int = 1,
    ) -> dict[str, Any]:
        """Advanced: press and hold a sequence of raw Atari ST scancodes (1..127) together for ``frames`` frames, then release in reverse."""
        _check_frame_budget(frames, "frames")
        obs = await _run_sync(
            _get_manager().execute,
            session_id,
            lambda record: record.host.chord(scancodes, frames=frames),
        )
        return _observation_payload(obs)

    @mcp.tool(annotations=_ANNOT_MUTATE_SAFE)
    async def type_text(
        session_id: str,
        text: str,
        layout: str | None = None,
        key_frames: int = 1,
        gap_frames: int = 1,
    ) -> dict[str, Any]:
        """Type literal text mapped to Atari ST scancodes (``\\n``/``\\t``/``\\b``/``\\x1b`` map to Return/Tab/Backspace/Escape).

        When ``layout`` is omitted, uses the session's effective
        ``keyboard_layout`` (explicit ``session_start`` > profile > TOS ROM
        ``os_conf`` > ``"us"``; override with ``us``, ``uk``, or ``de``).
        """
        if (not isinstance(key_frames, bool) and isinstance(key_frames, int) and
                not isinstance(gap_frames, bool) and isinstance(gap_frames, int) and
                key_frames >= 1 and gap_frames >= 0 and text):
            total_frames = len(text) * key_frames + max(0, len(text) - 1) * gap_frames
            _check_frame_budget(total_frames, "total typing frames")
        obs = await _run_sync(
            _get_manager().type_text,
            session_id,
            text,
            layout=layout,
            key_frames=key_frames,
            gap_frames=gap_frames,
        )
        return _observation_payload(obs)

    @mcp.tool(annotations=_ANNOT_MUTATE_IDEMPOTENT)
    async def joy_set(
        session_id: str,
        port1: int,
        port0: int | None = None,
    ) -> dict[str, Any]:
        """Advanced: set Atari joystick bitmask(s) (0..255; bits: 0x01=up, 0x02=down, 0x04=left, 0x08=right, 0x80=fire)."""
        def _joy(record: SessionRecord) -> dict[str, Any]:
            record.host.server.joy(port1, port0)
            return {"session_id": session_id, "port1": port1, "port0": port0}

        return await _run_sync(_get_manager().execute, session_id, _joy)

    @mcp.tool(annotations=_ANNOT_MUTATE_SAFE)
    async def play_script(
        session_id: str,
        script: str,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        """Advanced: execute a raw NeoST ``play`` input script and return the resulting Observation."""
        obs = await _run_sync(
            _get_manager().execute,
            session_id,
            lambda record: record.host.server.play(script, timeout=timeout),
        )
        return _observation_payload(obs)

    # ------------------------------------------------------------------
    # 4. Inspection & Vision
    # ------------------------------------------------------------------

    @mcp.tool(annotations=_ANNOT_MUTATE_SAFE)
    async def screenshot(
        session_id: str,
        name: str | None = None,
        return_image: bool = True,
        grid: bool = False,
        grid_step: int = 50,
    ) -> types.CallToolResult:
        """Capture the current framebuffer as PPM + PNG artifacts and optionally return an MCP PNG ``ImageContent``.

        Always writes ``.ppm`` and ``.png`` files inside the session's
        ``screenshots/`` directory (even when ``return_image=False``). When
        ``grid=True``, also draws subtle coordinate grid lines and axis tick
        labels (every ``grid_step`` pixels, default 50) onto a separate PNG
        under ``screenshots-grid/`` returned in ``ImageContent``, leaving the
        raw ``.ppm``, raw ``.png``, and ``screen_hash`` completely untouched.
        """
        _validate_grid_options(grid, grid_step)

        def _capture(record: SessionRecord) -> tuple[dict[str, Any], bytes]:
            if name is not None:
                _sanitize_relative_path(
                    record.artifact_dir / "screenshots",
                    name,
                    label="screenshot name",
                )
            obs = record.host.server.observe()
            record.last_observation = obs
            shot_meta, png_bytes = _capture_record_screenshot(
                record,
                frame=obs.frame,
                name=name,
                grid=grid,
                grid_step=grid_step,
            )
            metadata: dict[str, Any] = {
                "session_id": session_id,
                **_observation_payload(obs),
                **shot_meta,
            }
            return metadata, png_bytes

        metadata, png_bytes = await _run_sync(
            _get_manager().execute, session_id, _capture
        )
        return _build_image_tool_result(metadata, png_bytes, return_image=return_image)

    @mcp.tool(annotations=_ANNOT_READ_ONLY)
    async def diff_screenshots(
        first_path: str,
        second_path: str,
        region: list[int] | None = None,
        expected_region: list[int] | None = None,
    ) -> dict[str, Any]:
        """Compare two P6 PPM screenshots with optional region filtering and full-frame containment checking.

        Coordinate conventions:
        - Input boxes (``region`` and ``expected_region``) are half-open
          ``[left, top, right, bottom]`` with ``0 <= left < right`` and
          ``0 <= top < bottom`` (covering ``left <= x < right``,
          ``top <= y < bottom``).
        - Returned ``bbox`` (and ``full_bbox``) are inclusive
          ``[min_x, min_y, max_x, max_y]``, or ``None`` when identical.

        Modes:
        - ``region`` filters the diff to pixels inside that box only
          (``diff_pixels`` and ``bbox`` reflect only pixels inside ``region``).
        - ``expected_region`` performs a full-frame diff and sets
          ``inside_expected_region`` to ``True`` iff no pixels changed outside
          ``expected_region`` (including when the images are identical).
        """
        parsed_region = _parse_region(region, label="region")
        parsed_expected = _parse_region(expected_region, label="expected_region")

        def _diff() -> dict[str, Any]:
            first_width, first_height, first_pixels = read_ppm(first_path)
            second_width, second_height, second_pixels = read_ppm(second_path)
            if (first_width, first_height) != (second_width, second_height):
                raise RuntimeError(
                    f"screenshot sizes differ: {first_path} and {second_path}"
                )

            if parsed_region is not None:
                count, bbox = diff_rgb_stats(
                    first_width,
                    first_height,
                    first_pixels,
                    second_pixels,
                    region=parsed_region,
                )
            else:
                count, bbox = diff_rgb_stats(
                    first_width,
                    first_height,
                    first_pixels,
                    second_pixels,
                    region=None,
                )

            result: dict[str, Any] = {
                "diff_pixels": count,
                "identical": count == 0,
                "bbox": list(bbox) if bbox is not None else None,
            }
            if parsed_region is not None:
                result["region"] = list(parsed_region)
            if parsed_expected is not None:
                if parsed_region is not None:
                    full_count, full_bbox = diff_rgb_stats(
                        first_width,
                        first_height,
                        first_pixels,
                        second_pixels,
                        region=None,
                    )
                    result["full_diff_pixels"] = full_count
                    result["full_bbox"] = (
                        list(full_bbox) if full_bbox is not None else None
                    )
                else:
                    full_bbox = bbox
                result["expected_region"] = list(parsed_expected)
                result["inside_expected_region"] = (
                    bbox_inside(full_bbox, parsed_expected)
                    if full_bbox is not None
                    else True
                )
            return result

        return await _run_sync(_diff)

    @mcp.tool(annotations=_ANNOT_READ_ONLY)
    async def peek(session_id: str, address: int, length: int) -> dict[str, Any]:
        """Read 1..4096 bytes of guest RAM at ``address`` (0..0xFFFFFF), returning hex and printable ASCII preview."""
        def _peek(record: SessionRecord) -> dict[str, Any]:
            raw = record.host.server.peek(address, length)
            return {
                "session_id": session_id,
                "address": f"0x{address:06x}",
                "length": len(raw),
                "hex": raw.hex(),
                "ascii": _ascii_preview(raw),
            }

        return await _run_sync(_get_manager().execute, session_id, _peek)

    @mcp.tool(annotations=_ANNOT_MUTATE_IDEMPOTENT)
    async def probe_add(
        session_id: str,
        name: str,
        address: int,
        length: int,
    ) -> dict[str, Any]:
        """Register a 1-, 2-, or 4-byte memory probe sampled in every subsequent Observation."""
        def _probe(record: SessionRecord) -> dict[str, Any]:
            record.host.server.probe(name, address, length)
            return {
                "session_id": session_id,
                "name": name,
                "address": f"0x{address:06x}",
                "length": length,
            }

        return await _run_sync(_get_manager().execute, session_id, _probe)

    @mcp.tool(annotations=_ANNOT_READ_ONLY)
    async def read_logs(
        session_id: str,
        stream: str = "diagnostics",
        tail_lines: int = 100,
    ) -> dict[str, Any]:
        """Read the tail of ``diagnostics`` or ``protocol`` log for an active or recently closed/dead session."""
        content = await _run_sync(
            _get_manager().read_logs,
            session_id,
            stream=stream,
            tail_lines=tail_lines,
        )
        return {
            "session_id": session_id,
            "stream": stream,
            "tail_lines": tail_lines,
            "content": content,
        }

    # ------------------------------------------------------------------
    # 5. Media & Disk Preparation
    # ------------------------------------------------------------------

    @mcp.tool(annotations=_ANNOT_MUTATE_SAFE)
    async def disk_create_ahdi(
        destination: str | None = None,
        size_mb: int = 8,
        label: str = "NEOSTHD",
        copy_files: list[str] | None = None,
    ) -> dict[str, Any]:
        """Create a disposable Atari AHDI + FAT16 ACSI hard disk image inside ``artifact_root``.

        Creates a non-bootable Atari AHDI root sector (partition 0 at sector 1 /
        offset 512) with a FAT16 filesystem ready for EmuTOS/TOS ``Rwabs`` and
        GEMDOS testing. Pass the returned ``path`` (also ``image_path``) to
        ``disk_*(image_path=...)`` for staging and to
        ``session_start(acsi_source=...)`` to boot with it. Optional
        ``copy_files`` host paths are copied into the root directory using
        their 8.3 basenames.
        """
        img = await _run_sync(
            _get_manager().create_ahdi_disk,
            destination,
            size_mb=size_mb,
            label=label,
            copy_files=tuple(copy_files) if copy_files else None,
        )
        return {
            "path": str(img.path),
            "image_path": str(img.path),
            "size_mb": size_mb,
            "label": label,
            "partition_offset": img.partition_offset,
        }

    @mcp.tool(annotations=_ANNOT_MUTATE_SAFE)
    async def disk_clone(
        source: str,
        destination: str | None = None,
        partition_offset: int | None = None,
        require_paths: list[str] | None = None,
    ) -> dict[str, Any]:
        """Clone a disk image into ``artifact_root`` so it can be safely modified and passed to ``session_start``.

        Pass the returned ``path`` (also ``image_path``) as ``image_path`` to
        ``disk_ls`` / ``disk_copy_in`` / ``disk_mkdir`` / ``disk_remove`` and
        as ``acsi_source`` to ``session_start``.
        """
        img = await _run_sync(
            _get_manager().clone_disk,
            source,
            destination,
            partition_offset=partition_offset,
            require_paths=tuple(require_paths) if require_paths else (),
        )
        return {
            "path": str(img.path),
            "image_path": str(img.path),
            "cloned_from": str(img.cloned_from) if img.cloned_from else None,
            "partition_offset": img.partition_offset,
        }

    @mcp.tool(annotations=_ANNOT_READ_ONLY)
    async def disk_ls(
        image_path: str,
        guest_path: str = "::/",
        partition_offset: int | None = None,
    ) -> dict[str, Any]:
        """List files inside a FAT disk image via ``mtools`` (read-only; ``guest_path`` must start with ``::``).

        Pass ``path`` from ``disk_create_ahdi``/``disk_clone`` or
        ``cloned_disk`` from ``session_start`` (after ``session_close``) as
        ``image_path``. Returns the effective ``partition_offset`` (including
        when auto-detected).
        """
        resolved_path, effective_offset, listing = await _run_sync(
            _get_manager().disk_ls_info,
            image_path,
            guest_path,
            partition_offset=partition_offset,
        )
        return {
            "image_path": str(resolved_path),
            "guest_path": guest_path,
            "partition_offset": effective_offset,
            "listing": listing,
        }

    @mcp.tool(annotations=_ANNOT_DESTRUCTIVE_IDEMPOTENT)
    async def disk_copy_in(
        image_path: str,
        local_path: str,
        guest_path: str,
        partition_offset: int | None = None,
    ) -> dict[str, Any]:
        """Copy a host file into a tracked cloned disk image (pass ``path`` from ``disk_clone``/``disk_create_ahdi``; refuses external or currently mounted images)."""
        await _run_sync(
            _get_manager().disk_copy_in,
            image_path,
            local_path,
            guest_path,
            partition_offset=partition_offset,
        )
        return {
            "image_path": str(Path(image_path).expanduser().resolve()),
            "local_path": str(Path(local_path).expanduser().resolve()),
            "guest_path": guest_path,
            "copied": True,
        }

    @mcp.tool(annotations=_ANNOT_DESTRUCTIVE_IDEMPOTENT)
    async def disk_copy_out(
        image_path: str,
        guest_path: str,
        local_path: str,
        partition_offset: int | None = None,
    ) -> dict[str, Any]:
        """Extract a guest file from a disk image to ``local_path`` (read-only on the disk image; can overwrite an existing host file at ``local_path``)."""
        dest = await _run_sync(
            _get_manager().disk_copy_out,
            image_path,
            guest_path,
            local_path,
            partition_offset=partition_offset,
        )
        return {
            "image_path": str(Path(image_path).expanduser().resolve()),
            "guest_path": guest_path,
            "local_path": str(dest),
            "extracted": True,
        }

    @mcp.tool(annotations=_ANNOT_MUTATE_IDEMPOTENT)
    async def disk_mkdir(
        image_path: str,
        guest_path: str,
        partition_offset: int | None = None,
    ) -> dict[str, Any]:
        """Create a directory inside a tracked cloned disk image (pass ``path`` from ``disk_clone``/``disk_create_ahdi``)."""
        await _run_sync(
            _get_manager().disk_mkdir,
            image_path,
            guest_path,
            partition_offset=partition_offset,
        )
        return {
            "image_path": str(Path(image_path).expanduser().resolve()),
            "guest_path": guest_path,
            "created": True,
        }

    @mcp.tool(annotations=_ANNOT_DESTRUCTIVE)
    async def disk_remove(
        image_path: str,
        guest_path: str,
        tree: bool = False,
        partition_offset: int | None = None,
    ) -> dict[str, Any]:
        """Remove a file or directory tree from a tracked cloned disk image (pass ``path`` from ``disk_clone``/``disk_create_ahdi``)."""
        await _run_sync(
            _get_manager().disk_remove,
            image_path,
            guest_path,
            tree=tree,
            partition_offset=partition_offset,
        )
        return {
            "image_path": str(Path(image_path).expanduser().resolve()),
            "guest_path": guest_path,
            "tree": tree,
            "removed": True,
        }

    @mcp.tool(annotations=_ANNOT_MUTATE_SAFE)
    async def floppy_insert(
        session_id: str,
        drive: str,
        path: str,
    ) -> dict[str, Any]:
        """Clone a floppy image into the session artifact directory and insert it into drive A or B.

        Cloning protects the caller's source floppy image from in-place writes
        while still allowing the guest to write to the session's disposable copy.
        """
        def _insert(record: SessionRecord) -> dict[str, Any]:
            normalized_drive = drive.strip().upper()
            if normalized_drive not in ("A", "B"):
                raise ValueError("drive must be 'A' or 'B'")
            source = Path(path).expanduser().resolve()
            if not source.is_file():
                raise FileNotFoundError(f"floppy image not found: {source}")
            floppies_dir = record.artifact_dir / "floppies"
            floppies_dir.mkdir(parents=True, exist_ok=True)
            record.floppy_counter += 1
            clone_name = _bounded_floppy_clone_name(
                normalized_drive, record.floppy_counter, source.name
            )
            dest = floppies_dir / clone_name
            cloned = DiskImage.clone(source, dest, partition_offset=0, overwrite=False)
            try:
                record.host.server.insert(normalized_drive, cloned.path)
            except BaseException:
                cloned.path.unlink(missing_ok=True)
                raise
            if normalized_drive == "A":
                record.floppy_a = cloned.path
            else:
                record.floppy_b = cloned.path
            return {
                "session_id": session_id,
                "drive": normalized_drive,
                "source_path": str(source),
                "mounted_path": str(cloned.path),
            }

        return await _run_sync(_get_manager().execute, session_id, _insert)

    @mcp.tool(annotations=_ANNOT_MUTATE_IDEMPOTENT)
    async def floppy_eject(session_id: str, drive: str) -> dict[str, Any]:
        """Eject the floppy image from drive A or B."""
        def _eject(record: SessionRecord) -> dict[str, Any]:
            normalized_drive = drive.strip().upper()
            if normalized_drive not in ("A", "B"):
                raise ValueError("drive must be 'A' or 'B'")
            record.host.server.eject(normalized_drive)
            if normalized_drive == "A":
                record.floppy_a = None
            else:
                record.floppy_b = None
            return {"session_id": session_id, "drive": normalized_drive, "ejected": True}

        return await _run_sync(_get_manager().execute, session_id, _eject)

    return mcp


def main() -> None:
    """Console entry point for the ``neost-mcp`` stdio MCP server."""
    if _MCP_IMPORT_ERROR is not None:
        print(_MCP_INSTALL_HINT, file=sys.stderr)
        raise SystemExit(2)
    server = create_server(register_signals=True)
    server.run(transport="stdio")


if __name__ == "__main__":
    main()
