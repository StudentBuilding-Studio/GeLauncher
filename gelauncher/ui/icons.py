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

try:
    import customtkinter as _ctk

    _CTkImageBase = _ctk.CTkImage
except Exception:  # noqa: BLE001 - 无 customtkinter 时仍可渲染普通 PhotoImage
    _CTkImageBase = object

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


# --------------------------------------------------------------------------- #
# 主导航 SDF 矢量图标
# --------------------------------------------------------------------------- #


def _sdf_cube(u: float, v: float, stroke: float) -> float:
    """等轴测线框立方体。"""
    r = 0.78
    dx = r * math.cos(math.radians(30.0))
    dy = r * math.sin(math.radians(30.0))
    top = (0.0, -r)
    tr = (dx, -dy)
    br = (dx, dy)
    bot = (0.0, r)
    bl = (-dx, dy)
    tl = (-dx, -dy)
    cen = (0.0, 0.0)
    edges = (
        (top, tr),
        (tr, br),
        (br, bot),
        (bot, bl),
        (bl, tl),
        (tl, top),
        (tl, cen),
        (tr, cen),
        (cen, bot),
    )
    dist = math.inf
    for (ax, ay), (bx, by) in edges:
        d = _dist_segment(u, v, ax, ay, bx, by)
        if d < dist:
            dist = d
    return dist - stroke


def _sdf_user(u: float, v: float, stroke: float) -> float:
    """用户头像：圆头 + 上半椭圆肩弧。"""
    head = abs(math.hypot(u, v + 0.36) - 0.30) - stroke
    cx, cy = 0.0, 0.70
    rx, ry = 0.66, 0.54
    segments = 28
    points = []
    for index in range(segments + 1):
        angle = math.pi + math.pi * index / segments
        points.append((cx + rx * math.cos(angle), cy + ry * math.sin(angle)))
    shoulder = math.inf
    for index in range(segments):
        ax, ay = points[index]
        bx, by = points[index + 1]
        d = _dist_segment(u, v, ax, ay, bx, by)
        if d < shoulder:
            shoulder = d
    shoulder -= stroke
    return head if head < shoulder else shoulder


def _sdf_gear(u: float, v: float, stroke: float) -> float:
    """齿轮：中心圆环 + 6 齿闭合折线。"""
    r = math.hypot(u, v)
    ring = abs(r - 0.25) - stroke
    n = 6
    r_in = 0.56
    r_out = 0.78
    step = 2.0 * math.pi / n
    a_top = step * 0.16
    a_base = step * 0.27
    start = -math.pi / 2.0
    points = []
    for i in range(n):
        center = start + i * step
        points.append((r_in * math.cos(center - a_base), r_in * math.sin(center - a_base)))
        points.append((r_out * math.cos(center - a_top), r_out * math.sin(center - a_top)))
        points.append((r_out * math.cos(center + a_top), r_out * math.sin(center + a_top)))
        points.append((r_in * math.cos(center + a_base), r_in * math.sin(center + a_base)))
    teeth = math.inf
    total = len(points)
    for index in range(total):
        ax, ay = points[index]
        bx, by = points[(index + 1) % total]
        d = _dist_segment(u, v, ax, ay, bx, by)
        if d < teeth:
            teeth = d
    teeth -= stroke
    return ring if ring < teeth else teeth


_NAV_SDF = {
    "versions": _sdf_cube,
    "accounts": _sdf_user,
    "settings": _sdf_gear,
}


def nav_icon(
    master: tk.Misc | None,
    kind: str,
    size_px: int,
    color_hex: str,
) -> tk.PhotoImage:
    """生成主导航矢量图标（抗锯齿 RGBA 透明底）。"""
    if kind not in _NAV_SDF:
        raise ValueError(f"未知导航图标类型：{kind!r}")
    size = max(int(round(size_px)), 14)
    stroke = 0.095 if size <= 24 else 0.082
    rkey, root = _root_key(master)
    key = ("nav", rkey, kind, size, color_hex.lower())
    cached = _CACHE.get(key)
    if cached is not None:
        return cached

    red, green, blue = _parse_hex(color_hex)
    sdf = _NAV_SDF[kind]
    half = size / 2.0
    rows: list[bytearray] = []
    for y in range(size):
        v = (y + 0.5) / half - 1.0
        row = bytearray(size * 4)
        offset = 0
        for x in range(size):
            u = (x + 0.5) / half - 1.0
            dist_px = sdf(u, v, stroke) * half
            cov = 0.5 - dist_px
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


