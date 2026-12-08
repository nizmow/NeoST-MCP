"""PPM parsing, screenshot comparison, and pure-stdlib PNG encoding."""

from __future__ import annotations

from pathlib import Path
import os
import struct
import zlib

Box = tuple[int, int, int, int]

_PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"

# 5x7 bitmap font for ASCII digits '0'-'9' (MSB on left, 7 rows each).
_DIGIT_FONT_5X7: dict[str, tuple[int, ...]] = {
    "0": (0x0E, 0x11, 0x13, 0x15, 0x19, 0x11, 0x0E),
    "1": (0x04, 0x0C, 0x04, 0x04, 0x04, 0x04, 0x0E),
    "2": (0x0E, 0x11, 0x01, 0x06, 0x08, 0x10, 0x1F),
    "3": (0x0E, 0x11, 0x01, 0x06, 0x01, 0x11, 0x0E),
    "4": (0x02, 0x06, 0x0A, 0x12, 0x1F, 0x02, 0x02),
    "5": (0x1F, 0x10, 0x1E, 0x01, 0x01, 0x11, 0x0E),
    "6": (0x0E, 0x10, 0x1E, 0x11, 0x11, 0x11, 0x0E),
    "7": (0x1F, 0x01, 0x02, 0x04, 0x08, 0x08, 0x08),
    "8": (0x0E, 0x11, 0x11, 0x0E, 0x11, 0x11, 0x0E),
    "9": (0x0E, 0x11, 0x11, 0x0F, 0x01, 0x02, 0x0C),
}
_FONT_W = 5
_FONT_H = 7
_MIN_GRID_STEP = 8
_MAX_GRID_STEP = 4096


def _parse_ppm_header(data: bytes, ppm_path: Path) -> tuple[int, int, int]:
    """Parse a binary P6 PPM header and return ``(width, height, pixel_offset)``."""
    position = 0
    length = len(data)

    def token() -> bytes:
        nonlocal position
        while True:
            while position < length and data[position] in b" \t\r\n":
                position += 1
            if position < length and data[position] == ord("#"):
                while position < length and data[position] not in b"\r\n":
                    position += 1
                continue
            break
        start = position
        while position < length and data[position] not in b" \t\r\n#":
            position += 1
        return data[start:position]

    try:
        magic = token()
        width = int(token())
        height = int(token())
        maximum = int(token())
    except ValueError as error:
        raise RuntimeError(f"unsupported NeoST screenshot format: {ppm_path}") from error

    if magic != b"P6" or maximum != 255 or width <= 0 or height <= 0:
        raise RuntimeError(f"unsupported NeoST screenshot format: {ppm_path}")

    # P6 specifies a single whitespace separator between maxval and raw pixels.
    if data[position:position + 2] == b"\r\n":
        position += 2
    elif position < length and data[position] in b" \t\r\n":
        position += 1
    else:
        raise RuntimeError(f"unsupported NeoST screenshot format: {ppm_path}")

    return width, height, position


def read_ppm_dimensions(path: Path | str) -> tuple[int, int]:
    """Read only the header of a binary P6 PPM and return ``(width, height)``."""
    ppm_path = Path(path)
    buf = bytearray()
    with ppm_path.open("rb") as handle:
        chunk_size = 512
        while True:
            chunk = handle.read(chunk_size)
            buf.extend(chunk)
            try:
                width, height, _ = _parse_ppm_header(bytes(buf), ppm_path)
                return width, height
            except RuntimeError:
                if not chunk or len(buf) >= 65536:
                    raise
                chunk_size = 4096


def read_ppm(path: Path | str) -> tuple[int, int, bytes]:
    """Read a binary P6 PPM and return width, height, and RGB bytes."""
    ppm_path = Path(path)
    data = ppm_path.read_bytes()
    width, height, position = _parse_ppm_header(data, ppm_path)
    pixels = data[position:]
    if len(pixels) != width * height * 3:
        raise RuntimeError(f"truncated NeoST screenshot: {ppm_path}")
    return width, height, pixels


def _png_chunk(chunk_type: bytes, data: bytes) -> bytes:
    crc = zlib.crc32(chunk_type)
    crc = zlib.crc32(data, crc) & 0xFFFFFFFF
    return struct.pack("!I", len(data)) + chunk_type + data + struct.pack("!I", crc)


