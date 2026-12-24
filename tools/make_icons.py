"""Draws the app icons (two lenses: a wide one and a small zoom one).

    python tools/make_icons.py bridge/web desktop

Pure Python (zlib + struct), 4x supersampled, so it needs nothing installed.
"""
import struct
import sys
import zlib
from pathlib import Path

IRON = (0x1C, 0x22, 0x26)
CAL = (0xE9, 0xEE, 0xF0)
LAMP = (0xF2, 0xC1, 0x4E)
GLASS = (0x2E, 0x3A, 0x41)


def png_bytes(size: int, rows: list[bytes]) -> bytes:
    raw = b"".join(b"\x00" + r for r in rows)

    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))

    return (b"\x89PNG\r\n\x1a\n"
            + chunk(b"IHDR", struct.pack(">IIBBBBB", size, size, 8, 6, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw, 9)) + chunk(b"IEND", b""))


def png(path: Path, size: int, rows: list[bytes]) -> None:
    path.write_bytes(png_bytes(size, rows))


def dib_bytes(size: int, rows: list[bytes]) -> bytes:
    """An icon image as a 32-bit DIB (BGRA, bottom-up) with an empty AND mask."""
    header = struct.pack("<IiiHHIIiiII", 40, size, size * 2, 1, 32, 0, 0, 0, 0, 0, 0)
    pixels = b"".join(bytes(b for i in range(0, len(r), 4) for b in (r[i + 2], r[i + 1], r[i], r[i + 3]))
                      for r in reversed(rows))
    mask_row = ((size + 31) // 32) * 4
    return header + pixels + b"\x00" * (mask_row * size)


def ico(path: Path, sizes: list[int]) -> None:
    """A Windows icon: classic DIB images for the small sizes, PNG for 256."""
    images = [(sz, png_bytes(sz, draw(sz, False)) if sz >= 256 else dib_bytes(sz, draw(sz, False))) for sz in sizes]
    out = struct.pack("<HHH", 0, 1, len(images))
    offset = 6 + 16 * len(images)
    for sz, blob in images:
        out += struct.pack("<BBBBHHII", sz % 256, sz % 256, 0, 0, 1, 32, len(blob), offset)
        offset += len(blob)
    path.write_bytes(out + b"".join(blob for _, blob in images))


def draw(size: int, maskable: bool) -> list[bytes]:
    ss = 4
    n = size * ss
    radius = 0 if maskable else 0.22 * n          # maskable: full bleed square
    scale = 0.78 if maskable else 1.0              # keep the art in the safe zone
    cx, cy = n / 2, n / 2

    def at(fx, fy):
        return cx + (fx - 0.5) * n * scale, cy + (fy - 0.5) * n * scale

    big_c, big_r = at(0.40, 0.52), 0.25 * n * scale
    small_c, small_r = at(0.76, 0.30), 0.085 * n * scale
    ring = 0.055 * n * scale

    def color(x, y):
        # rounded square
        if radius:
            dx = max(radius - x, 0, x - (n - radius))
            dy = max(radius - y, 0, y - (n - radius))
            if dx * dx + dy * dy > radius * radius:
                return None
        d_big = ((x - big_c[0]) ** 2 + (y - big_c[1]) ** 2) ** 0.5
        d_small = ((x - small_c[0]) ** 2 + (y - small_c[1]) ** 2) ** 0.5
        if d_small <= small_r:
            return LAMP
        if d_big <= big_r:
            if d_big >= big_r - ring:
                return CAL
            if d_big <= big_r * 0.34:
                return CAL if ((x - big_c[0] + big_r * 0.12) ** 2 + (y - big_c[1] + big_r * 0.12) ** 2) ** 0.5 < big_r * 0.1 else GLASS
            return GLASS
        return IRON

    rows = []
    for py in range(size):
        row = bytearray()
        for px in range(size):
            acc = [0, 0, 0, 0]
            for sy in range(ss):
                for sx in range(ss):
                    c = color(px * ss + sx + 0.5, py * ss + sy + 0.5)
                    if c is not None:
                        acc[0] += c[0]; acc[1] += c[1]; acc[2] += c[2]; acc[3] += 255
            k = ss * ss
            alpha = acc[3] // k
            if alpha:
                row += bytes((acc[0] * 255 // acc[3], acc[1] * 255 // acc[3], acc[2] * 255 // acc[3], alpha))
            else:
                row += b"\x00\x00\x00\x00"
        rows.append(bytes(row))
    return rows


if __name__ == "__main__":
    out = Path(sys.argv[1] if len(sys.argv) > 1 else "bridge/web")
    png(out / "icon-192.png", 192, draw(192, False))
    png(out / "icon-512.png", 512, draw(512, False))
    png(out / "icon-maskable-512.png", 512, draw(512, True))
    print("icones gravados em", out)
    if len(sys.argv) > 2:
        desktop = Path(sys.argv[2])
        ico(desktop / "app.ico", [16, 20, 24, 32, 40, 48, 64, 256])
        print("app.ico gravado em", desktop)
