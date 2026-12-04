"""Atari ST IKBD scancode tables for US, UK, and DE TOS/EmuTOS layouts.

Scancodes match the physical Atari ST IKBD matrix (0x01..0x72) and the
standard TOS / EmuTOS ``keyb_us.h``, ``keyb_uk.h``, and ``keyb_de.h`` tables.
"""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path
from typing import Protocol

from .core.common import detect_rom_country_code
from .core.server import Observation

SCANCODE_ESCAPE = 0x01
SCANCODE_BACKSPACE = 0x0E
SCANCODE_TAB = 0x0F
SCANCODE_RETURN = 0x1C
SCANCODE_CTRL = 0x1D
SCANCODE_LSHIFT = 0x2A
SCANCODE_RSHIFT = 0x36
SCANCODE_ALT = 0x38
SCANCODE_SPACE = 0x39
SCANCODE_CAPSLOCK = 0x3A

SUPPORTED_LAYOUTS = ("us", "uk", "de")

# Atari TOS OSHEADER os_conf country codes (os_conf >> 1) mapped to layouts
# supported by this module. Unknown/unsupported/multi-language codes fall back
# to the caller's default ("us").
TOS_COUNTRY_LAYOUTS: dict[int, str] = {
    0: "us",  # USA
    1: "de",  # Germany
    3: "uk",  # United Kingdom
}

NAMED_KEYS: dict[str, int] = {
    "escape": SCANCODE_ESCAPE,
    "esc": SCANCODE_ESCAPE,
    "backspace": SCANCODE_BACKSPACE,
    "bs": SCANCODE_BACKSPACE,
    "tab": SCANCODE_TAB,
    "return": SCANCODE_RETURN,
    "enter": SCANCODE_RETURN,
    "cr": SCANCODE_RETURN,
    "ctrl": SCANCODE_CTRL,
    "control": SCANCODE_CTRL,
    "lshift": SCANCODE_LSHIFT,
    "shift": SCANCODE_LSHIFT,
    "rshift": SCANCODE_RSHIFT,
    "alt": SCANCODE_ALT,
    "alternate": SCANCODE_ALT,
    "space": SCANCODE_SPACE,
    "capslock": SCANCODE_CAPSLOCK,
    "caps": SCANCODE_CAPSLOCK,
    "f1": 0x3B,
    "f2": 0x3C,
    "f3": 0x3D,
    "f4": 0x3E,
    "f5": 0x3F,
    "f6": 0x40,
    "f7": 0x41,
    "f8": 0x42,
    "f9": 0x43,
    "f10": 0x44,
    "home": 0x47,
    "clr": 0x47,
    "clrhome": 0x47,
    "up": 0x48,
    "kp_minus": 0x4A,
    "left": 0x4B,
    "right": 0x4D,
    "kp_plus": 0x4E,
    "down": 0x50,
    "insert": 0x52,
    "ins": 0x52,
    "delete": 0x53,
    "del": 0x53,
    "undo": 0x61,
    "help": 0x62,
    "kp_lparen": 0x63,
    "kp_rparen": 0x64,
    "kp_div": 0x65,
    "kp_mul": 0x66,
    "kp_7": 0x67,
    "kp_8": 0x68,
    "kp_9": 0x69,
    "kp_4": 0x6A,
    "kp_5": 0x6B,
    "kp_6": 0x6C,
    "kp_1": 0x6D,
    "kp_2": 0x6E,
    "kp_3": 0x6F,
    "kp_0": 0x70,
    "kp_dot": 0x71,
    "kp_enter": 0x72,
}

_MODIFIER_ALIASES: dict[str, int] = {
    "ctrl": SCANCODE_CTRL,
    "control": SCANCODE_CTRL,
    "shift": SCANCODE_LSHIFT,
    "lshift": SCANCODE_LSHIFT,
    "rshift": SCANCODE_RSHIFT,
    "alt": SCANCODE_ALT,
    "alternate": SCANCODE_ALT,
}

_CONTROL_CHARS: dict[str, tuple[int, ...]] = {
    "\n": (SCANCODE_RETURN,),
    "\r": (SCANCODE_RETURN,),
    "\t": (SCANCODE_TAB,),
    "\b": (SCANCODE_BACKSPACE,),
    "\x1b": (SCANCODE_ESCAPE,),
}


