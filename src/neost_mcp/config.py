"""Configuration and machine/ROM profile loader for NeoST-MCP.

Supports zero-config defaults, optional TOML configuration
(``NEOST_MCP_CONFIG`` or ``~/.config/neost-mcp/config.toml``), and environment
variable overrides.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
import math
import os
from pathlib import Path
import tomllib

from .core.common import default_artifact_root
from .keymap import normalize_layout

VALID_MACHINES = frozenset({"st", "megast", "ste", "megaste"})
VALID_MEMORY_SIZES = frozenset({"256k", "512k", "1m", "2m", "2176k", "2560k", "4m"})

_KNOWN_TOP_LEVEL_KEYS = frozenset({
    "headless",
    "appimage",
    "rom_dir",
    "artifact_root",
    "max_sessions",
    "idle_timeout",
    "default_timeout",
    "max_run_frames",
    "profiles",
})

_KNOWN_PROFILE_KEYS = frozenset({
    "machine",
    "mem",
    "mono",
    "rom",
    "no_disk",
    "enable_gemdos",
    "extra_options",
    "auto",
    "slots",
    "timeout",
    "keyboard_layout",
})


def _validate_positive_float(value: object, name: str) -> float:
    if (isinstance(value, bool) or not isinstance(value, (int, float)) or
            not math.isfinite(value) or value <= 0):
        raise ValueError(f"{name} must be a positive finite number")
    return float(value)


def _validate_non_negative_float(value: object, name: str) -> float:
    if (isinstance(value, bool) or not isinstance(value, (int, float)) or
            not math.isfinite(value) or value < 0):
        raise ValueError(f"{name} must be a non-negative finite number")
    return float(value)


def _validate_positive_int(value: object, name: str, *, maximum: int | None = None) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ValueError(f"{name} must be a positive integer")
    if maximum is not None and value > maximum:
        raise ValueError(f"{name} must be <= {maximum}")
    return value


@dataclass(frozen=True)
class Profile:
    """Reusable machine and ROM preset for starting NeoST sessions."""

    name: str
    machine: str | None = None
    mem: str | None = None
    mono: bool = False
    rom: str | None = None
    no_disk: bool = True
    enable_gemdos: bool = True
    extra_options: tuple[str, ...] = ()
    auto: str | None = None
    slots: int = 64
    timeout: float | None = None
    keyboard_layout: str | None = None

    def __post_init__(self) -> None:
        if not self.name or not isinstance(self.name, str):
            raise ValueError("profile name must be a non-empty string")
        if self.machine is not None and self.machine not in VALID_MACHINES:
            raise ValueError(
                f"invalid machine {self.machine!r}; expected one of {sorted(VALID_MACHINES)}"
            )
        if self.mem is not None and self.mem not in VALID_MEMORY_SIZES:
            raise ValueError(
                f"invalid mem {self.mem!r}; expected one of {sorted(VALID_MEMORY_SIZES)}"
            )
        if not isinstance(self.mono, bool):
            raise ValueError("mono must be a boolean")
        if not isinstance(self.no_disk, bool):
            raise ValueError("no_disk must be a boolean")
        if not isinstance(self.enable_gemdos, bool):
            raise ValueError("enable_gemdos must be a boolean")
        _validate_positive_int(self.slots, "slots", maximum=4096)
        if self.timeout is not None:
            _validate_positive_float(self.timeout, "timeout")
        if self.keyboard_layout is not None:
            normalize_layout(self.keyboard_layout)
        if any(not isinstance(opt, str) for opt in self.extra_options):
            raise ValueError("extra_options must be strings")

    def to_cli_options(self) -> list[str]:
        """Expand this profile into NeoST CLI options (excluding ROM/media/auto)."""
        options: list[str] = []
        if self.machine is not None:
            options.extend(["--machine", self.machine])
        if self.mem is not None:
            options.extend(["--mem", self.mem])
        if self.mono:
            options.append("--mono")
        if self.no_disk:
            options.append("--no-disk")
        options.extend(self.extra_options)
        return options

    def to_dict(self) -> dict[str, object]:
        return {
            "name": self.name,
            "machine": self.machine,
            "mem": self.mem,
            "mono": self.mono,
            "rom": self.rom,
            "no_disk": self.no_disk,
            "enable_gemdos": self.enable_gemdos,
            "extra_options": list(self.extra_options),
            "auto": self.auto,
            "slots": self.slots,
            "timeout": self.timeout,
            "keyboard_layout": self.keyboard_layout,
        }


BUILTIN_PROFILES: dict[str, Profile] = {
    "emutos-st": Profile(
        name="emutos-st",
        machine="st",
        mem="4m",
        mono=False,
        rom=None,
        no_disk=True,
    ),
    "emutos-ste": Profile(
        name="emutos-ste",
        machine="ste",
        mem="4m",
        mono=False,
        rom=None,
        no_disk=True,
    ),
    "emutos-mono": Profile(
        name="emutos-mono",
        machine="st",
        mem="4m",
        mono=True,
        rom=None,
        no_disk=True,
    ),
    "emutos-megaste": Profile(
        name="emutos-megaste",
        machine="megaste",
        mem="4m",
        mono=True,
        rom=None,
        no_disk=True,
    ),
}


@dataclass(frozen=True)
class Config:
    """Resolved runtime configuration for NeoST-MCP."""

    headless: Path | None = None
    appimage: Path | None = None
    rom_dir: Path | None = None
    artifact_root: Path = field(default_factory=default_artifact_root)
    max_sessions: int = 4
    idle_timeout: float = 900.0
    default_timeout: float = 180.0
    max_run_frames: int = 500_000
    profiles: dict[str, Profile] = field(default_factory=lambda: dict(BUILTIN_PROFILES))
    config_path: Path | None = None

    def __post_init__(self) -> None:
        _validate_positive_int(self.max_sessions, "max_sessions")
        _validate_non_negative_float(self.idle_timeout, "idle_timeout")
        _validate_positive_float(self.default_timeout, "default_timeout")
        _validate_positive_int(self.max_run_frames, "max_run_frames", maximum=10_000_000)


def default_config_path(env: Mapping[str, str] | None = None) -> Path:
    """Return the default user TOML config path."""
    source_env = os.environ if env is None else env
    xdg = source_env.get("XDG_CONFIG_HOME")
    base = Path(xdg).expanduser() if xdg else Path.home() / ".config"
    return base / "neost-mcp" / "config.toml"


def _parse_optional_path(value: object, name: str) -> Path | None:
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} must be a non-empty path string")
    return Path(value).expanduser().resolve()


def _parse_profile(name: str, raw: object) -> Profile:
    if not isinstance(raw, Mapping):
        raise ValueError(f"profile {name!r} must be a TOML table")
    unknown = set(raw.keys()) - _KNOWN_PROFILE_KEYS
    if unknown:
        raise ValueError(f"unknown keys in profile {name!r}: {sorted(unknown)}")
    extra = raw.get("extra_options", [])
    if not isinstance(extra, list) or any(not isinstance(item, str) for item in extra):
        raise ValueError(f"profile {name!r}.extra_options must be a list of strings")
    rom = raw.get("rom")
    if rom is not None and not isinstance(rom, str):
        raise ValueError(f"profile {name!r}.rom must be a string")
    auto = raw.get("auto")
    if auto is not None and not isinstance(auto, str):
        raise ValueError(f"profile {name!r}.auto must be a string")
    keyboard_layout = raw.get("keyboard_layout")
    if keyboard_layout is not None:
        if not isinstance(keyboard_layout, str):
            raise ValueError(f"profile {name!r}.keyboard_layout must be a string")
        keyboard_layout = normalize_layout(keyboard_layout)
    return Profile(
        name=name,
        machine=raw.get("machine"),
        mem=raw.get("mem"),
        mono=raw.get("mono", False),
        rom=rom,
        no_disk=raw.get("no_disk", True),
        enable_gemdos=raw.get("enable_gemdos", True),
        extra_options=tuple(extra),
        auto=auto,
        slots=raw.get("slots", 64),
        timeout=raw.get("timeout"),
        keyboard_layout=keyboard_layout,
    )


def _parse_env_int(env: Mapping[str, str], var: str) -> int | None:
    raw = env.get(var)
    if raw is None or not raw.strip():
        return None
    try:
        return int(raw.strip())
    except ValueError as error:
        raise ValueError(f"{var} must be an integer, got {raw!r}") from error


def _parse_env_float(env: Mapping[str, str], var: str) -> float | None:
    raw = env.get(var)
    if raw is None or not raw.strip():
        return None
    try:
        return float(raw.strip())
    except ValueError as error:
        raise ValueError(f"{var} must be a number, got {raw!r}") from error


def load_config(config_path: Path | str | None = None, *,
                env: Mapping[str, str] | None = None) -> Config:
    """Load NeoST-MCP configuration from defaults, optional TOML, and env vars."""
    source_env = os.environ if env is None else env

    explicit_path: Path | None = None
    if config_path is not None:
        explicit_path = Path(config_path).expanduser()
    elif source_env.get("NEOST_MCP_CONFIG"):
        explicit_path = Path(source_env["NEOST_MCP_CONFIG"]).expanduser()

    loaded_path: Path | None = None
    raw_data: dict[str, object] = {}
    if explicit_path is not None:
        if not explicit_path.is_file():
            raise FileNotFoundError(f"NeoST-MCP config file not found: {explicit_path}")
        loaded_path = explicit_path.resolve()
        raw_data = tomllib.loads(loaded_path.read_text(encoding="utf-8"))
    else:
        candidate = default_config_path(source_env)
        if candidate.is_file():
            loaded_path = candidate.resolve()
            raw_data = tomllib.loads(loaded_path.read_text(encoding="utf-8"))

    unknown = set(raw_data.keys()) - _KNOWN_TOP_LEVEL_KEYS
    if unknown:
        raise ValueError(f"unknown top-level config keys: {sorted(unknown)}")

    headless = _parse_optional_path(raw_data.get("headless"), "headless")
    appimage = _parse_optional_path(raw_data.get("appimage"), "appimage")
    rom_dir = _parse_optional_path(raw_data.get("rom_dir"), "rom_dir")
    artifact_root = (
        _parse_optional_path(raw_data.get("artifact_root"), "artifact_root")
        or default_artifact_root()
    )
    max_sessions = (
        _validate_positive_int(raw_data["max_sessions"], "max_sessions")
        if "max_sessions" in raw_data else 4
    )
    idle_timeout = (
        _validate_non_negative_float(raw_data["idle_timeout"], "idle_timeout")
        if "idle_timeout" in raw_data else 900.0
    )
    default_timeout = (
        _validate_positive_float(raw_data["default_timeout"], "default_timeout")
        if "default_timeout" in raw_data else 180.0
    )
    max_run_frames = (
        _validate_positive_int(
            raw_data["max_run_frames"], "max_run_frames", maximum=10_000_000
        )
        if "max_run_frames" in raw_data else 500_000
    )

    profiles = dict(BUILTIN_PROFILES)
    raw_profiles = raw_data.get("profiles")
    if raw_profiles is not None:
        if not isinstance(raw_profiles, Mapping):
            raise ValueError("profiles must be a TOML table")
        for name, table in raw_profiles.items():
            profiles[str(name)] = _parse_profile(str(name), table)

    # Environment variable overrides take precedence over TOML values.
    if source_env.get("NEOST_HEADLESS"):
        headless = Path(source_env["NEOST_HEADLESS"]).expanduser().resolve()
    if source_env.get("NEOST_APPIMAGE"):
        appimage = Path(source_env["NEOST_APPIMAGE"]).expanduser().resolve()
    if source_env.get("NEOST_ROM_DIR"):
        rom_dir = Path(source_env["NEOST_ROM_DIR"]).expanduser().resolve()
    if source_env.get("NEOST_ARTIFACT_ROOT"):
        artifact_root = Path(source_env["NEOST_ARTIFACT_ROOT"]).expanduser().resolve()

    env_max_sessions = _parse_env_int(source_env, "NEOST_MAX_SESSIONS")
    if env_max_sessions is not None:
        max_sessions = _validate_positive_int(env_max_sessions, "NEOST_MAX_SESSIONS")
    env_idle = _parse_env_float(source_env, "NEOST_IDLE_TIMEOUT")
    if env_idle is not None:
        idle_timeout = _validate_non_negative_float(env_idle, "NEOST_IDLE_TIMEOUT")
    env_timeout = _parse_env_float(source_env, "NEOST_DEFAULT_TIMEOUT")
    if env_timeout is not None:
        default_timeout = _validate_positive_float(env_timeout, "NEOST_DEFAULT_TIMEOUT")
    env_max_frames = _parse_env_int(source_env, "NEOST_MAX_RUN_FRAMES")
    if env_max_frames is not None:
        max_run_frames = _validate_positive_int(
            env_max_frames, "NEOST_MAX_RUN_FRAMES", maximum=10_000_000
        )

    return Config(
        headless=headless,
        appimage=appimage,
        rom_dir=rom_dir,
        artifact_root=artifact_root,
        max_sessions=max_sessions,
        idle_timeout=idle_timeout,
        default_timeout=default_timeout,
        max_run_frames=max_run_frames,
        profiles=profiles,
        config_path=loaded_path,
    )
