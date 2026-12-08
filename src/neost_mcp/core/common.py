"""Host-side helpers for headless NeoST discovery, artifacts, and subprocesses.

This module uses only the Python standard library so it can be imported by
standalone scripts and CI runners without installing MCP dependencies.
"""

from __future__ import annotations

import datetime
import hashlib
import os
from pathlib import Path
import shutil
import struct
import subprocess
import tempfile

MTOOLS_COMMANDS = ("mdir", "mmd", "mcopy", "mdel", "mdeltree")
DEFAULT_BUNDLED_ROM = "etos192us.img"


def run(command: list[str], *, cwd: Path | None = None,
        timeout: int = 240) -> subprocess.CompletedProcess[str]:
    return subprocess.run(command, cwd=cwd, text=True, encoding="utf-8",
                          errors="backslashreplace", stdout=subprocess.PIPE,
                          stderr=subprocess.STDOUT, timeout=timeout, check=False)


def run_logged(command: list[str], log: Path, *, cwd: Path | None = None,
               timeout: int = 240) -> None:
    """Keep emulator diagnostics on disk, including partial output on timeout."""
    try:
        result = run(command, cwd=cwd, timeout=timeout)
    except subprocess.TimeoutExpired as error:
        output = error.output or b""
        text = output.decode("utf-8", errors="backslashreplace") if isinstance(output, bytes) else output
        log.write_text(text + f"\nTimed out after {timeout} seconds.\n", encoding="utf-8")
        raise RuntimeError(f"NeoST timed out after {timeout} seconds; see {log}") from error
    log.write_text(result.stdout, encoding="utf-8")
    if result.returncode:
        raise RuntimeError(f"NeoST exited {result.returncode}; see {log}")


def require(condition: bool, message: str) -> None:
    """Raise a scenario failure when an assertion fails."""
    if not condition:
        raise RuntimeError(message)


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with Path(path).open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def default_artifact_root() -> Path:
    """Return the configured artifact root or a temp-backed default."""
    configured = os.environ.get("NEOST_ARTIFACT_ROOT")
    if configured:
        return Path(configured).expanduser().resolve()
    return (Path(tempfile.gettempdir()) / "neost-mcp" / "runs").resolve()


def create_output(requested: Path | None, *, parent: Path, prefix: str) -> Path:
    """Create a fresh artifact directory; never reuse an existing guest tree."""
    if requested is not None:
        output = Path(requested).expanduser().resolve()
    else:
        timestamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
        base = Path(parent).expanduser().resolve()
        output = base / f"{prefix}-{timestamp}"
        suffix = 1
        while output.exists():
            output = base / f"{prefix}-{timestamp}-{suffix}"
            suffix += 1
    try:
        output.mkdir(parents=True)
    except FileExistsError as error:
        raise FileExistsError(f"output already exists; choose a new path: {output}") from error
    return output


def _detect_app_root(headless: Path) -> Path | None:
    """Return the extracted AppImage root if bundled ROMs exist beside the binary."""
    root = headless.parent.parent.parent
    roms_dir = root / "usr" / "roms"
    if (roms_dir / DEFAULT_BUNDLED_ROM).is_file():
        return root
    if roms_dir.is_dir() and any(roms_dir.glob("*.img")):
        return root
    return None


def acquire_headless(explicit: Path | None = None,
                     appimage: Path | None = None,
                     scratch: Path | None = None) -> tuple[Path, Path | None]:
    """Locate ``neost-headless`` and optional extracted AppImage root.

    Lookup order:
    1. Explicit ``explicit`` argument
    2. ``NEOST_HEADLESS`` environment variable
    3. ``neost-headless`` on ``PATH``
    4. Extract ``appimage`` (or ``NEOST_APPIMAGE``) into ``scratch``
    """
    env_headless = os.environ.get("NEOST_HEADLESS")
    if explicit is not None:
        found: str | None = str(Path(explicit).expanduser())
    elif env_headless:
        found = str(Path(env_headless).expanduser())
    else:
        found = shutil.which("neost-headless")

    if found:
        headless = Path(found).resolve()
        if not headless.is_file():
            raise RuntimeError(f"NeoST headless executable not found: {headless}")
        return headless, _detect_app_root(headless)

    env_appimage = os.environ.get("NEOST_APPIMAGE")
    candidate = appimage if appimage is not None else (Path(env_appimage) if env_appimage else None)
    if candidate is None:
        raise RuntimeError(
            "NeoST headless executable not found on PATH; set NEOST_HEADLESS, "
            "NEOST_APPIMAGE, or pass an explicit path"
        )
    resolved_appimage = Path(candidate).expanduser().resolve()
    if not resolved_appimage.is_file():
        raise RuntimeError(
            f"NeoST AppImage not found: {resolved_appimage}; pass an explicit neost-headless path"
        )
    if scratch is None:
        raise RuntimeError("scratch directory is required to extract NeoST AppImage")
    extraction = Path(scratch) / "neost-appimage"
    extraction.mkdir(parents=True)
    result = run([str(resolved_appimage), "--appimage-extract"], cwd=extraction, timeout=120)
    if result.returncode:
        raise RuntimeError(f"NeoST AppImage extraction failed:\n{result.stdout}")
    root = extraction / "squashfs-root"
    headless = root / "usr" / "bin" / "neost-headless"
    if not headless.is_file():
        raise RuntimeError(f"AppImage has no headless executable: {headless}")
    return headless, root


