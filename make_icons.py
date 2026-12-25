#!/usr/bin/env python3
"""生成 FPK 所需的 PNG 图标（仅用标准库）"""
import os
import struct
import zlib

ROOT = os.path.dirname(os.path.abspath(__file__))


def pixel(x, y, s):
    # 圆角矩形底板
    r = s * 0.22
    cx = min(max(x, r), s - r)
    cy = min(max(y, r), s - r)
    if (x - cx) ** 2 + (y - cy) ** 2 > r * r:
        return (0, 0, 0, 0)
    # 白色上传箭头（竖杆 + 三角 + 底托）
    if 0.44 * s <= x <= 0.56 * s and 0.38 * s <= y <= 0.70 * s:
        return (255, 255, 255, 255)
    if 0.22 * s <= y <= 0.46 * s and abs(x - 0.5 * s) <= (0.46 * s - y) * 0.95:
        return (255, 255, 255, 255)
    if 0.70 * s <= y <= 0.78 * s and 0.28 * s <= x <= 0.72 * s:
        return (255, 255, 255, 255)
    return (37, 99, 235, 255)


def make_png(path, size):
    rows = []
    for y in range(size):
        row = bytearray([0])
        for x in range(size):
            row += bytes(pixel(x, y, size))
        rows.append(bytes(row))
    raw = b"".join(rows)

    def chunk(tag, data):
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)

    ihdr = struct.pack(">IIBBBBB", size, size, 8, 6, 0, 0, 0)
    png = b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IDAT", zlib.compress(raw, 9)) + chunk(b"IEND", b"")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as f:
        f.write(png)
    print("wrote", path, size, "x", size)


if __name__ == "__main__":
    make_png(os.path.join(ROOT, "ICON.PNG"), 64)
    make_png(os.path.join(ROOT, "ICON_256.PNG"), 256)
    make_png(os.path.join(ROOT, "app", "ui", "images", "icon_64.png"), 64)
    make_png(os.path.join(ROOT, "app", "ui", "images", "icon_256.png"), 256)
