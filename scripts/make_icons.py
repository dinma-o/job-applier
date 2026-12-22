#!/usr/bin/env python3
"""Generate the Home Screen icons (a white 'J' on the app's accent colour). Stdlib only, deterministic.

    python3 scripts/make_icons.py        # writes src/job_applier/web/static/icon-{180,192,512}.png
"""

from __future__ import annotations

import math
import struct
import zlib
from pathlib import Path

ACCENT = (0x2F, 0x6F, 0xED)
WHITE = (255, 255, 255)
OUT = Path(__file__).resolve().parent.parent / "src" / "job_applier" / "web" / "static"
SIZES = (180, 192, 512)
SS = 3  # supersampling for smooth edges


def in_j(x: float, y: float) -> bool:
    """Is the point (unit square) inside the letter J?"""
    if 0.50 <= x <= 0.64 and 0.20 <= y <= 0.64:  # stem
        return True
    if 0.34 <= x <= 0.64 and 0.20 <= y <= 0.30:  # top bar
        return True
    if y >= 0.64:  # hook: lower half of a ring
        d = math.hypot(x - 0.43, y - 0.64)
        return 0.07 <= d <= 0.21
    if 0.22 <= x <= 0.36 and 0.56 <= y < 0.64:  # hook end
        return True
    return False


def pixel(px: int, py: int, size: int) -> tuple[int, int, int]:
    hit = 0
    for sy in range(SS):
        for sx in range(SS):
            if in_j((px + (sx + 0.5) / SS) / size, (py + (sy + 0.5) / SS) / size):
                hit += 1
    t = hit / (SS * SS)
    return tuple(round(a + (b - a) * t) for a, b in zip(ACCENT, WHITE))  # type: ignore[return-value]


def png(size: int) -> bytes:
    rows = []
    for y in range(size):
        row = bytearray([0])
        for x in range(size):
            row += bytes(pixel(x, y, size))
        rows.append(bytes(row))

    def chunk(kind: bytes, data: bytes) -> bytes:
        body = kind + data
        return struct.pack(">I", len(data)) + body + struct.pack(">I", zlib.crc32(body) & 0xFFFFFFFF)

    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", size, size, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(b"".join(rows), 9)) + chunk(b"IEND", b""))


def main() -> int:
    OUT.mkdir(parents=True, exist_ok=True)
    for n in SIZES:
        (OUT / f"icon-{n}.png").write_bytes(png(n))
        print(f"wrote icon-{n}.png")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