class VectorCTkImage(_CTkImageBase):
    """轻量 CTkImage 替代品：按需调用 nav_icon 生成深浅色/缩放画布，零 PIL 依赖。"""

    _checked_PIL_import = True

    def __init__(
        self,
        master: tk.Misc | None,
        kind: str,
        *,
        size: int = 18,
        light_color: str,
        dark_color: str,
    ) -> None:
        if kind not in _NAV_SDF:
            raise ValueError(f"未知导航图标类型：{kind!r}")
        self._master = master
        self._kind = kind
        self._size = (size, size)
        self._light_color = light_color
        self._dark_color = dark_color
        self._configure_callback_list: list = []
        self._scaled_cache: dict[tuple, tk.PhotoImage] = {}

    def add_configure_callback(self, callback) -> None:
        self._configure_callback_list.append(callback)

    def remove_configure_callback(self, callback) -> None:
        self._configure_callback_list.remove(callback)

    def configure(self, **kwargs) -> None:
        if "size" in kwargs:
            size = kwargs.pop("size")
            self._size = (size, size) if isinstance(size, int) else size
        if "light_color" in kwargs:
            self._light_color = kwargs.pop("light_color")
        if "dark_color" in kwargs:
            self._dark_color = kwargs.pop("dark_color")
        self._scaled_cache.clear()
        for callback in list(self._configure_callback_list):
            callback()

    def cget(self, attribute_name: str):
        if attribute_name == "size":
            return self._size
        if attribute_name == "light_color":
            return self._light_color
        if attribute_name == "dark_color":
            return self._dark_color
        if attribute_name == "kind":
            return self._kind
        raise AttributeError(attribute_name)

    def _scaled_size(self, widget_scaling: float) -> int:
        return max(int(round(self._size[0] * widget_scaling)), 1)

    def create_scaled_photo_image(
        self, widget_scaling: float, appearance_mode: str
    ) -> tk.PhotoImage:
        pixels = self._scaled_size(widget_scaling)
        color = (
            self._light_color
            if appearance_mode == "light"
            else self._dark_color
        )
        key = (pixels, str(color).lower(), appearance_mode)
        cached = self._scaled_cache.get(key)
        if cached is None:
            cached = nav_icon(self._master, self._kind, pixels, color)
            self._scaled_cache[key] = cached
        return cached


def nav_ctk_image(
    master: tk.Misc | None,
    kind: str,
    *,
    size: int = 18,
    light_color: str,
    dark_color: str,
) -> VectorCTkImage:
    return VectorCTkImage(
        master,
        kind,
        size=size,
        light_color=light_color,
        dark_color=dark_color,
    )


def _sdf_dialog_warning(u: float, v: float) -> float:
    """圆角三角警示感叹号（居中于 [-1, 1] 归一化画布）。"""
    ax, ay = 0.0, -0.44
    bx, by = 0.48, 0.36
    cx, cy = -0.48, 0.36
    tri = min(
        _dist_segment(u, v, ax, ay, bx, by),
        _dist_segment(u, v, bx, by, cx, cy),
        _dist_segment(u, v, cx, cy, ax, ay),
    ) - 0.066
    stem = _dist_segment(u, v, 0.0, -0.15, 0.0, 0.08) - 0.056
    dot = math.hypot(u, v - 0.225) - 0.060
    return min(tri, stem, dot)


def _sdf_dialog_info(u: float, v: float) -> float:
    """圆形信息图标 i（居中于 [-1, 1] 归一化画布）。"""
    ring = abs(math.hypot(u, v) - 0.48) - 0.062
    dot = math.hypot(u, v + 0.20) - 0.062
    stem = _dist_segment(u, v, 0.0, -0.02, 0.0, 0.25) - 0.058
    return min(ring, dot, stem)


_DIALOG_BADGE_SDF = {
    "warning": _sdf_dialog_warning,
    "info": _sdf_dialog_info,
}