def _rom_search_dirs(app_root: Path | None = None,
                     rom_dir: Path | None = None) -> list[Path]:
    """Return configured ROM directories in precedence order (highest first)."""
    dirs: list[Path] = []
    configured_dir = rom_dir
    if configured_dir is None:
        env_rom_dir = os.environ.get("NEOST_ROM_DIR")
        if env_rom_dir:
            configured_dir = Path(env_rom_dir)
    if configured_dir is not None:
        dirs.append(Path(configured_dir).expanduser())
    if app_root is not None:
        dirs.append(Path(app_root).expanduser() / "usr" / "roms")
    return dirs


def discover_roms(app_root: Path | None = None,
                  rom_dir: Path | None = None) -> dict[str, Path]:
    """Discover ROM images from bundled AppImage ROMs and an optional ROM directory.

    Entries in ``rom_dir`` (or ``NEOST_ROM_DIR``) override bundled ROMs with the
    same filename.
    """
    found: dict[str, Path] = {}
    for directory in reversed(_rom_search_dirs(app_root=app_root, rom_dir=rom_dir)):
        if not directory.is_dir():
            continue
        try:
            entries = sorted(directory.iterdir())
        except OSError:
            continue
        for entry in entries:
            if entry.is_file() and entry.suffix.lower() in (".img", ".rom"):
                found[entry.name] = entry.resolve()
    return found


def resolve_rom(explicit: Path | str | None = None,
                app_root: Path | None = None,
                *,
                rom_dir: Path | None = None) -> Path:
    """Resolve a TOS/EmuTOS ROM path.

    If ``explicit`` is provided:
    - An existing file path is returned directly.
    - A bare filename (e.g. ``"etos192us.img"``) is also probed directly in
      ``rom_dir`` / ``NEOST_ROM_DIR`` and ``app_root/usr/roms``.
    If ``explicit`` is ``None``, probes ``etos192us.img`` directly in
    precedence order (``rom_dir`` / ``NEOST_ROM_DIR`` first, then
    ``app_root/usr/roms``) without enumerating directories.
    """
    search_dirs = _rom_search_dirs(app_root=app_root, rom_dir=rom_dir)
    if explicit is not None:
        candidate = Path(explicit).expanduser()
        if candidate.is_file():
            return candidate.resolve()
        if not candidate.is_absolute() and candidate.parent == Path("."):
            for directory in search_dirs:
                probed = directory / candidate.name
                if probed.is_file():
                    return probed.resolve()
        raise RuntimeError(f"TOS ROM unavailable: {explicit}")

    for directory in search_dirs:
        probed = directory / DEFAULT_BUNDLED_ROM
        if probed.is_file():
            return probed.resolve()
    raise RuntimeError(
        f"TOS ROM unavailable ({DEFAULT_BUNDLED_ROM} not found); "
        "pass a ROM path, set NEOST_ROM_DIR, or use the NeoST AppImage"
    )


def mtools_available() -> dict[str, str | None]:
    """Return a map of mtools commands to their resolved paths (or None)."""
    return {name: shutil.which(name) for name in MTOOLS_COMMANDS}


def detect_rom_country_code(rom_path: Path | str) -> int | None:
    """Read the Atari TOS ROM header ``os_conf`` country code (``os_conf >> 1``).

    Returns ``None`` if the file does not exist, is shorter than 30 bytes, or
    does not begin with a 68000 ``BRA.S`` (``0x60``) TOS ``OSHEADER``.
    Standard Atari country codes include ``0=US``, ``1=DE``, ``2=FR``,
    ``3=UK``, ``4=ES``, ``5=IT``, ``6=SE``, ``7=CH-FR``, ``8=CH-DE``,
    with ``127`` / ``0x7FFF`` used for multi-language ROMs.
    """
    path = Path(rom_path).expanduser()
    if not path.is_file():
        return None
    with path.open("rb") as stream:
        header = stream.read(0x1E)
    if len(header) < 0x1E or header[0] != 0x60:
        return None
    os_conf = struct.unpack_from(">H", header, 0x1C)[0]
    return os_conf >> 1
