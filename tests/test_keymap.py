"""Unit tests for Atari ST US, UK, and DE scancode keymaps."""

from __future__ import annotations

import unittest

from neost_mcp.core.server import Observation
from neost_mcp.keymap import (
    SCANCODE_ALT,
    SCANCODE_BACKSPACE,
    SCANCODE_CTRL,
    SCANCODE_ESCAPE,
    SCANCODE_LSHIFT,
    SCANCODE_RETURN,
    SCANCODE_TAB,
    SUPPORTED_LAYOUTS,
    char_to_scancodes,
    encode_text,
    lookup_named_key,
    parse_key,
    type_text,
)


class FakeKeyTarget:
    def __init__(self):
        self.events: list[tuple[str, object]] = []
        self.frame = 0

    def _obs(self) -> Observation:
        return Observation(frame=self.frame, screen="0" * 16)

    def press_key(self, scancode: int, frames: int = 1) -> Observation:
        self.events.append(("press", scancode, frames))
        self.frame += frames
        return self._obs()

    def chord(self, scancodes, frames: int = 1) -> Observation:
        self.events.append(("chord", tuple(scancodes), frames))
        self.frame += frames
        return self._obs()

    def run_frames(self, count: int, timeout=None) -> Observation:
        self.events.append(("gap", count))
        self.frame += count
        return self._obs()

    def observe(self) -> Observation:
        self.events.append(("observe",))
        return self._obs()