def encode_png(width: int, height: int, rgb: bytes, *,
               compress_level: int = 6) -> bytes:
    """Encode raw 8-bit RGB bytes into a PNG byte string using only stdlib."""
    if (isinstance(width, bool) or isinstance(height, bool) or
            not isinstance(width, int) or not isinstance(height, int) or
            width <= 0 or height <= 0):
        raise ValueError("width and height must be positive integers")
    row_stride = width * 3
    if len(rgb) != height * row_stride:
        raise ValueError(
            f"RGB buffer size {len(rgb)} does not match {width}x{height}x3"
        )

    ihdr = struct.pack("!IIBBBBB", width, height, 8, 2, 0, 0, 0)

    view = memoryview(rgb)
    dst_stride = row_stride + 1
    raw = bytearray(height * dst_stride)
    for y in range(height):
        dst = y * dst_stride
        raw[dst] = 0  # Filter type 0 (None)
        src = y * row_stride
        raw[dst + 1:dst + dst_stride] = view[src:src + row_stride]

    compressed = zlib.compress(raw, level=compress_level)
    return (
        _PNG_SIGNATURE
        + _png_chunk(b"IHDR", ihdr)
        + _png_chunk(b"IDAT", compressed)
        + _png_chunk(b"IEND", b"")
    )


def ppm_to_png_bytes(path: Path | str, *,
                     compress_level: int = 6) -> tuple[int, int, bytes]:
    """Read a P6 PPM file and return ``(width, height, png_bytes)``."""
    width, height, rgb = read_ppm(path)
    return width, height, encode_png(width, height, rgb, compress_level=compress_level)


def ppm_to_png(ppm_path: Path | str, png_path: Path | str | None = None, *,
               compress_level: int = 6) -> Path:
    """Convert a P6 PPM file on disk to PNG and return the PNG path."""
    source = Path(ppm_path)
    destination = Path(png_path) if png_path is not None else source.with_suffix(".png")
    _, _, png_bytes = ppm_to_png_bytes(source, compress_level=compress_level)
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_bytes(png_bytes)
    return destination


def validate_grid_step(step: int) -> int:
    """Validate a coordinate-grid spacing in pixels."""
    if (isinstance(step, bool) or not isinstance(step, int) or
            not _MIN_GRID_STEP <= step <= _MAX_GRID_STEP):
        raise ValueError(
            f"grid_step must be an integer between {_MIN_GRID_STEP} and {_MAX_GRID_STEP}"
        )
    return step


def _blend_pixel(
    buf: bytearray,
    offset: int,
    r: int,
    g: int,
    b: int,
    alpha_num: int,
    alpha_den: int,
) -> None:
    inv = alpha_den - alpha_num
    buf[offset] = (buf[offset] * inv + r * alpha_num) // alpha_den
    buf[offset + 1] = (buf[offset + 1] * inv + g * alpha_num) // alpha_den
    buf[offset + 2] = (buf[offset + 2] * inv + b * alpha_num) // alpha_den


def _draw_label_pill(
    buf: bytearray,
    width: int,
    height: int,
    x: int,
    y: int,
    text: str,
) -> int:
    """Draw a high-contrast dark pill with 5x7 digit label at ``(x, y)``.

    Returns the pill's right edge ``x + pill_w`` if drawn, or ``-1`` if it does
    not fit inside ``(width, height)``.
    """
    text_w = len(text) * _FONT_W + max(0, len(text) - 1)
    pill_w = text_w + 2
    pill_h = _FONT_H + 2
    if x < 0 or y < 0 or x + pill_w > width or y + pill_h > height:
        return -1

    row_stride = width * 3
    for py in range(y, y + pill_h):
        row_base = py * row_stride
        for px in range(x, x + pill_w):
            _blend_pixel(buf, row_base + px * 3, 20, 20, 20, 82, 100)

    cursor_x = x + 1
    text_y = y + 1
    for ch in text:
        glyph = _DIGIT_FONT_5X7.get(ch)
        if glyph is None:
            cursor_x += _FONT_W + 1
            continue
        for row_idx, bits in enumerate(glyph):
            row_base = (text_y + row_idx) * row_stride
            for col_idx in range(_FONT_W):
                if bits & (1 << (_FONT_W - 1 - col_idx)):
                    off = row_base + (cursor_x + col_idx) * 3
                    buf[off] = 255
                    buf[off + 1] = 240
                    buf[off + 2] = 96
        cursor_x += _FONT_W + 1
    return x + pill_w


