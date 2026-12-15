"""Generate a crisp multi-resolution osu!-themed .ico (16, 32, 48, 256 px) using stdlib only."""
from __future__ import annotations

import math
import struct
import zlib
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "app" / "assets" / "icon.ico"


def _png_chunk(tag: bytes, data: bytes) -> bytes:
    return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)


def _encode_png(rgba: bytearray, size: int) -> bytes:
    stride = size * 4
    raw = b"".join(b"\x00" + rgba[y * stride:(y + 1) * stride] for y in range(size))
    ihdr = struct.pack(">IIBBBBB", size, size, 8, 6, 0, 0, 0)
    return (b"\x89PNG\r\n\x1a\n"
            + _png_chunk(b"IHDR", ihdr)
            + _png_chunk(b"IDAT", zlib.compress(raw, 9))
            + _png_chunk(b"IEND", b""))


def _encode_bmp_entry(rgba: bytearray, size: int) -> bytes:
    # 32-bit BGRA bottom-up DIB + 1-bit AND mask (all 0s)
    bih = struct.pack("<IIIHHIIIIII", 40, size, size * 2, 1, 32, 0, 0, 0, 0, 0, 0)
    rows = []
    for y in range(size - 1, -1, -1):
        row = bytearray(size * 4)
        for x in range(size):
            i = (y * size + x) * 4
            row[x * 4:x * 4 + 4] = bytes((rgba[i + 2], rgba[i + 1], rgba[i], rgba[i + 3]))
        rows.append(bytes(row))
    and_stride = ((size + 31) // 32) * 4
    and_mask = b"\x00" * (and_stride * size)
    return bih + b"".join(rows) + and_mask


def _blend(dst: list[float], src: tuple[int, int, int], alpha: float):
    a = max(0.0, min(1.0, alpha))
    if a <= 0:
        return
    out_a = a + dst[3] * (1.0 - a)
    if out_a <= 0:
        return
    for c in range(3):
        dst[c] = (src[c] * a + dst[c] * dst[3] * (1.0 - a)) / out_a
    dst[3] = out_a


def render_icon(size: int) -> bytearray:
    buf = bytearray(size * size * 4)
    c = (size - 1) / 2.0
    r_outer = size * 0.46
    r_inner_ring = size * 0.36
    ring_thick = max(1.3, size * 0.055)
    pink = (255, 102, 170)
    pink_dark = (224, 62, 138)
    white = (255, 255, 255)

    for y in range(size):
        for x in range(size):
            dx = x - c
            dy = y - c
            dist = math.hypot(dx, dy)
            px = [0.0, 0.0, 0.0, 0.0]

            # Outer pink disc with subtle vertical gradient
            outer_cov = max(0.0, min(1.0, r_outer + 0.6 - dist))
            if outer_cov > 0:
                t = max(0.0, min(1.0, y / max(1, size - 1)))
                col = (
                    int(pink[0] * (1 - t) + pink_dark[0] * t),
                    int(pink[1] * (1 - t) + pink_dark[1] * t),
                    int(pink[2] * (1 - t) + pink_dark[2] * t),
                )
                _blend(px, col, outer_cov)

            # White inner circle ring
            ring_dist = abs(dist - r_inner_ring)
            ring_cov = max(0.0, min(1.0, (ring_thick * 0.5 + 0.6) - ring_dist))
            if ring_cov > 0:
                _blend(px, white, ring_cov * 0.96)

            # Crisp download arrow inside center
            nx = dx / size
            ny = dy / size
            # Shaft: |nx| <= 0.065, -0.17 <= ny <= 0.06
            shaft_dx = max(0.0, abs(nx) - 0.065) * size
            shaft_dy = max(0.0, max(-0.17 - ny, ny - 0.05)) * size
            shaft_cov = max(0.0, min(1.0, 0.8 - math.hypot(shaft_dx, shaft_dy)))
            # Arrow head: triangle pointing down from ny=0.02 to ny=0.20, half-width 0.17 at ny=0.02
            head_cov = 0.0
            if 0.01 <= ny <= 0.21:
                hw = max(0.0, 0.175 * (0.20 - ny) / 0.18)
                d_edge = (abs(nx) - hw) * size
                d_top = (0.02 - ny) * size
                d_bot = (ny - 0.20) * size
                head_cov = max(0.0, min(1.0, 0.8 - max(d_edge, d_top, d_bot)))

            arrow_cov = max(shaft_cov, head_cov)
            if arrow_cov > 0:
                _blend(px, white, arrow_cov)

            idx = (y * size + x) * 4
            buf[idx] = int(round(px[0]))
            buf[idx + 1] = int(round(px[1]))
            buf[idx + 2] = int(round(px[2]))
            buf[idx + 3] = int(round(px[3] * 255))
    return buf


def build_ico(out: Path):
    sizes = [16, 32, 48, 256]
    entries = []
    for sz in sizes:
        rgba = render_icon(sz)
        payload = _encode_png(rgba, sz) if sz >= 256 else _encode_bmp_entry(rgba, sz)
        entries.append((sz, payload))

    header = struct.pack("<HHH", 0, 1, len(entries))
    offset = 6 + 16 * len(entries)
    dir_bytes = bytearray()
    img_bytes = bytearray()
    for sz, payload in entries:
        w = 0 if sz >= 256 else sz
        h = 0 if sz >= 256 else sz
        dir_bytes += struct.pack("<BBBBHHII", w, h, 0, 0, 1, 32, len(payload), offset)
        img_bytes += payload
        offset += len(payload)

    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_bytes(header + bytes(dir_bytes) + bytes(img_bytes))
    print(f"wrote {out} ({out.stat().st_size} bytes)")


if __name__ == "__main__":
    build_ico(OUT)