class KeymapTests(unittest.TestCase):
    def test_all_printable_ascii_is_mapped_in_every_layout(self):
        for layout in SUPPORTED_LAYOUTS:
            for codepoint in range(32, 127):
                ch = chr(codepoint)
                with self.subTest(layout=layout, char=ch):
                    codes = char_to_scancodes(ch, layout)
                    self.assertTrue(1 <= len(codes) <= 3)
                    for scan in codes:
                        self.assertTrue(1 <= scan <= 127)

    def test_us_uk_de_layout_specific_scancodes(self):
        # US layout
        self.assertEqual(char_to_scancodes("@", "us"), (SCANCODE_LSHIFT, 0x03))
        self.assertEqual(char_to_scancodes('"', "us"), (SCANCODE_LSHIFT, 0x28))
        self.assertEqual(char_to_scancodes("\\", "us"), (0x2B,))
        self.assertEqual(char_to_scancodes("|", "us"), (SCANCODE_LSHIFT, 0x2B))
        self.assertEqual(char_to_scancodes("`", "us"), (0x29,))
        self.assertEqual(char_to_scancodes("~", "us"), (SCANCODE_LSHIFT, 0x29))

        # UK layout (TOS/EmuTOS keyb_uk.h)
        self.assertEqual(char_to_scancodes('"', "uk"), (SCANCODE_LSHIFT, 0x03))
        self.assertEqual(char_to_scancodes("£", "uk"), (SCANCODE_LSHIFT, 0x04))
        self.assertEqual(char_to_scancodes("@", "uk"), (SCANCODE_LSHIFT, 0x28))
        self.assertEqual(char_to_scancodes("#", "uk"), (0x2B,))
        self.assertEqual(char_to_scancodes("~", "uk"), (SCANCODE_LSHIFT, 0x2B))
        self.assertEqual(char_to_scancodes("\\", "uk"), (0x60,))
        self.assertEqual(char_to_scancodes("|", "uk"), (SCANCODE_LSHIFT, 0x60))

        # DE layout (TOS/EmuTOS keyb_de.h: QWERTZ + Alt/Alt+Shift)
        self.assertEqual(char_to_scancodes("z", "de"), (0x15,))
        self.assertEqual(char_to_scancodes("y", "de"), (0x2C,))
        self.assertEqual(char_to_scancodes("ß", "de"), (0x0C,))
        self.assertEqual(char_to_scancodes("§", "de"), (SCANCODE_LSHIFT, 0x04))
        self.assertEqual(char_to_scancodes("ü", "de"), (0x1A,))
        self.assertEqual(char_to_scancodes("ö", "de"), (0x27,))
        self.assertEqual(char_to_scancodes("ä", "de"), (0x28,))
        self.assertEqual(char_to_scancodes("+", "de"), (0x1B,))
        self.assertEqual(char_to_scancodes("*", "de"), (SCANCODE_LSHIFT, 0x1B))
        self.assertEqual(char_to_scancodes("#", "de"), (0x29,))
        self.assertEqual(char_to_scancodes("^", "de"), (SCANCODE_LSHIFT, 0x29))
        self.assertEqual(char_to_scancodes("~", "de"), (0x2B,))
        self.assertEqual(char_to_scancodes("|", "de"), (SCANCODE_LSHIFT, 0x2B))
        self.assertEqual(char_to_scancodes("<", "de"), (0x60,))
        self.assertEqual(char_to_scancodes(">", "de"), (SCANCODE_LSHIFT, 0x60))
        self.assertEqual(char_to_scancodes("@", "de"), (SCANCODE_ALT, 0x1A))
        self.assertEqual(char_to_scancodes("[", "de"), (SCANCODE_ALT, 0x27))
        self.assertEqual(char_to_scancodes("]", "de"), (SCANCODE_ALT, 0x28))
        self.assertEqual(char_to_scancodes("\\", "de"), (SCANCODE_ALT, SCANCODE_LSHIFT, 0x1A))
        self.assertEqual(char_to_scancodes("{", "de"), (SCANCODE_ALT, SCANCODE_LSHIFT, 0x27))
        self.assertEqual(char_to_scancodes("}", "de"), (SCANCODE_ALT, SCANCODE_LSHIFT, 0x28))

    def test_encode_text_collapses_crlf_and_handles_controls(self):
        events = encode_text("a\r\nb\nc\td\be\x1b", layout="us")
        self.assertEqual(events, [
            (0x1E,),
            (SCANCODE_RETURN,),
            (0x30,),
            (SCANCODE_RETURN,),
            (0x2E,),
            (SCANCODE_TAB,),
            (0x20,),
            (SCANCODE_BACKSPACE,),
            (0x12,),
            (SCANCODE_ESCAPE,),
        ])

    def test_parse_key_named_keys_and_chords(self):
        self.assertEqual(lookup_named_key("Return"), SCANCODE_RETURN)
        self.assertEqual(parse_key("Escape"), (SCANCODE_ESCAPE,))
        self.assertEqual(parse_key("F1"), (0x3B,))
        self.assertEqual(parse_key("f10"), (0x44,))
        self.assertEqual(parse_key("Up"), (0x48,))
        self.assertEqual(parse_key("Down"), (0x50,))
        self.assertEqual(parse_key("Left"), (0x4B,))
        self.assertEqual(parse_key("Right"), (0x4D,))
        self.assertEqual(parse_key("Undo"), (0x61,))
        self.assertEqual(parse_key("Help"), (0x62,))
        self.assertEqual(parse_key("Ctrl+C"), (SCANCODE_CTRL, 0x2E))
        self.assertEqual(parse_key("Alt+F4"), (SCANCODE_ALT, 0x3E))
        self.assertEqual(parse_key("Alt+Shift+A"), (SCANCODE_ALT, SCANCODE_LSHIFT, 0x1E))
        self.assertEqual(parse_key("+"), (SCANCODE_LSHIFT, 0x0D))
        self.assertEqual(parse_key("Ctrl++", layout="de"), (SCANCODE_CTRL, 0x1B))

    def test_invalid_layout_key_and_character_raise_value_error(self):
        with self.assertRaises(ValueError):
            encode_text("abc", layout="fr")
        with self.assertRaises(ValueError):
            encode_text("hello €", layout="us")
        with self.assertRaises(ValueError):
            parse_key("NoSuchKey")
        with self.assertRaises(ValueError):
            parse_key("Meta+A")

    def test_type_text_replays_press_chord_and_gaps(self):
        target = FakeKeyTarget()
        obs = type_text(target, "aB\n", layout="us", key_frames=2, gap_frames=1)
        self.assertEqual(obs.frame, 8)
        self.assertEqual(target.events, [
            ("press", 0x1E, 2),
            ("gap", 1),
            ("chord", (SCANCODE_LSHIFT, 0x30), 2),
            ("gap", 1),
            ("press", SCANCODE_RETURN, 2),
        ])

        empty_target = FakeKeyTarget()
        type_text(empty_target, "", layout="us")
        self.assertEqual(empty_target.events, [("observe",)])


if __name__ == "__main__":
    unittest.main()