def _build_table(
    rows: Sequence[tuple[int, str, str]],
    *,
    alt: Sequence[tuple[int, str]] = (),
    alt_shift: Sequence[tuple[int, str]] = (),
) -> dict[str, tuple[int, ...]]:
    table: dict[str, tuple[int, ...]] = dict(_CONTROL_CHARS)
    table[" "] = (SCANCODE_SPACE,)
    for start_scan, unshifted, shifted in rows:
        if len(unshifted) != len(shifted):
            raise AssertionError("unshifted and shifted rows must have equal length")
        for offset, (u_char, s_char) in enumerate(zip(unshifted, shifted)):
            scan = start_scan + offset
            if u_char != "\0" and u_char not in table:
                table[u_char] = (scan,)
            if s_char != "\0" and s_char not in table:
                table[s_char] = (SCANCODE_LSHIFT, scan)
    for scan, ch in alt:
        table[ch] = (SCANCODE_ALT, scan)
    for scan, ch in alt_shift:
        table[ch] = (SCANCODE_ALT, SCANCODE_LSHIFT, scan)
    return table


_LAYOUT_TABLES: dict[str, dict[str, tuple[int, ...]]] = {
    "us": _build_table([
        (0x02, "1234567890-=", "!@#$%^&*()_+"),
        (0x10, "qwertyuiop[]", "QWERTYUIOP{}"),
        (0x1E, "asdfghjkl;'`", 'ASDFGHJKL:"~'),
        (0x2B, "\\", "|"),
        (0x2C, "zxcvbnm,./", "ZXCVBNM<>?"),
    ]),
    "uk": _build_table([
        (0x02, "1234567890-=", '!"£$%^&*()_+'),
        (0x10, "qwertyuiop[]", "QWERTYUIOP{}"),
        (0x1E, "asdfghjkl;'`", "ASDFGHJKL:@\0"),
        (0x2B, "#", "~"),
        (0x2C, "zxcvbnm,./", "ZXCVBNM<>?"),
        (0x60, "\\", "|"),
    ]),
    "de": _build_table(
        [
            (0x02, "1234567890ß'", '!"§$%&/()=?`'),
            (0x10, "qwertzuiopü+", "QWERTZUIOPÜ*"),
            (0x1E, "asdfghjklöä#", "ASDFGHJKLÖÄ^"),
            (0x2B, "~", "|"),
            (0x2C, "yxcvbnm,.-", "YXCVBNM;:_"),
            (0x60, "<", ">"),
        ],
        alt=[
            (0x1A, "@"),
            (0x27, "["),
            (0x28, "]"),
        ],
        alt_shift=[
            (0x1A, "\\"),
            (0x27, "{"),
            (0x28, "}"),
        ],
    ),
}


def normalize_layout(layout: str) -> str:
    """Validate and normalize a layout name (``us``, ``uk``, or ``de``)."""
    if not isinstance(layout, str):
        raise ValueError("layout must be a string")
    key = layout.strip().lower()
    if key not in _LAYOUT_TABLES:
        raise ValueError(
            f"unsupported keyboard layout {layout!r}; expected one of {SUPPORTED_LAYOUTS}"
        )
    return key


def detect_rom_keyboard_layout(
    rom_path: Path | str, *, default: str = "us"
) -> str:
    """Detect a supported keyboard layout from an Atari TOS/EmuTOS ROM header.

    Inspects ``os_conf`` at byte offset ``0x1C`` (``country = os_conf >> 1``).
    Falls back to ``default`` (``"us"``) for unsupported, multi-language, or
    non-TOS files.
    """
    fallback = normalize_layout(default)
    country = detect_rom_country_code(rom_path)
    if country is None:
        return fallback
    return TOS_COUNTRY_LAYOUTS.get(country, fallback)


def lookup_named_key(name: str) -> int:
    """Look up an Atari ST scancode for a named key (case-insensitive)."""
    if not isinstance(name, str) or not name.strip():
        raise ValueError("key name must be a non-empty string")
    normalized = name.strip().lower()
    if normalized not in NAMED_KEYS:
        raise ValueError(f"unknown key name: {name!r}")
    return NAMED_KEYS[normalized]


def char_to_scancodes(char: str, layout: str = "us") -> tuple[int, ...]:
    """Map a single character to an Atari ST scancode sequence (modifiers first)."""
    if not isinstance(char, str) or len(char) != 1:
        raise ValueError("char must be a single character")
    table = _LAYOUT_TABLES[normalize_layout(layout)]
    if char not in table:
        raise ValueError(f"character {char!r} is not representable in layout {layout!r}")
    return table[char]


