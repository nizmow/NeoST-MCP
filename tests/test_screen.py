"""Regression checks for PPM parsing, diffing, and stdlib PNG encoding."""

from __future__ import annotations

import os
from pathlib import Path
import struct
import tempfile
import unittest
import zlib

from neost_mcp.core.screen import (
    bbox_inside,
    diff_stats,
    encode_png,
    overlay_coordinate_grid,
    ppm_to_grid_png,
    ppm_to_grid_png_bytes,
    ppm_to_png,
    ppm_to_png_bytes,
    read_ppm,
    read_ppm_dimensions,
    validate_grid_step,
)


def write_ppm(path: Path, pixels: bytes, width: int = 2, height: int = 2) -> None:
    path.write_bytes(b"P6\n%d %d\n255\n" % (width, height) + pixels)


def decode_unfiltered_rgb_png(png: bytes) -> tuple[int, int, bytes]:
    """Minimal PNG decoder/validator for verifying our stdlib encoder."""
    assert png[:8] == b"\x89PNG\r\n\x1a\n"
    pos = 8
    chunks: list[tuple[bytes, bytes]] = []
    while pos < len(png):
        length = struct.unpack("!I", png[pos:pos + 4])[0]
        chunk_type = png[pos + 4:pos + 8]
        data = png[pos + 8:pos + 8 + length]
        crc = struct.unpack("!I", png[pos + 8 + length:pos + 12 + length])[0]
        expected_crc = zlib.crc32(data, zlib.crc32(chunk_type)) & 0xFFFFFFFF
        assert crc == expected_crc, f"CRC mismatch in {chunk_type!r}"
        chunks.append((chunk_type, data))
        pos += 12 + length
    assert pos == len(png)
    assert chunks[0][0] == b"IHDR"
    assert chunks[-1] == (b"IEND", b"")

    width, height, depth, color_type, compression, filt, interlace = struct.unpack(
        "!IIBBBBB", chunks[0][1]
    )
    assert (depth, color_type, compression, filt, interlace) == (8, 2, 0, 0, 0)
    idat = b"".join(data for ctype, data in chunks if ctype == b"IDAT")
    raw = zlib.decompress(idat)
    stride = width * 3
    assert len(raw) == height * (stride + 1)
    rgb = bytearray()
    for y in range(height):
        row_start = y * (stride + 1)
        assert raw[row_start] == 0
        rgb.extend(raw[row_start + 1:row_start + 1 + stride])
    return width, height, bytes(rgb)