def dialog_badge_icon(
    master: tk.Misc | None,
    kind: str,
    size_px: int,
    *,
    bg_hex: str,
    fg_hex: str,
) -> tk.PhotoImage:
    """生成抗锯齿正圆徽标弹窗图标（柔和正圆底 + 矢量前景，Porter-Duff 合成）。"""
    sdf = _DIALOG_BADGE_SDF.get(kind)
    if sdf is None:
        raise ValueError(f"未知弹窗图标类型：{kind!r}")
    size = max(int(round(size_px)), 16)
    rkey, root = _root_key(master)
    key = (rkey, "dialog_badge", kind, size, bg_hex.lower(), fg_hex.lower())
    cached = _CACHE.get(key)
    if cached is not None:
        return cached

    br, bg, bb = _parse_hex(bg_hex)
    fr, fg, fb = _parse_hex(fg_hex)
    half = size / 2.0
    aa = 1.6 / size
    rows: list[bytearray] = []
    for y in range(size):
        row = bytearray(size * 4)
        v = (y + 0.5 - half) / half
        for x in range(size):
            u = (x + 0.5 - half) / half
            d_bg = math.hypot(u, v) - 0.90
            a_bg = max(0.0, min(1.0, (aa - d_bg) / (2.0 * aa)))
            d_fg = sdf(u, v)
            a_fg = max(0.0, min(1.0, (aa - d_fg) / (2.0 * aa)))
            a_out = a_fg + a_bg * (1.0 - a_fg)
            if a_out > 0.0:
                inv = 1.0 - a_fg
                rr = int(round((fr * a_fg + br * a_bg * inv) / a_out))
                gg = int(round((fg * a_fg + bg * a_bg * inv) / a_out))
                bb_out = int(round((fb * a_fg + bb * a_bg * inv) / a_out))
                idx = x * 4
                row[idx] = max(0, min(255, rr))
                row[idx + 1] = max(0, min(255, gg))
                row[idx + 2] = max(0, min(255, bb_out))
                row[idx + 3] = int(round(a_out * 255))
        rows.append(row)

    img = tk.PhotoImage(master=root, data=_encode_rgba_png(size, size, rows))
    _CACHE[key] = img
    return img


class DialogBadgeCTkImage(_CTkImageBase):
    """弹窗矢量徽标 CTkImage 替代品：深浅色与高 DPI 自动缩放，零 PIL 依赖。"""

    _checked_PIL_import = True

    def __init__(
        self,
        master: tk.Misc | None,
        kind: str,
        *,
        size: int = 40,
        light_bg: str,
        dark_bg: str,
        light_fg: str,
        dark_fg: str,
    ) -> None:
        if kind not in _DIALOG_BADGE_SDF:
            raise ValueError(f"未知弹窗图标类型：{kind!r}")
        self._master = master
        self._kind = kind
        self._size = (size, size)
        self._light_bg = light_bg
        self._dark_bg = dark_bg
        self._light_fg = light_fg
        self._dark_fg = dark_fg
        self._configure_callback_list: list = []
        self._scaled_cache: dict[tuple, tk.PhotoImage] = {}

    def add_configure_callback(self, callback) -> None:
        self._configure_callback_list.append(callback)

    def remove_configure_callback(self, callback) -> None:
        self._configure_callback_list.remove(callback)

    def cget(self, attribute_name: str):
        if attribute_name == "size":
            return self._size
        if attribute_name == "kind":
            return self._kind
        raise AttributeError(attribute_name)

    def create_scaled_photo_image(
        self, widget_scaling: float, appearance_mode: str
    ) -> tk.PhotoImage:
        pixels = max(int(round(self._size[0] * widget_scaling)), 16)
        if appearance_mode == "light":
            bg_hex, fg_hex = self._light_bg, self._light_fg
        else:
            bg_hex, fg_hex = self._dark_bg, self._dark_fg
        key = (pixels, bg_hex.lower(), fg_hex.lower(), appearance_mode)
        cached = self._scaled_cache.get(key)
        if cached is None:
            cached = dialog_badge_icon(
                self._master,
                self._kind,
                pixels,
                bg_hex=bg_hex,
                fg_hex=fg_hex,
            )
            self._scaled_cache[key] = cached
        return cached


def dialog_badge_ctk_image(
    master: tk.Misc | None,
    kind: str,
    *,
    size: int = 40,
) -> DialogBadgeCTkImage:
    if kind == "warning":
        return DialogBadgeCTkImage(
            master,
            "warning",
            size=size,
            light_bg="#fee2e2",
            dark_bg="#3b1d22",
            light_fg="#dc2626",
            dark_fg="#f87171",
        )
    return DialogBadgeCTkImage(
        master,
        "info",
        size=size,
        light_bg="#dbeafe",
        dark_bg="#1e2a3b",
        light_fg="#2563eb",
        dark_fg="#60a5fa",
    )
