"""Generate ``assets/icon.ico`` (shield + sparkle) in pure Python.

No third-party dependencies: renders each size with supersampled
anti-aliasing and writes a multi-resolution ICO (BMP/DIB entries for small
sizes, PNG entry for 256 px) using only ``struct`` and ``zlib``.

Usage:  python assets/make_icon.py
"""
from __future__ import annotations

import math
import os
import struct
import zlib

SIZES = (16, 20, 24, 32, 40, 48, 64, 96, 128, 256)
ICON_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "icon.ico")

# Palette
TOP = (0x8B, 0x6C, 0xFF)      # violet
BOTTOM = (0x22, 0xB8, 0xF0)   # cyan-blue
EDGE_TOP = (0x4A, 0x32, 0xB8)
EDGE_BOTTOM = (0x10, 0x6E, 0x9E)
WHITE = (0xFF, 0xFF, 0xFF)


def _lerp(a: tuple, b: tuple, t: float) -> tuple:
    return tuple(x + (y - x) * t for x, y in zip(a, b))


def _in_shield(u: float, v: float, inset: float = 0.0) -> bool:
    w = 0.37 - inset
    top = 0.07 + inset
    mid = 0.50
    bottom = 0.95 - inset * 1.7
    dx = u - 0.5
    if abs(dx) > w:
        return False
    # top edge dips slightly toward the centre (classic shield notch)
    top_edge = top + 0.05 * (1.0 - (dx / w) ** 2)
    if v < top_edge or v > bottom:
        return False
    if v <= mid:
        return True
    t = (v - mid) / (bottom - mid)
    hw = w * max(0.0, math.cos(t * math.pi / 2.0)) ** 0.85
    return abs(dx) <= hw


def _in_sparkle(u: float, v: float, cx: float, cy: float, r: float) -> bool:
    dx = abs(u - cx) / r
    dy = abs(v - cy) / r
    if dx > 1.0 or dy > 1.0:
        return False
    return math.sqrt(dx) + math.sqrt(dy) <= 1.0


def render(size: int) -> list[tuple[int, int, int, int]]:
    """Return RGBA pixels (row-major, top-down) for one icon size."""
    ss = 4 if size <= 64 else 2
    sparkles = [(0.5, 0.48, 0.25)]
    if size >= 24:
        sparkles += [(0.665, 0.285, 0.085), (0.345, 0.70, 0.06)]
    edge = 0.035 if size >= 32 else 0.05
    pixels = []
    n = ss * ss
    for y in range(size):
        for x in range(size):
            r = g = b = a = 0.0
            for sy in range(ss):
                v = (y + (sy + 0.5) / ss) / size
                for sx in range(ss):
                    u = (x + (sx + 0.5) / ss) / size
                    if not _in_shield(u, v):
                        continue
                    t = min(1.0, max(0.0, (v - 0.07) / 0.88))
                    if any(_in_sparkle(u, v, cx, cy, rr) for cx, cy, rr in sparkles):
                        col = WHITE
                    elif _in_shield(u, v, edge):
                        col = _lerp(TOP, BOTTOM, t)
                        # soft top-left highlight
                        hl = max(0.0, 0.18 - 0.35 * math.hypot(u - 0.35, v - 0.22))
                        col = _lerp(col, WHITE, hl)
                    else:
                        col = _lerp(EDGE_TOP, EDGE_BOTTOM, t)
                    r += col[0]
                    g += col[1]
                    b += col[2]
                    a += 1.0
            if a:
                pixels.append((round(r / a), round(g / a), round(b / a), round(255 * a / n)))
            else:
                pixels.append((0, 0, 0, 0))
    return pixels


def _png(size: int, pixels: list) -> bytes:
    raw = bytearray()
    for y in range(size):
        raw.append(0)
        for px in pixels[y * size:(y + 1) * size]:
            raw.extend(px)

    def chunk(tag: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)

    ihdr = struct.pack(">IIBBBBB", size, size, 8, 6, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IDAT", zlib.compress(bytes(raw), 9)) + chunk(b"IEND", b"")


def _dib(size: int, pixels: list) -> bytes:
    xor = bytearray()
    mask_row = ((size + 31) // 32) * 4
    mask = bytearray()
    for y in range(size - 1, -1, -1):  # bottom-up
        row = pixels[y * size:(y + 1) * size]
        bits = bytearray(mask_row)
        for x, (r, g, b, a) in enumerate(row):
            xor.extend((b, g, r, a))
            if a == 0:
                bits[x // 8] |= 0x80 >> (x % 8)
        mask.extend(bits)
    header = struct.pack("<IiiHHIIiiII", 40, size, size * 2, 1, 32, 0, len(xor) + len(mask), 0, 0, 0, 0)
    return header + bytes(xor) + bytes(mask)


def build_ico(sizes=SIZES) -> bytes:
    images = []
    for s in sizes:
        px = render(s)
        images.append((s, _png(s, px) if s >= 256 else _dib(s, px)))
    out = bytearray(struct.pack("<HHH", 0, 1, len(images)))
    offset = 6 + 16 * len(images)
    for s, data in images:
        dim = 0 if s >= 256 else s
        out += struct.pack("<BBBBHHII", dim, dim, 0, 0, 1, 32, len(data), offset)
        offset += len(data)
    for _, data in images:
        out += data
    return bytes(out)


def write_icon(path: str = ICON_PATH) -> str:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    data = build_ico()
    tmp = path + ".tmp"
    try:
        with open(tmp, "wb") as f:
            f.write(data)
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)
    return path


def ensure_icon(path: str = ICON_PATH) -> str:
    if not os.path.isfile(path) or os.path.getsize(path) == 0:
        write_icon(path)
    return path


if __name__ == "__main__":
    print("Wrote", write_icon())
