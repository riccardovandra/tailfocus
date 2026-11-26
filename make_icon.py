"""Draw the TailFocus icon (focus target on green) as PNGs, stdlib only."""

import math
import struct
import zlib
from pathlib import Path

TOP = (52, 120, 88)  # gradient top
BOTTOM = (28, 70, 51)  # gradient bottom
WHITE = (250, 250, 245)


def clamp(x: float) -> float:
    return max(0.0, min(1.0, x))


def pixel(x: float, y: float, size: int) -> tuple[int, int, int]:
    t = y / size
    bg = [TOP[i] + (BOTTOM[i] - TOP[i]) * t for i in range(3)]
    c = size / 2
    d = math.hypot(x - c, y - c)
    px = 1.0  # anti-alias width in pixels
    ring_r, ring_w, dot_r = size * 0.30, size * 0.065, size * 0.105
    ring = clamp((ring_w / 2 - abs(d - ring_r)) / px + 0.5)
    dot = clamp((dot_r - d) / px + 0.5)
    a = max(ring, dot)
    return tuple(round(bg[i] * (1 - a) + WHITE[i] * a) for i in range(3))


def write_png(path: Path, size: int) -> None:
    rows = bytearray()
    for y in range(size):
        rows.append(0)  # filter: none
        for x in range(size):
            rows.extend(pixel(x + 0.5, y + 0.5, size))

    def chunk(tag: bytes, data: bytes) -> bytes:
        return struct.pack("!I", len(data)) + tag + data + struct.pack("!I", zlib.crc32(tag + data))

    png = (b"\x89PNG\r\n\x1a\n"
           + chunk(b"IHDR", struct.pack("!IIBBBBB", size, size, 8, 2, 0, 0, 0))
           + chunk(b"IDAT", zlib.compress(bytes(rows), 9))
           + chunk(b"IEND", b""))
    path.write_bytes(png)


if __name__ == "__main__":
    out = Path(__file__).parent / "static"
    for name, size in (("apple-touch-icon.png", 180), ("icon-192.png", 192), ("icon-512.png", 512)):
        write_png(out / name, size)
        print("wrote", name)
