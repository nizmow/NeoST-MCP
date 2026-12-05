"""Pure-stdlib core library for headless NeoST automation."""

from __future__ import annotations

from .common import (
    DEFAULT_BUNDLED_ROM,
    MTOOLS_COMMANDS,
    acquire_headless,
    create_output,
    default_artifact_root,
    detect_rom_country_code,
    discover_roms,
    mtools_available,
    require,
    resolve_rom,
    run,
    run_logged,
    sha256,
)
from .host import NeoSTHost
from .image import DiskImage, MagiCImage, detect_partition_offset, validate_guest_path
from .screen import (
    Box,
    bbox_inside,
    diff_stats,
    encode_png,
    ppm_to_png,
    ppm_to_png_bytes,
    read_ppm,
    read_ppm_dimensions,
)
from .server import (
    NeoSTError,
    NeoSTServer,
    NeoSTTransportError,
    Observation,
    WaitTimeoutError,
    normalize_mouse_button,
)

__all__ = [
    "Box",
    "DEFAULT_BUNDLED_ROM",
    "DiskImage",
    "MTOOLS_COMMANDS",
    "MagiCImage",
    "NeoSTError",
    "NeoSTHost",
    "NeoSTServer",
    "NeoSTTransportError",
    "Observation",
    "WaitTimeoutError",
    "acquire_headless",
    "bbox_inside",
    "create_output",
    "default_artifact_root",
    "detect_partition_offset",
    "detect_rom_country_code",
    "diff_stats",
    "discover_roms",
    "encode_png",
    "mtools_available",
    "normalize_mouse_button",
    "ppm_to_png",
    "ppm_to_png_bytes",
    "read_ppm",
    "read_ppm_dimensions",
    "require",
    "resolve_rom",
    "run",
    "run_logged",
    "sha256",
    "validate_guest_path",
]
