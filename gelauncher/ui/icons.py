"""高 DPI 抗锯齿矢量图标渲染（纯标准库生成 RGBA PNG → tk.PhotoImage，零三方依赖）。

Windows 下 Tk Canvas 原生 create_oval / create_polygon 走无抗锯齿 GDI，
在圆环和折角上容易发锯齿。本模块用解析 SDF（有向距离场）按当前 DPI
的物理像素生成带 8-bit 透明通道的 RGBA PNG，实现与系统字体图标同级的平滑度。
"""

from __future__ import annotations

import math
import struct
import tkinter as tk
import zlib

_CACHE: dict[tuple, tk.PhotoImage] = {}


def _root_key(master: tk.Misc | None) -> tuple[int, tk.Misc | None]:
    if master is None:
        return 0, None
    try:
        root = master.winfo_toplevel()
        return id(root), root
    except Exception:  # noqa: BLE001
        return id(master), master


def _parse_hex(hex_color: str) -> tuple[int, int, int]:
    value = str(hex_color).strip().lstrip("#")
    if len(value) == 3:
        value = "".join(ch * 2 for ch in value)
    if len(value) != 6:
        return 180, 180, 180
    try:
        return int(value[0:2], 16), int(value[2:4], 16), int(value[4:6], 16)
    except ValueError:
        return 180, 180, 180


def _encode_rgba_png(width: int, height: int, rows: list[bytearray]) -> bytes:
    def chunk(tag: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(tag + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", crc)

    raw = b"".join(b"\x00" + bytes(row) for row in rows)
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", ihdr)
        + chunk(b"IDAT", zlib.compress(raw, 1))
        + chunk(b"IEND", b"")
    )


def _dist_segment(
    px: float, py: float, ax: float, ay: float, bx: float, by: float
) -> float:
    dx = bx - ax
    dy = by - ay
    denom = dx * dx + dy * dy
    if denom <= 1e-9:
        return math.hypot(px - ax, py - ay)
    t = ((px - ax) * dx + (py - ay) * dy) / denom
    if t < 0.0:
        t = 0.0
    elif t > 1.0:
        t = 1.0
    return math.hypot(px - (ax + t * dx), py - (ay + t * dy))


def chevron_down(master: tk.Misc | None, size_px: int, color_hex: str) -> tk.PhotoImage:
    """生成抗锯齿向下折角 v 图标（RGBA 透明底）。"""
    size = max(int(round(size_px)), 12)
    rkey, root = _root_key(master)
    key = ("chevron", rkey, size, color_hex.lower())
    cached = _CACHE.get(key)
    if cached is not None:
        return cached

    red, green, blue = _parse_hex(color_hex)
    cx = size / 2.0
    cy = size / 2.0
    span_x = size * 0.31
    span_y = size * 0.16
    half_stroke = max(size * 0.062, 0.8)

    ax, ay = cx - span_x, cy - span_y
    bx, by = cx, cy + span_y
    cx2, cy2 = cx + span_x, cy - span_y

    rows: list[bytearray] = []
    for y in range(size):
        py = y + 0.5
        row = bytearray(size * 4)
        offset = 0
        for x in range(size):
            px = x + 0.5
            d1 = _dist_segment(px, py, ax, ay, bx, by)
            d2 = _dist_segment(px, py, bx, by, cx2, cy2)
            dist = d1 if d1 < d2 else d2
            cov = 0.5 - (dist - half_stroke)
            if cov > 0.0:
                alpha = 255 if cov >= 1.0 else int(cov * 255.0 + 0.5)
                row[offset] = red
                row[offset + 1] = green
                row[offset + 2] = blue
                row[offset + 3] = alpha
            offset += 4
        rows.append(row)

    img = tk.PhotoImage(master=root, data=_encode_rgba_png(size, size, rows))
    _CACHE[key] = img
    return img


def radio_icon(
    master: tk.Misc | None,
    diameter_px: int,
    *,
    selected: bool,
    color_hex: str,
) -> tk.PhotoImage:
    """生成抗锯齿单选圆图标（未选中为空心环，选中为外环 + 实心圆点）。"""
    diameter = max(int(round(diameter_px)), 12)
    rkey, root = _root_key(master)
    key = ("radio", rkey, diameter, bool(selected), color_hex.lower())
    cached = _CACHE.get(key)
    if cached is not None:
        return cached

    red, green, blue = _parse_hex(color_hex)
    pad = 2
    dim = diameter + pad * 2
    cx = dim / 2.0
    cy = dim / 2.0
    radius = diameter / 2.0
    stroke = max(diameter * (0.135 if selected else 0.115), 1.4)
    ring_mid = radius - stroke / 2.0
    half_stroke = stroke / 2.0
    dot_radius = radius * 0.48

    rows: list[bytearray] = []
    for y in range(dim):
        py = y + 0.5
        dy = py - cy
        row = bytearray(dim * 4)
        offset = 0
        for x in range(dim):
            px = x + 0.5
            dist = math.hypot(px - cx, dy)
            d = abs(dist - ring_mid) - half_stroke
            if selected:
                d_dot = dist - dot_radius
                if d_dot < d:
                    d = d_dot
            cov = 0.5 - d
            if cov > 0.0:
                alpha = 255 if cov >= 1.0 else int(cov * 255.0 + 0.5)
                row[offset] = red
                row[offset + 1] = green
                row[offset + 2] = blue
                row[offset + 3] = alpha
            offset += 4
        rows.append(row)

    img = tk.PhotoImage(master=root, data=_encode_rgba_png(dim, dim, rows))
    _CACHE[key] = img
    return img
