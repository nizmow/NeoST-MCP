"""PPM parsing, screenshot comparison, and pure-stdlib PNG encoding."""

from __future__ import annotations

from pathlib import Path
import struct
import zlib

Box = tuple[int, int, int, int]

_PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"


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


def diff_stats(first: Path | str, second: Path | str, *,
               region: Box | None = None) -> tuple[int, Box | None]:
    """Count differing pixels and return their inclusive bounding box."""
    first_width, first_height, first_pixels = read_ppm(first)
    second_width, second_height, second_pixels = read_ppm(second)
    if (first_width, first_height) != (second_width, second_height):
        raise RuntimeError(f"screenshot sizes differ: {first} and {second}")

    left, top, right, bottom = region or (0, 0, first_width, first_height)
    left = max(0, left)
    top = max(0, top)
    right = min(first_width, right)
    bottom = min(first_height, bottom)

    count = 0
    minimum_x = first_width
    minimum_y = first_height
    maximum_x = -1
    maximum_y = -1
    for y in range(top, bottom):
        row = y * first_width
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


def bbox_inside(bbox: Box, region: Box) -> bool:
    """Return whether an inclusive box lies within a half-open region."""
    left, top, right, bottom = region
    return (left <= bbox[0] <= bbox[2] < right and
            top <= bbox[1] <= bbox[3] < bottom)