def encode_text(text: str, layout: str = "us") -> list[tuple[int, ...]]:
    """Encode a string into a list of Atari ST scancode events/chords.

    ``\\r\\n`` is collapsed to a single Return keypress. Control characters
    ``\\n``, ``\\r``, ``\\t``, ``\\b``, and ``\\x1b`` map to Return, Tab,
    Backspace, and Escape.
    """
    if not isinstance(text, str):
        raise ValueError("text must be a string")
    norm_layout = normalize_layout(layout)
    table = _LAYOUT_TABLES[norm_layout]
    events: list[tuple[int, ...]] = []
    index = 0
    while index < len(text):
        ch = text[index]
        if ch == "\r" and index + 1 < len(text) and text[index + 1] == "\n":
            events.append((SCANCODE_RETURN,))
            index += 2
            continue
        if ch not in table:
            raise ValueError(
                f"character {ch!r} at index {index} is not representable in layout {norm_layout!r}"
            )
        events.append(table[ch])
        index += 1
    return events


def parse_key(spec: str, layout: str = "us") -> tuple[int, ...]:
    """Parse a named key, single character, or modifier chord into scancodes.

    Examples:
        - ``"Return"`` -> ``(0x1C,)``
        - ``"F1"`` -> ``(0x3B,)``
        - ``"Ctrl+C"`` -> ``(0x1D, 0x2E)``
        - ``"Alt+Shift+A"`` -> ``(0x38, 0x2A, 0x1E)``
        - ``"+"`` -> scancode(s) for literal ``'+'``
    """
    if not isinstance(spec, str) or not spec:
        raise ValueError("key specification must be a non-empty string")
    norm_layout = normalize_layout(layout)

    # Single literal character (including '+' or ' ').
    if len(spec) == 1:
        return char_to_scancodes(spec, norm_layout)

    stripped = spec.strip()
    if stripped.lower() in NAMED_KEYS:
        return (NAMED_KEYS[stripped.lower()],)

    if "+" not in stripped:
        raise ValueError(f"unknown key specification: {spec!r}")

    # Support trailing literal '+' such as "Ctrl++".
    if stripped.endswith("++"):
        prefix_parts = stripped[:-2].split("+")
        key_token = "+"
    else:
        parts = stripped.split("+")
        prefix_parts = parts[:-1]
        key_token = parts[-1]

    modifiers: list[int] = []
    for part in prefix_parts:
        mod_name = part.strip().lower()
        if mod_name not in _MODIFIER_ALIASES:
            raise ValueError(f"unknown modifier {part!r} in key specification {spec!r}")
        code = _MODIFIER_ALIASES[mod_name]
        if code not in modifiers:
            modifiers.append(code)

    if len(key_token) == 1:
        base_codes = char_to_scancodes(key_token, norm_layout)
        # If explicit modifiers are provided with an uppercase letter like "Ctrl+C",
        # map the base unshifted key rather than implicitly injecting Shift unless
        # the caller asked for Shift or a punctuation symbol that needs Shift.
        if key_token.isalpha() and key_token.isupper():
            base_codes = char_to_scancodes(key_token.lower(), norm_layout)
    else:
        base_codes = (lookup_named_key(key_token),)

    combined = list(modifiers)
    for code in base_codes:
        if code not in combined:
            combined.append(code)
    return tuple(combined)


class _KeyInputTarget(Protocol):
    def press_key(self, scancode: int, frames: int = 1) -> Observation: ...
    def chord(self, scancodes: Sequence[int], frames: int = 1) -> Observation: ...
    def run_frames(self, count: int, timeout: float | None = None) -> Observation: ...
    def observe(self) -> Observation: ...


def send_events(
    target: _KeyInputTarget,
    events: Sequence[tuple[int, ...]],
    *,
    key_frames: int = 1,
    gap_frames: int = 1,
) -> Observation:
    """Replay encoded scancode events on a ``NeoSTServer``-compatible target."""
    if (isinstance(key_frames, bool) or not isinstance(key_frames, int) or
            key_frames < 1):
        raise ValueError("key_frames must be an integer >= 1")
    if (isinstance(gap_frames, bool) or not isinstance(gap_frames, int) or
            gap_frames < 0):
        raise ValueError("gap_frames must be an integer >= 0")

    if not events:
        return target.observe()

    last_obs: Observation | None = None
    for index, codes in enumerate(events):
        if len(codes) == 1:
            last_obs = target.press_key(codes[0], frames=key_frames)
        else:
            last_obs = target.chord(codes, frames=key_frames)
        if gap_frames > 0 and index + 1 < len(events):
            last_obs = target.run_frames(gap_frames)
    assert last_obs is not None
    return last_obs


def type_text(
    target: _KeyInputTarget,
    text: str,
    *,
    layout: str = "us",
    key_frames: int = 1,
    gap_frames: int = 1,
) -> Observation:
    """Encode and type a text string onto a running NeoST server."""
    events = encode_text(text, layout=layout)
    return send_events(target, events, key_frames=key_frames, gap_frames=gap_frames)