def overlay_coordinate_grid(
    width: int,
    height: int,
    rgb: bytes,
    *,
    step: int = 50,
) -> bytes:
    """Return a new RGB buffer with subtle coordinate grid lines and axis tick labels.

    The input ``rgb`` bytes are never modified.
    """
    if (isinstance(width, bool) or isinstance(height, bool) or
            not isinstance(width, int) or not isinstance(height, int) or
            width <= 0 or height <= 0):
        raise ValueError("width and height must be positive integers")
    validate_grid_step(step)
    row_stride = width * 3
    if len(rgb) != height * row_stride:
        raise ValueError(
            f"RGB buffer size {len(rgb)} does not match {width}x{height}x3"
        )

    buf = bytearray(rgb)
    # 1. Vertical lines every `step` px (subtle crimson alpha blend).
    for gx in range(0, width, step):
        col_off = gx * 3
        for y in range(height):
            _blend_pixel(buf, y * row_stride + col_off, 220, 40, 40, 35, 100)

    # 2. Horizontal lines every `step` px; intersections blend a second time
    #    for slightly crisper crosshair visibility.
    for gy in range(0, height, step):
        row_base = gy * row_stride
        for x in range(width):
            _blend_pixel(buf, row_base + x * 3, 220, 40, 40, 35, 100)

    # 3. Axis tick labels along top (X) and left (Y) edges, skipping overlaps.
    origin_right = _draw_label_pill(buf, width, height, 2, 2, "0")
    last_x_end = origin_right if origin_right >= 0 else 0
    last_y_end = 2 + _FONT_H + 2 if origin_right >= 0 else 0

    for gx in range(step, width, step):
        lx = gx + 2
        if lx <= last_x_end + 1:
            continue
        right = _draw_label_pill(buf, width, height, lx, 2, str(gx))
        if right >= 0:
            last_x_end = right

    for gy in range(step, height, step):
        ly = gy + 2
        if ly <= last_y_end + 1:
            continue
        if _draw_label_pill(buf, width, height, 2, ly, str(gy)) >= 0:
            last_y_end = ly + _FONT_H + 2

    return bytes(buf)


def ppm_to_grid_png_bytes(
    path: Path | str,
    *,
    step: int = 50,
    compress_level: int = 6,
) -> tuple[int, int, bytes]:
    """Read a P6 PPM file and return ``(width, height, annotated_png_bytes)``."""
    validate_grid_step(step)
    width, height, rgb = read_ppm(path)
    annotated = overlay_coordinate_grid(width, height, rgb, step=step)
    return width, height, encode_png(width, height, annotated, compress_level=compress_level)


def _same_file_target(source: Path, destination: Path) -> bool:
    if destination.resolve() == source.resolve():
        return True
    if destination.exists() and source.exists():
        try:
            return os.path.samefile(source, destination)
        except OSError:
            return False
    return False


def ppm_to_grid_png(
    ppm_path: Path | str,
    png_path: Path | str | None = None,
    *,
    step: int = 50,
    compress_level: int = 6,
) -> Path:
    """Render a coordinate-grid PNG from a P6 PPM without modifying the PPM."""
    source = Path(ppm_path)
    destination = (
        Path(png_path)
        if png_path is not None
        else source.with_name(f"{source.stem}.grid.png")
    )
    if _same_file_target(source, destination):
        raise ValueError(
            f"destination PNG path must not refer to the source PPM: {destination}"
        )
    _, _, png_bytes = ppm_to_grid_png_bytes(
        source, step=step, compress_level=compress_level
    )
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_bytes(png_bytes)
    return destination


def diff_rgb_stats(
    width: int,
    height: int,
    first_pixels: bytes,
    second_pixels: bytes,
    *,
    region: Box | None = None,
) -> tuple[int, Box | None]:
    """Count differing pixels and return their inclusive bounding box for in-memory RGB buffers."""
    left, top, right, bottom = region or (0, 0, width, height)
    left = max(0, left)
    top = max(0, top)
    right = min(width, right)
    bottom = min(height, bottom)

    count = 0
    minimum_x = width
    minimum_y = height
    maximum_x = -1
    maximum_y = -1
    for y in range(top, bottom):
        row = y * width
        for x in range(left, right):
            offset = (row + x) * 3
            if first_pixels[offset:offset + 3] != second_pixels[offset:offset + 3]:
                count += 1
                minimum_x = min(minimum_x, x)
                minimum_y = min(minimum_y, y)
                maximum_x = max(maximum_x, x)
                maximum_y = max(maximum_y, y)
    if not count:
        return 0, None
    return count, (minimum_x, minimum_y, maximum_x, maximum_y)


def diff_stats(first: Path | str, second: Path | str, *,
               region: Box | None = None) -> tuple[int, Box | None]:
    """Count differing pixels and return their inclusive bounding box."""
    first_width, first_height, first_pixels = read_ppm(first)
    second_width, second_height, second_pixels = read_ppm(second)
    if (first_width, first_height) != (second_width, second_height):
        raise RuntimeError(f"screenshot sizes differ: {first} and {second}")
    return diff_rgb_stats(
        first_width, first_height, first_pixels, second_pixels, region=region
    )


def bbox_inside(bbox: Box, region: Box) -> bool:
    """Return whether an inclusive box lies within a half-open region."""
    left, top, right, bottom = region
    return (left <= bbox[0] <= bbox[2] < right and
            top <= bbox[1] <= bbox[3] < bottom)