class ScreenTests(unittest.TestCase):
    def test_read_ppm_returns_rgb_payload(self):
        with tempfile.TemporaryDirectory() as directory:
            image = Path(directory) / "frame.ppm"
            pixels = bytes(range(12))
            write_ppm(image, pixels)
            width, height, payload = read_ppm(image)
            self.assertEqual((width, height), (2, 2))
            self.assertEqual(payload, pixels)

    def test_read_ppm_preserves_leading_whitespace_pixel_bytes(self):
        with tempfile.TemporaryDirectory() as directory:
            image = Path(directory) / "ws-pixel.ppm"
            # First pixel starts with 0x20 (space) and 0x0A (newline).
            pixels = b"\x20\x0a\x09\xff\x00\x00"
            write_ppm(image, pixels, width=2, height=1)
            width, height, payload = read_ppm(image)
            self.assertEqual((width, height), (2, 1))
            self.assertEqual(payload, pixels)

    def test_diff_stats_reports_the_changed_pixel(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            first = root / "first.ppm"
            second = root / "second.ppm"
            write_ppm(first, b"\x00\x00\x00\xff\x00\x00"
                             b"\x00\xff\x00\xff\xff\xff")
            write_ppm(second, b"\x00\x00\x00\x00\x00\xff"
                              b"\x00\xff\x00\xff\xff\xff")
            count, bbox = diff_stats(first, second)
            self.assertEqual(count, 1)
            self.assertEqual(bbox, (1, 0, 1, 0))
            self.assertTrue(bbox_inside(bbox, (0, 0, 2, 2)))
            self.assertFalse(bbox_inside(bbox, (0, 0, 1, 2)))
            self.assertEqual(diff_stats(first, second, region=(0, 0, 1, 2))[0], 0)

    def test_truncated_payload_is_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            image = Path(directory) / "bad.ppm"
            write_ppm(image, b"\x00\x00\x00")
            with self.assertRaisesRegex(RuntimeError, "truncated"):
                read_ppm(image)

    def test_encode_png_roundtrips_rgb_and_validates_chunks(self):
        pixels = bytes([
            255, 0, 0, 0, 255, 0, 0, 0, 255,
            10, 20, 30, 40, 50, 60, 255, 255, 255,
        ])
        png = encode_png(3, 2, pixels)
        width, height, decoded = decode_unfiltered_rgb_png(png)
        self.assertEqual((width, height), (3, 2))
        self.assertEqual(decoded, pixels)

    def test_ppm_to_png_writes_valid_png_file(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            ppm = root / "shot.ppm"
            pixels = b"\x00\x11\x22\x33\x44\x55\x66\x77\x88\x99\xaa\xbb"
            write_ppm(ppm, pixels, width=2, height=2)

            width, height, png_bytes = ppm_to_png_bytes(ppm)
            self.assertEqual((width, height), (2, 2))
            self.assertEqual(decode_unfiltered_rgb_png(png_bytes), (2, 2, pixels))

            png_path = ppm_to_png(ppm)
            self.assertEqual(png_path, root / "shot.png")
            self.assertEqual(png_path.read_bytes(), png_bytes)

    def test_encode_png_rejects_invalid_inputs(self):
        with self.assertRaises(ValueError):
            encode_png(0, 2, b"")
        with self.assertRaises(ValueError):
            encode_png(2, 2, b"\x00" * 3)

    def test_read_ppm_dimensions_parses_header_and_comments(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            plain = root / "plain.ppm"
            write_ppm(plain, b"\x00" * (320 * 200 * 3), width=320, height=200)
            self.assertEqual(read_ppm_dimensions(plain), (320, 200))

            commented = root / "commented.ppm"
            long_comment = b"# " + (b"x" * 700) + b"\n"
            commented.write_bytes(
                b"P6\n" + long_comment + b"640 200\n# maxval\n255\n" + b"\x00" * 6
            )
            self.assertEqual(read_ppm_dimensions(commented), (640, 200))

            bad = root / "bad.ppm"
            bad.write_bytes(b"P5\n640 400\n255\n")
            with self.assertRaisesRegex(RuntimeError, "unsupported NeoST screenshot"):
                read_ppm_dimensions(bad)

    def test_overlay_coordinate_grid_draws_lines_labels_and_preserves_input(self):
        width, height = 120, 80
        raw = bytes([255, 255, 255]) * (width * height)
        annotated = overlay_coordinate_grid(width, height, raw, step=50)
        self.assertEqual(len(annotated), len(raw))
        self.assertNotEqual(annotated, raw)

        def pixel(buf: bytes, x: int, y: int) -> tuple[int, int, int]:
            off = (y * width + x) * 3
            return buf[off], buf[off + 1], buf[off + 2]

        # Non-grid interior pixel remains untouched.
        self.assertEqual(pixel(annotated, 75, 75), (255, 255, 255))

        # Single vertical/horizontal grid line pixels are alpha-blended crimson.
        line_px = pixel(annotated, 50, 40)
        self.assertEqual(line_px, pixel(annotated, 30, 50))
        self.assertEqual(line_px, (242, 179, 179))

        # Grid intersection is blended twice for stronger crosshair contrast.
        cross_px = pixel(annotated, 50, 50)
        self.assertLess(cross_px[1], line_px[1])
        self.assertLess(cross_px[2], line_px[2])

        # Axis label pills near (2, 2), (52, 2), and (2, 52) contain bright glyph pixels.
        for bx, by, bw, bh in ((2, 2, 7, 9), (52, 2, 13, 9), (2, 52, 13, 9)):
            region_pixels = {
                pixel(annotated, x, y)
                for y in range(by, by + bh)
                for x in range(bx, bx + bw)
            }
            self.assertIn((255, 240, 96), region_pixels)

    def test_overlay_coordinate_grid_handles_small_images_and_validates_args(self):
        tiny = bytes([0, 0, 0]) * (10 * 10)
        out = overlay_coordinate_grid(10, 10, tiny, step=8)
        self.assertEqual(len(out), len(tiny))

        for bad_step in (0, -10, 7, 5000, True, False, "50"):
            with self.subTest(step=bad_step):
                with self.assertRaises(ValueError):
                    validate_grid_step(bad_step)  # type: ignore[arg-type]
                with self.assertRaises(ValueError):
                    overlay_coordinate_grid(10, 10, tiny, step=bad_step)  # type: ignore[arg-type]

        with self.assertRaises(ValueError):
            overlay_coordinate_grid(0, 10, b"", step=50)
        with self.assertRaises(ValueError):
            overlay_coordinate_grid(10, 10, b"\x00" * 3, step=50)

    def test_ppm_to_grid_png_writes_separate_file_and_preserves_ppm(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            ppm = root / "desktop.ppm"
            pixels = bytes([255, 255, 255]) * (120 * 80)
            write_ppm(ppm, pixels, width=120, height=80)
            original_ppm_bytes = ppm.read_bytes()

            width, height, grid_bytes = ppm_to_grid_png_bytes(ppm, step=50)
            self.assertEqual((width, height), (120, 80))
            decoded_w, decoded_h, decoded_rgb = decode_unfiltered_rgb_png(grid_bytes)
            self.assertEqual((decoded_w, decoded_h), (120, 80))
            self.assertNotEqual(decoded_rgb, pixels)

            grid_path = ppm_to_grid_png(ppm, step=50)
            self.assertEqual(grid_path, root / "desktop.grid.png")
            self.assertEqual(grid_path.read_bytes(), grid_bytes)
            # Source PPM is completely untouched.
            self.assertEqual(ppm.read_bytes(), original_ppm_bytes)

            # Reject destinations that refer to the source PPM (direct, symlink, hardlink).
            with self.assertRaisesRegex(ValueError, "must not refer to the source PPM"):
                ppm_to_grid_png(ppm, ppm, step=50)
            symlink_dest = root / "link.png"
            symlink_dest.symlink_to(ppm)
            with self.assertRaisesRegex(ValueError, "must not refer to the source PPM"):
                ppm_to_grid_png(ppm, symlink_dest, step=50)
            hardlink_dest = root / "hard.png"
            os.link(ppm, hardlink_dest)
            with self.assertRaisesRegex(ValueError, "must not refer to the source PPM"):
                ppm_to_grid_png(ppm, hardlink_dest, step=50)
            self.assertEqual(ppm.read_bytes(), original_ppm_bytes)


if __name__ == "__main__":
    unittest.main()
