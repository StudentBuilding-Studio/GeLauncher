"""几个复用的 CTk 小部件：卡片、表单行、丝滑滚动容器、内存状态条、深色下拉菜单、加载遮罩。"""

from __future__ import annotations

import ctypes
import math
import time
import tkinter as tk
import tkinter.font as tkfont
from types import SimpleNamespace
from typing import Callable, Sequence

import customtkinter as ctk

from . import theme


# --------------------------------------------------------------------------- #
# 本机物理内存读取（零第三方依赖）
# --------------------------------------------------------------------------- #


class _MEMORYSTATUSEX(ctypes.Structure):
    _fields_ = [
        ("dwLength", ctypes.c_ulong),
        ("dwMemoryLoad", ctypes.c_ulong),
        ("ullTotalPhys", ctypes.c_ulonglong),
        ("ullAvailPhys", ctypes.c_ulonglong),
        ("ullTotalPageFile", ctypes.c_ulonglong),
        ("ullAvailPageFile", ctypes.c_ulonglong),
        ("ullTotalVirtual", ctypes.c_ulonglong),
        ("ullAvailVirtual", ctypes.c_ulonglong),
        ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
    ]


def system_memory_mb() -> tuple[int, int, int] | None:
    """返回 (总物理内存MB, 当前可用MB, 当前已用MB)；非 Windows 或调用失败返回 None。"""
    try:
        kernel32 = getattr(ctypes, "windll", None)
        if kernel32 is None:
            return None
        stat = _MEMORYSTATUSEX()
        stat.dwLength = ctypes.sizeof(_MEMORYSTATUSEX)
        if not kernel32.kernel32.GlobalMemoryStatusEx(ctypes.byref(stat)):
            return None
        total = int(stat.ullTotalPhys // (1024 * 1024))
        avail = int(stat.ullAvailPhys // (1024 * 1024))
        used = max(0, total - avail)
        return total, avail, used
    except Exception:  # noqa: BLE001
        return None


def _fmt_gb(mb: int) -> str:
    return f"{mb / 1024:.1f} GB"


class MemoryStatusBar(tk.Frame):
    """本机内存状态 + 分配占比条（页面打开时读取系统内存，改分配值时实时重绘）。"""

    def __init__(self, master: tk.Misc, *, card_bg: bool = True) -> None:
        self._card_bg = card_bg
        bg_token = theme.CARD if card_bg else theme.BG
        self._bg_token = bg_token
        bg = theme.color(bg_token)
        super().__init__(master, bg=bg, highlightthickness=0, bd=0)
        theme.tag_surface(self, bg_token)
        self._total_mb: int | None = None
        self._avail_mb: int | None = None
        self._used_mb: int | None = None
        self._alloc_mb: int = 2048

        self._info_row = tk.Frame(
            self,
            bg=bg,
            highlightthickness=0,
            bd=0,
        )
        theme.tag_surface(self._info_row, bg_token)
        self._left_info = tk.Label(
            self._info_row,
            text="",
            anchor="w",
            justify="left",
            bg=bg,
            fg=theme.muted(),
            font=("Microsoft YaHei UI", 9),
        )
        theme.tag_surface(self._left_info, bg_token, fg_token=theme.MUTED)
        self._right_info = tk.Label(
            self._info_row,
            text="",
            anchor="e",
            justify="right",
            bg=bg,
            fg=theme.muted(),
            font=("Microsoft YaHei UI", 9),
        )
        theme.tag_surface(self._right_info, bg_token, fg_token=theme.MUTED)
        self._left_info.pack(side="left", anchor="w")
        self._right_info.pack(side="right", anchor="e")
        self._info_row.pack(fill="x", pady=(0, 4))

        self._bar = tk.Canvas(
            self,
            height=8,
            bg=bg,
            highlightthickness=0,
            bd=0,
        )
        theme.tag_surface(self._bar, bg_token)
        self._bar.pack(fill="x")
        self._bar.bind("<Configure>", lambda _e: self._draw_bar())
        theme.on_change(self._on_theme)

    def _bg_color(self) -> str:
        return theme.color(self._bg_token)

    def _on_theme(self) -> None:
        bg_token = theme.CARD if self._card_bg else theme.BG
        self._bg_token = bg_token
        bg = self._bg_color()
        try:
            self.configure(bg=bg)
            self._info_row.configure(bg=bg)
            self._left_info.configure(bg=bg)
            self._right_info.configure(bg=bg)
            self._bar.configure(bg=bg)
        except tk.TclError:
            return
        self._update_text_and_bar()

    def destroy(self) -> None:
        theme.off_change(self._on_theme)
        super().destroy()

    def refresh_system(self, allocated_mb: int | None = None) -> None:
        """重新采集本机物理内存快照（仅在打开页面时调用）。"""
        snap = system_memory_mb()
        if snap is not None:
            self._total_mb, self._avail_mb, self._used_mb = snap
        if allocated_mb is not None:
            self._alloc_mb = max(0, allocated_mb)
        self._update_text_and_bar()

    def update_allocated(self, allocated_mb: int) -> None:
        """只更新分配值显示与进度条，不重新采样系统内存。"""
        self._alloc_mb = max(0, allocated_mb)
        if self._total_mb is None:
            self.refresh_system(allocated_mb)
            return
        self._update_text_and_bar()

    def _safe_max_mb(self) -> int:
        if not self._total_mb:
            return 8192
        # 建议最高分配：留至少 2GB 给系统，且不超过物理内存 75%
        by_ratio = int(self._total_mb * 0.75)
        by_reserve = max(1024, self._total_mb - 2048)
        return max(1024, min(by_ratio, by_reserve))

    def _update_text_and_bar(self) -> None:
        if not self._total_mb or self._avail_mb is None or self._used_mb is None:
            try:
                self._left_info.configure(text="本机内存信息不可用", fg=theme.muted())
                self._right_info.configure(text="", fg=theme.muted())
            except tk.TclError:
                return
            self._draw_bar()
            return
        safe_max = self._safe_max_mb()
        left_text = (
            f"已使用 {_fmt_gb(self._used_mb)} / 总内存 {_fmt_gb(self._total_mb)}"
        )
        right_text = f"游戏分配 {_fmt_gb(self._alloc_mb)}"
        fg = theme.muted()
        if self._alloc_mb > self._total_mb:
            fg = "#ef4444"
        elif self._alloc_mb > self._avail_mb or self._alloc_mb > safe_max:
            fg = "#f59e0b"
        try:
            self._left_info.configure(text=left_text, fg=theme.muted())
            self._right_info.configure(text=right_text, fg=fg)
        except tk.TclError:
            return
        self._draw_bar()

    def _draw_bar(self) -> None:
        try:
            c = self._bar
            c.delete("all")
            w = c.winfo_width()
            h = c.winfo_height()
            if w <= 2 or h <= 1:
                return
            track = "#262b33" if theme.dark() else "#e5e7eb"
            c.create_rectangle(0, 0, w, h, fill=track, outline="")
            if not self._total_mb or self._used_mb is None:
                return
            total = max(self._total_mb, 1)
            used_w = min(w, int(w * (self._used_mb / total)))
            alloc_w = min(w - used_w, int(w * (self._alloc_mb / total)))
            used_color = "#4b5563" if theme.dark() else "#cbd5e1"
            if used_w > 0:
                c.create_rectangle(0, 0, used_w, h, fill=used_color, outline="")
            if alloc_w > 0:
                if self._alloc_mb > self._total_mb:
                    alloc_color = "#ef4444"
                elif self._avail_mb is not None and self._alloc_mb > self._avail_mb:
                    alloc_color = "#f59e0b"
                else:
                    alloc_color = theme.ACCENT
                c.create_rectangle(used_w, 0, used_w + alloc_w, h, fill=alloc_color, outline="")
        except tk.TclError:
            pass


# --------------------------------------------------------------------------- #
# 丝滑滚动容器（替换 CTkScrollableFrame，解决 Windows 快速滚动重叠残影）
# --------------------------------------------------------------------------- #


class SmoothScrollFrame(tk.Frame):
    """基于原生 tk.Canvas + 轻量 Scrollbar 的滚动容器。

    对滚轮和拖拽滚动做帧节流并强制 idle 刷新 Canvas，同时减少子窗口层级，
    解决 CTkScrollableFrame 在 Windows 快速滑动时出现的残影重叠问题。
    """

    def __init__(self, master: tk.Misc, **kwargs) -> None:
        kwargs.pop("fg_color", None)
        kwargs.pop("corner_radius", None)
        bg = theme.color(theme.BG)
        super().__init__(master, bg=bg, highlightthickness=0, bd=0, **kwargs)
        theme.tag_surface(self, theme.BG)
        self.columnconfigure(0, weight=1)
        self.rowconfigure(0, weight=1)

        self._canvas = tk.Canvas(
            self,
            bg=bg,
            highlightthickness=0,
            bd=0,
            yscrollincrement=1,
        )
        theme.tag_surface(self._canvas, theme.BG)
        self._canvas.grid(row=0, column=0, sticky="nsew")

        from .scrollbar import Scrollbar

        self._scrollbar = Scrollbar(self, orientation="vertical", command=self._yview_throttled)
        self._scrollbar.grid(row=0, column=1, sticky="ns")
        self._canvas.configure(yscrollcommand=self._scrollbar.set)

        self.body = tk.Frame(self._canvas, bg=bg, highlightthickness=0, bd=0)
        theme.tag_surface(self.body, theme.BG)
        self._win_id = self._canvas.create_window((0, 0), window=self.body, anchor="nw")

        self._pending_px = 0
        self._wheel_job = None
        self._flush_job = None
        self._drag_job = None
        self._pending_moveto: str | None = None
        self._wheel_bound = False

        self.body.bind("<Configure>", self._on_inner_configure)
        self._canvas.bind("<Configure>", self._on_canvas_configure)
        self._canvas.bind("<Enter>", self._bind_wheel)
        self._canvas.bind("<Leave>", self._unbind_wheel)
        self.body.bind("<Enter>", self._bind_wheel)
        self.bind("<Enter>", self._bind_wheel)
        self.bind("<Leave>", self._maybe_unbind_wheel)
        theme.on_change(self._on_theme)

    def _on_theme(self) -> None:
        bg = theme.color(theme.BG)
        try:
            self.configure(bg=bg)
            self._canvas.configure(bg=bg)
            self.body.configure(bg=bg)
        except tk.TclError:
            pass

    def destroy(self) -> None:
        self._unbind_wheel()
        theme.off_change(self._on_theme)
        super().destroy()

    def _on_inner_configure(self, _event=None) -> None:
        try:
            req_h = self.body.winfo_reqheight()
            vis_h = max(self._canvas.winfo_height(), 1)
            w = max(self._canvas.winfo_width(), 1)
            self._canvas.configure(scrollregion=(0, 0, w, max(req_h, vis_h)))
        except tk.TclError:
            pass

    def _on_canvas_configure(self, event) -> None:
        try:
            self._canvas.itemconfigure(self._win_id, width=event.width)
            req_h = self.body.winfo_reqheight()
            self._canvas.configure(scrollregion=(0, 0, event.width, max(req_h, event.height)))
        except tk.TclError:
            pass

    def _yview_throttled(self, *args) -> None:
        if len(args) == 2 and args[0] == "moveto":
            self._pending_moveto = args[1]
            if self._drag_job is None:
                self._drag_job = self.after(16, self._apply_moveto)
            return
        try:
            self._canvas.yview(*args)
            self._schedule_flush()
        except tk.TclError:
            pass

    def _apply_moveto(self) -> None:
        self._drag_job = None
        target = self._pending_moveto
        self._pending_moveto = None
        if target is None:
            return
        try:
            self._canvas.yview_moveto(target)
            self._canvas.update_idletasks()
        except tk.TclError:
            pass

    def _schedule_flush(self) -> None:
        if self._flush_job is not None:
            return
        self._flush_job = self.after_idle(self._flush_paint)

    def _flush_paint(self) -> None:
        self._flush_job = None
        try:
            self._canvas.update_idletasks()
        except tk.TclError:
            pass

    def _pointer_inside(self) -> bool:
        try:
            x, y = self.winfo_pointerxy()
            widget = self.winfo_containing(x, y)
            while widget is not None:
                if widget is self:
                    return True
                widget = getattr(widget, "master", None)
        except Exception:  # noqa: BLE001
            pass
        return False

    def _bind_wheel(self, _event=None) -> None:
        if self._wheel_bound:
            return
        self._wheel_bound = True
        try:
            self.bind_all("<MouseWheel>", self._on_wheel, add="+")
        except tk.TclError:
            pass

    def _maybe_unbind_wheel(self, _event=None) -> None:
        if not self._pointer_inside():
            self._unbind_wheel()

    def _unbind_wheel(self, _event=None) -> None:
        if not self._wheel_bound:
            return
        self._wheel_bound = False

    def _on_wheel(self, event) -> None:
        if not self._wheel_bound or not self.winfo_viewable():
            return
        if not self._pointer_inside():
            return
        if not event.delta:
            return
        # 避免滚轮抢占下拉框弹出列表的滚动
        step = -48 if event.delta > 0 else 48
        self._pending_px += step
        if self._wheel_job is None:
            self._wheel_job = self.after(16, self._flush_wheel)

    def _flush_wheel(self) -> None:
        self._wheel_job = None
        delta = self._pending_px
        self._pending_px = 0
        if not delta:
            return
        try:
            # 内容不足一屏不滚
            first, last = self._canvas.yview()
            if last - first >= 0.999:
                return
            self._canvas.yview_scroll(delta, "units")
            self._canvas.update_idletasks()
        except tk.TclError:
            pass

    def scroll_to_top(self) -> None:
        try:
            top = self._canvas.yview()[0]
            if top <= 0.0:
                return
            self._canvas.yview_moveto(0.0)
        except tk.TclError:
            pass


# --------------------------------------------------------------------------- #
# 单 Canvas 自绘垂直导航（零子 HWND，杜绝切换时按钮文字/图标周围闪现矩形框）
# --------------------------------------------------------------------------- #


def _rounded_rect_points(
    x1: float, y1: float, x2: float, y2: float, radius: float, segments: int = 8
) -> list[float]:
    """生成平滑圆角矩形的多边形顶点（按四点顺时针展开）。"""
    r = min(radius, (x2 - x1) / 2.0, (y2 - y1) / 2.0)
    if r <= 0.0:
        return [x1, y1, x2, y1, x2, y2, x1, y2]
    corners = (
        (x1 + r, y1 + r, 180.0, 270.0),
        (x2 - r, y1 + r, 270.0, 360.0),
        (x2 - r, y2 - r, 0.0, 90.0),
        (x1 + r, y2 - r, 90.0, 180.0),
    )
    points: list[float] = []
    for cx, cy, start, end in corners:
        for index in range(segments + 1):
            angle = math.radians(start + (end - start) * index / segments)
            points.extend((cx + math.cos(angle) * r, cy + math.sin(angle) * r))
    return points


class _NavItemHandle:
    """兼容旧 CTkButton 的只读句柄，供 app.nav_buttons[key] 的既有代码/测试使用。"""

    def __init__(self, nav: "NavList", key: str) -> None:
        self._nav = nav
        self._key = key

    def cget(self, option: str):
        if option == "text":
            return self._nav._labels.get(self._key, "")
        if option == "compound":
            return "left"
        if option == "anchor":
            return "w"
        if option == "image":
            pair = self._nav._icons.get(self._key)
            if pair is None:
                return None
            return pair[1] if self._nav.active_key == self._key else pair[0]
        raise tk.TclError(f'unknown option "{option}"')

    def invoke(self) -> None:
        self._nav._handle_select(self._key)


class NavList(tk.Canvas):
    """单 tk.Canvas 自绘垂直导航组件（零子 HWND）。"""

    def __init__(
        self,
        master: tk.Misc,
        items: Sequence[tuple[str, str]],
        on_select: Callable[[str], None],
        *,
        bg_token: tuple[str, str] = theme.SIDEBAR,
        item_height: int = 36,
        item_gap: int = 4,
        pad_x: int = 8,
        pad_y: int = 2,
        radius: int = 8,
        icons: dict[str, tuple] | None = None,
        font_size: int = 13,
    ) -> None:
        self._items = [(str(key), str(label)) for key, label in items]
        self._labels = {key: label for key, label in self._items}
        self._on_select = on_select
        self._bg_token = bg_token
        self._item_height = int(item_height)
        self._item_gap = int(item_gap)
        self._pad_x = int(pad_x)
        self._pad_y = int(pad_y)
        self._radius = int(radius)
        self._icons: dict[str, tuple] = dict(icons or {})
        self._font_size = int(font_size)
        self._active_key = ""
        self._hover_key: str | None = None
        self._pressed_key: str | None = None
        self._photo_refs: dict[tuple[str, str], tk.PhotoImage] = {}
        self._destroyed = False

        bg = theme.color(bg_token)
        super().__init__(
            master,
            bg=bg,
            highlightthickness=0,
            bd=0,
            width=1,
            height=1,
        )
        self.configure(height=self._scaled_total_height())
        theme.tag_surface(self, bg_token)
        self.handles: dict[str, _NavItemHandle] = {
            key: _NavItemHandle(self, key) for key, _label in self._items
        }
        self.bind("<Configure>", self._on_configure)
        self.bind("<Motion>", self._on_motion)
        self.bind("<Leave>", self._on_leave)
        self.bind("<Button-1>", self._on_press)
        self.bind("<ButtonRelease-1>", self._on_release)
        self.bind("<Destroy>", self._on_destroy)
        theme.on_change(self._on_theme)
        self._draw()

    # ---------------------------------------------------------------- 属性 / 公开接口

    @property
    def active_key(self) -> str:
        return self._active_key

    def set_active(self, key: str) -> None:
        if key == self._active_key:
            return
        self._active_key = key
        self._draw()

    # ---------------------------------------------------------------- 缩放 / 尺寸

    def _scale(self) -> float:
        try:
            scale = float(ctk.ScalingTracker.get_widget_scaling(self))
            if scale > 0.0:
                return scale
        except Exception:  # noqa: BLE001
            pass
        return 1.0

    def _scaled_total_height(self) -> int:
        logical = (
            len(self._items) * (self._item_height + self._item_gap) + self._pad_y * 2
        )
        return max(int(round(logical * self._scale())), 1)

    # ---------------------------------------------------------------- 绘制

    def _mode(self) -> str:
        return "dark" if theme.dark() else "light"

    def _icon_photo(
        self, key: str, scale: float, mode: str, active: bool
    ) -> tk.PhotoImage | None:
        pair = self._icons.get(key)
        if not pair:
            return None
        vector = pair[1] if active else pair[0]
        try:
            photo = vector.create_scaled_photo_image(scale, mode)
        except Exception:  # noqa: BLE001
            return None
        self._photo_refs[(key, "active" if active else "normal")] = photo
        return photo

    def _draw(self) -> None:
        if self._destroyed:
            return
        try:
            self.delete("all")
        except tk.TclError:
            return
        self._photo_refs.clear()
        try:
            width = self.winfo_width()
        except tk.TclError:
            return
        if width <= 1:
            try:
                width = int(float(self.cget("width")))
            except (tk.TclError, ValueError):
                width = 1
        scale = self._scale()
        pad_x = self._pad_x * scale
        pad_y = self._pad_y * scale
        item_h = self._item_height * scale
        gap = self._item_gap * scale
        radius = self._radius * scale
        right = width - pad_x
        if right <= pad_x:
            return
        mode = self._mode()
        accent = theme.color(theme.ACCENT)
        hover_fill = theme.color(("#e2e8f0", "#2a2f37"))
        text_color = theme.color(theme.TEXT)
        font = (
            "Microsoft YaHei UI",
            -max(1, int(round(self._font_size * scale))),
        )

        for index, (key, label) in enumerate(self._items):
            top = pad_y + index * (item_h + gap)
            bottom = top + item_h
            is_active = key == self._active_key
            is_hover = (not is_active) and key == self._hover_key
            if is_active or is_hover:
                points = _rounded_rect_points(
                    pad_x, top, right, bottom, radius
                )
                self.create_polygon(
                    points,
                    fill=accent if is_active else hover_fill,
                    outline="",
                )
            cy = top + item_h / 2.0
            photo = self._icon_photo(key, scale, mode, is_active)
            if photo is not None:
                icon_left = pad_x + 12.0 * scale
                self.create_image(
                    icon_left + 9.0 * scale,
                    cy,
                    image=photo,
                    anchor="center",
                )
                text_x = icon_left + (18.0 + 8.0) * scale
            else:
                text_x = pad_x + 12.0 * scale
            self.create_text(
                text_x,
                cy,
                text=label,
                anchor="w",
                fill="#ffffff" if is_active else text_color,
                font=font,
            )

    # ---------------------------------------------------------------- 事件

    def _key_at(self, x: int, y: int) -> str | None:
        try:
            width = self.winfo_width()
        except tk.TclError:
            return None
        scale = self._scale()
        pad_x = self._pad_x * scale
        if x < pad_x or x > width - pad_x:
            return None
        pad_y = self._pad_y * scale
        item_h = self._item_height * scale
        gap = self._item_gap * scale
        for index, (key, _label) in enumerate(self._items):
            top = pad_y + index * (item_h + gap)
            if top <= y <= top + item_h:
                return key
        return None

    def _on_configure(self, _event=None) -> None:
        try:
            target_h = self._scaled_total_height()
            if int(float(self.cget("height"))) != target_h:
                self.configure(height=target_h)
        except (tk.TclError, ValueError):
            pass
        self._draw()

    def _on_motion(self, event) -> None:
        key = self._key_at(event.x, event.y)
        if key == self._hover_key:
            return
        self._hover_key = key
        try:
            self.configure(cursor="hand2" if key is not None else "")
        except tk.TclError:
            pass
        self._draw()

    def _on_leave(self, _event=None) -> None:
        if self._hover_key is None:
            return
        self._hover_key = None
        try:
            self.configure(cursor="")
        except tk.TclError:
            pass
        self._draw()

    def _on_press(self, event) -> None:
        self._pressed_key = self._key_at(event.x, event.y)

    def _on_release(self, event) -> None:
        pressed = self._pressed_key
        self._pressed_key = None
        if pressed is None:
            return
        key = self._key_at(event.x, event.y)
        if key == pressed:
            self._handle_select(key)

    def _handle_select(self, key: str) -> None:
        if self._destroyed:
            return
        self._on_select(key)

    # ---------------------------------------------------------------- 主题 / 销毁

    def _on_theme(self) -> None:
        if self._destroyed:
            return
        try:
            self.configure(bg=theme.color(self._bg_token))
        except tk.TclError:
            return
        self._draw()

    def _on_destroy(self, event=None) -> None:
        if event is not None and getattr(event, "widget", None) is not self:
            return
        if self._destroyed:
            return
        self._destroyed = True
        theme.off_change(self._on_theme)


# --------------------------------------------------------------------------- #
# 加载遮罩（启动 & 切重页面时掩盖逐块绘制）
# --------------------------------------------------------------------------- #


class LoadingOverlay:
    """兼容占位：切页防闪烁已改用 Win32 WM_SETREDRAW + tkraise，不再创建浮动遮罩窗。"""

    def __init__(self, target: tk.Misc, *, text: str = "") -> None:
        self._target = target
        self._shown = False
        self._win = None

    def winfo_children(self) -> list:
        return []

    def lift(self) -> None:
        return None

    def show(self, text: str | None = None) -> bool:
        self._shown = True
        return True

    def hide(self) -> None:
        self._shown = False

    def destroy(self) -> None:
        self._shown = False


# --------------------------------------------------------------------------- #
# 深色圆角下拉弹窗（统一画风，替代原生 tk.Menu）
# --------------------------------------------------------------------------- #


_ACTIVE_POPUP: "DropdownPopup | None" = None
_LAST_CLOSED: tuple[int, float] = (0, 0.0)
_OBSERVED_ROOTS: set[int] = set()


def _ellipsize_text(text: str, font, max_px: int) -> str:
    """按像素宽度把文本优雅截断到 ``max_px`` 以内（路径优先保留末尾目录与文件名并充分利用宽度）。"""
    try:
        text = "" if text is None else str(text)
        if not text:
            return ""
        limit = int(max_px)
        if limit <= 0:
            return ""
        if font.measure(text) <= limit:
            return text
        ellipsis = "…"
        if font.measure(ellipsis) > limit:
            return ""
        is_path = "\\" in text or "/" in text
        if is_path:
            # 路径采用双端充分利用宽度的中间省略：尾部占约 65%（保留 JDK 版本目录和文件名），头部占约 35%
            avail = limit - font.measure(ellipsis)
            if avail > 0:
                tail_budget = int(avail * 0.65)
                # 二分找尽可能长的尾部
                lo, hi, tail_len = 1, len(text), 0
                while lo <= hi:
                    mid = (lo + hi) // 2
                    if font.measure(text[-mid:]) <= tail_budget:
                        tail_len = mid
                        lo = mid + 1
                    else:
                        hi = mid - 1
                tail_str = text[-tail_len:] if tail_len > 0 else ""
                head_budget = avail - font.measure(tail_str)
                max_head = max(len(text) - tail_len, 0)
                lo, hi, head_len = 0, max_head, 0
                while lo <= hi:
                    mid = (lo + hi) // 2
                    if font.measure(text[:mid]) <= head_budget:
                        head_len = mid
                        lo = mid + 1
                    else:
                        hi = mid - 1
                head_str = text[:head_len] if head_len > 0 else ""
                candidate = head_str + ellipsis + tail_str
                if candidate != ellipsis and font.measure(candidate) <= limit:
                    return candidate
        low, high, best = 0, len(text), 0
        while low <= high:
            mid = (low + high) // 2
            if font.measure(text[:mid] + ellipsis) <= limit:
                best = mid
                low = mid + 1
            else:
                high = mid - 1
        return text[:best] + ellipsis if best > 0 else ellipsis
    except Exception:  # noqa: BLE001
        return text if isinstance(text, str) else ""


def _popup_pointer_inside(popup) -> bool:
    try:
        x, y = popup.winfo_pointerxy()
        widget = popup.winfo_containing(x, y)
        while widget is not None:
            if widget is popup:
                return True
            widget = getattr(widget, "master", None)
    except Exception:  # noqa: BLE001
        pass
    return False


def _widget_in_popup(widget, popup) -> bool:
    try:
        while widget is not None:
            if widget is popup:
                return True
            widget = getattr(widget, "master", None)
    except Exception:  # noqa: BLE001
        pass
    return False


def _observed_click(event=None) -> None:
    popup = _ACTIVE_POPUP
    if popup is None or getattr(popup, "_torn_down", True):
        return
    if time.monotonic() - getattr(popup, "_opened_at", 0.0) <= 0.03:
        return
    if event is not None and _widget_in_popup(getattr(event, "widget", None), popup):
        return
    if _popup_pointer_inside(popup):
        return
    try:
        popup.close()
    except Exception:  # noqa: BLE001
        pass


def _observed_configure(event=None) -> None:
    popup = _ACTIVE_POPUP
    if popup is None or getattr(popup, "_torn_down", True):
        return
    root = getattr(popup, "_root", None)
    if event is not None and event.widget is not None:
        try:
            widget = event.widget
            if widget is not root and str(widget) != str(root):
                return
        except Exception:  # noqa: BLE001
            return
    try:
        popup.close()
    except Exception:  # noqa: BLE001
        pass


def _observed_delayed_close(event=None, *, check_focus: bool = False) -> None:
    popup = _ACTIVE_POPUP
    if popup is None or getattr(popup, "_torn_down", True):
        return
    if check_focus:
        try:
            focused = popup.focus_get()
            if focused is not None and focused.winfo_toplevel() is popup:
                return
            root = getattr(popup, "_root", None)
            if focused is not None and root is not None:
                try:
                    if focused.winfo_toplevel() is root:
                        return
                except Exception:  # noqa: BLE001
                    pass
        except Exception:  # noqa: BLE001
            pass
    if _popup_pointer_inside(popup):
        return
    root = getattr(popup, "_root", None)

    def _recheck() -> None:
        current = _ACTIVE_POPUP
        if current is None or current is not popup or getattr(popup, "_torn_down", True):
            return
        if _popup_pointer_inside(popup):
            return
        if check_focus:
            try:
                focused = popup.focus_get()
                if focused is not None and focused.winfo_toplevel() is popup:
                    return
                base = getattr(popup, "_root", None)
                if focused is not None and base is not None:
                    if focused.winfo_toplevel() is base:
                        return
            except Exception:  # noqa: BLE001
                pass
        try:
            popup.close()
        except Exception:  # noqa: BLE001
            pass

    if root is None:
        _recheck()
        return
    try:
        root.after(30, _recheck)
    except Exception:  # noqa: BLE001
        _recheck()


def _observed_escape(_event=None) -> None:
    popup = _ACTIVE_POPUP
    if popup is None or getattr(popup, "_torn_down", True):
        return
    try:
        popup.close()
    except Exception:  # noqa: BLE001
        pass


def _install_root_observers(root) -> None:
    """给顶层窗口安装一次轻量永久监听（不随弹窗反复 bind/unbind）。"""
    if root is None:
        return
    try:
        key = root.winfo_id()
    except Exception:  # noqa: BLE001
        return
    if key in _OBSERVED_ROOTS:
        return
    _OBSERVED_ROOTS.add(key)
    try:
        root.bind("<Button-1>", _observed_click, add="+")
        root.bind("<Configure>", _observed_configure, add="+")
        root.bind(
            "<FocusOut>",
            lambda e: _observed_delayed_close(e, check_focus=True),
            add="+",
        )
        root.bind("<Deactivate>", _observed_delayed_close, add="+")
        root.bind("<Unmap>", _observed_delayed_close, add="+")
        root.bind("<Escape>", _observed_escape, add="+")
    except Exception:  # noqa: BLE001
        pass


class DropdownPopup(tk.Toplevel):
    """全站统一的圆角下拉菜单（纯 tk.Toplevel，不抢焦点）。"""

    def __init__(
        self,
        anchor_widget: tk.Misc,
        items: list[tuple[str, object]],
        *,
        min_width: int = 168,
        align: str = "right",
        selected: str | None = None,
        max_visible: int = 10,
    ) -> None:
        global _ACTIVE_POPUP
        old = _ACTIVE_POPUP
        if old is not None and old is not self:
            try:
                old.close()
            except Exception:  # noqa: BLE001
                pass

        super().__init__(anchor_widget.winfo_toplevel())
        self._anchor = anchor_widget
        try:
            self._anchor_id = anchor_widget.winfo_id()
        except Exception:  # noqa: BLE001
            self._anchor_id = 0
        self._align = align
        self._selected = selected
        self._items = list(items)
        self._torn_down = False
        self._focus_job = None
        self._destroy_job = None
        self._opened_at = time.monotonic()
        self._root = anchor_widget.winfo_toplevel()
        self._rows: list[tk.Label] = []
        self._canvas: tk.Canvas | None = None
        self._win_id = None

        self.withdraw()
        self.transient(self._root)
        self.overrideredirect(True)
        card_bg = theme.color(theme.CARD)
        self.configure(bg=card_bg)

        self._outer = tk.Frame(self, bg=card_bg, highlightthickness=0, bd=0)
        self._outer.pack(fill="both", expand=True)

        max_visible = max(int(max_visible), 1)
        scrollable = len(self._items) > max_visible
        if scrollable:
            from .scrollbar import Scrollbar

            holder = tk.Frame(self._outer, bg=card_bg, highlightthickness=0, bd=0)
            holder.pack(fill="both", expand=True)
            canvas = tk.Canvas(
                holder,
                bg=card_bg,
                highlightthickness=0,
                bd=0,
                width=1,
                height=1,
                yscrollincrement=1,
            )
            canvas.pack(side="left", fill="both", expand=True)
            scrollbar = Scrollbar(
                holder,
                orientation="vertical",
                command=canvas.yview,
                fixed_bg=card_bg,
            )
            scrollbar.pack(side="right", fill="y")
            canvas.configure(yscrollcommand=scrollbar.set)
            list_frame = tk.Frame(canvas, bg=card_bg, highlightthickness=0, bd=0)
            self._win_id = canvas.create_window((0, 0), window=list_frame, anchor="nw")
            self._canvas = canvas

            def _sync_scroll(_event=None) -> None:
                try:
                    canvas.configure(
                        scrollregion=(
                            0,
                            0,
                            list_frame.winfo_reqwidth(),
                            list_frame.winfo_reqheight(),
                        )
                    )
                except tk.TclError:
                    pass

            list_frame.bind("<Configure>", _sync_scroll)
            canvas.bind(
                "<Configure>",
                lambda e: canvas.itemconfigure(self._win_id, width=e.width),
            )
        else:
            list_frame = tk.Frame(self._outer, bg=card_bg, highlightthickness=0, bd=0)
            list_frame.pack(fill="both", expand=True)

        hover_bg = theme.color(theme.ROW_HOVER)
        selected_bg = theme.color(theme.ROW_SELECTED)
        text_color = theme.text_color()
        for text, callback in self._items:
            is_selected = selected is not None and text == selected
            row_bg = selected_bg if is_selected else card_bg
            row = tk.Label(
                list_frame,
                text=text,
                anchor="w",
                justify="left",
                bg=row_bg,
                fg=text_color,
                font=("Microsoft YaHei UI", 10),
                padx=12,
                pady=8,
                cursor="hand2",
            )
            row.pack(fill="x")

            def _on_enter(_event, w=row, sel=is_selected):
                try:
                    w.configure(bg=selected_bg if sel else hover_bg)
                except tk.TclError:
                    pass

            def _on_leave(_event, w=row, sel=is_selected):
                try:
                    w.configure(bg=selected_bg if sel else card_bg)
                except tk.TclError:
                    pass

            row.bind("<Enter>", _on_enter)
            row.bind("<Leave>", _on_leave)
            row.bind("<Button-1>", lambda _e, cb=callback: self._pick(cb))
            self._rows.append(row)

        if scrollable and self._rows:
            self.update_idletasks()
            row_h = max(self._rows[0].winfo_reqheight(), 1)
            self._canvas.configure(height=row_h * max_visible)
            self.bind("<MouseWheel>", self._on_mousewheel)

        self.bind("<Escape>", lambda _e: self.close())
        self.bind("<FocusOut>", self._on_focus_out)

        self.update_idletasks()
        aw = max(anchor_widget.winfo_width(), 1)
        rows_w = max((row.winfo_reqwidth() for row in self._rows), default=0)
        req_w = max(
            self._outer.winfo_reqwidth(),
            rows_w + (12 if scrollable else 0),
        )
        screen_w = self.winfo_screenwidth()
        screen_h = self.winfo_screenheight()
        # 下拉列表允许自适应展宽至屏幕可用宽度，完整展示长路径；万一仍超屏宽则自动换行，绝不省略丢字符
        max_w = max(screen_w - 48, 320)
        w = min(
            max(int(min_width), aw if align == "left" else 0, req_w + 16),
            max_w,
        )
        if req_w + 16 > max_w:
            wrap_px = max(w - (40 if scrollable else 28), 160)
            for row in self._rows:
                try:
                    row.configure(wraplength=wrap_px)
                except tk.TclError:
                    pass
            self.update_idletasks()
            if scrollable and self._rows:
                total_h = sum(r.winfo_reqheight() for r in self._rows[:max_visible])
                self._canvas.configure(height=min(total_h, max(screen_h - 120, 200)))
                self.update_idletasks()
        h = min(self._outer.winfo_reqheight(), max(screen_h - 80, 160))
        ax = anchor_widget.winfo_rootx()
        ay = anchor_widget.winfo_rooty() + anchor_widget.winfo_height() + 4
        if align == "left":
            x = ax
        else:
            x = ax + aw - w
        x = max(12, min(x, max(screen_w - w - 12, 12)))
        if ay + h > screen_h - 20:
            ay = max(12, anchor_widget.winfo_rooty() - h - 4)
        tk.Toplevel.geometry(self, f"{w}x{h}+{x}+{ay}")
        self.deiconify()
        self.lift()
        self.update_idletasks()

        try:
            from gelauncher.ui.winframe import apply_popup_rounded_corners

            rounded = apply_popup_rounded_corners(self, theme.color(theme.BORDER))
        except Exception:  # noqa: BLE001
            rounded = False
        if not rounded:
            try:
                self._outer.configure(
                    highlightthickness=1,
                    highlightbackground=theme.color(theme.BORDER),
                )
            except tk.TclError:
                pass

        self._opened_at = time.monotonic()
        _install_root_observers(self._root)
        _ACTIVE_POPUP = self

    # ------------------------------------------------------------------ 开关

    @classmethod
    def toggle(
        cls,
        anchor_widget: tk.Misc,
        items: list[tuple[str, object]],
        *,
        min_width: int = 168,
        align: str = "right",
        selected: str | None = None,
        max_visible: int = 10,
    ) -> "DropdownPopup | None":
        global _ACTIVE_POPUP, _LAST_CLOSED
        try:
            anchor_id = anchor_widget.winfo_id()
        except Exception:  # noqa: BLE001
            anchor_id = 0
        active = _ACTIVE_POPUP
        if active is not None:
            same = False
            try:
                same = active._anchor_id == anchor_id
            except Exception:  # noqa: BLE001
                same = False
            if same:
                active.close()
                return None
            try:
                if not active.winfo_exists():
                    active = None
                    _ACTIVE_POPUP = None
            except Exception:  # noqa: BLE001
                active = None
                _ACTIVE_POPUP = None
        last_id, last_time = _LAST_CLOSED
        if last_id == anchor_id and (time.monotonic() - last_time) < 0.18:
            return None
        if active is not None:
            try:
                active.close()
            except Exception:  # noqa: BLE001
                pass
        return cls(
            anchor_widget,
            items,
            min_width=min_width,
            align=align,
            selected=selected,
            max_visible=max_visible,
        )

    # ------------------------------------------------------------------ 交互

    def _on_mousewheel(self, event) -> None:
        if self._canvas is None or not event.delta:
            return
        step = -40 if event.delta > 0 else 40
        try:
            self._canvas.yview_scroll(step, "units")
        except tk.TclError:
            pass

    def _on_root_click(self, _event=None) -> None:
        self.close()

    def _on_root_configure(self, event=None) -> None:
        if event is not None:
            widget = event.widget
            if widget is not self._root:
                try:
                    if str(widget) != str(self._root):
                        return
                except Exception:  # noqa: BLE001
                    return
        self.close()

    def _on_focus_out(self, _event=None) -> None:
        if self._torn_down:
            return
        if self._focus_job is not None:
            try:
                self.after_cancel(self._focus_job)
            except tk.TclError:
                pass
        self._focus_job = self.after(30, self._close_if_unfocused)

    def _close_if_unfocused(self) -> None:
        self._focus_job = None
        if self._torn_down:
            return
        try:
            focused = self.focus_get()
            if focused is not None and focused.winfo_toplevel() is self:
                return
        except Exception:  # noqa: BLE001
            pass
        if _popup_pointer_inside(self):
            return
        self.close()

    def _pick(self, callback) -> None:
        self.close()
        if callable(callback):
            root = getattr(self, "_root", None)
            if root is not None:
                try:
                    root.after_idle(callback)
                    return
                except Exception:  # noqa: BLE001
                    pass
            callback()

    def _teardown(self) -> None:
        global _ACTIVE_POPUP, _LAST_CLOSED
        if getattr(self, "_torn_down", True):
            return
        self._torn_down = True
        if self._focus_job is not None:
            try:
                self.after_cancel(self._focus_job)
            except Exception:  # noqa: BLE001
                pass
            self._focus_job = None
        if _ACTIVE_POPUP is self:
            _ACTIVE_POPUP = None
            _LAST_CLOSED = (self._anchor_id, time.monotonic())

    def close(self) -> None:
        if not getattr(self, "_torn_down", False):
            self._teardown()
        try:
            self.withdraw()
        except tk.TclError:
            pass
        self._schedule_destroy()

    def _schedule_destroy(self) -> None:
        if getattr(self, "_destroy_job", None) is not None:
            return
        root = getattr(self, "_root", None)
        if root is None:
            self._safe_destroy()
            return
        try:
            self._destroy_job = root.after(150, self._safe_destroy)
        except Exception:  # noqa: BLE001
            self._safe_destroy()

    def _safe_destroy(self) -> None:
        self._destroy_job = None
        try:
            super().destroy()
        except tk.TclError:
            pass

    _close = close

    def destroy(self) -> None:
        self._teardown()
        if getattr(self, "_destroy_job", None) is not None:
            root = getattr(self, "_root", None)
            if root is not None:
                try:
                    root.after_cancel(self._destroy_job)
                except Exception:  # noqa: BLE001
                    pass
            self._destroy_job = None
        try:
            super().destroy()
        except tk.TclError:
            pass


# --------------------------------------------------------------------------- #
# 原有复用控件
# --------------------------------------------------------------------------- #


def _draw_chevron(canvas, cx, cy, size, fill, tags=()):
    """使用高 DPI 抗锯齿 SDF RGBA 图标绘制清晰的向下折角 v。"""
    from . import icons

    img = icons.chevron_down(canvas, max(int(round(size)), 12), fill)
    if tags:
        return canvas.create_image(cx, cy, image=img, anchor="center", tags=tags)
    return canvas.create_image(cx, cy, image=img, anchor="center")


class Combo(ctk.CTkFrame):
    """纯只读圆角下拉选择器（完全脱离 CTkComboBox，文本框/箭头统一入口）。"""

    _FG_NORMAL = ("#ffffff", "#262a31")
    _FG_HOVER = ("#f8fafc", "#2d323b")

    def __init__(
        self,
        master,
        *,
        values=(),
        variable=None,
        width=200,
        height=32,
        readonly=True,
        command=None,
        state="normal",
        **kwargs,
    ) -> None:
        self._values = [str(item) for item in values]
        self._variable = None
        self._var_trace = None
        self._command = command
        self._readonly = True
        self._state = "disabled" if str(state).lower() == "disabled" else "normal"
        self._width = width
        self._height = height
        self._hovered = False
        self._select_callbacks: list = []
        font = kwargs.pop("font", None)
        if font is None:
            font = ctk.CTkFont(family="Microsoft YaHei UI", size=12)
        self._font = font
        try:
            font_size = int(self._font.cget("size"))
        except Exception:  # noqa: BLE001
            font_size = 12
        try:
            self._measure_font = tkfont.Font(
                family="Microsoft YaHei UI", size=abs(font_size) or 12
            )
        except Exception:  # noqa: BLE001
            self._measure_font = tkfont.Font(family="Microsoft YaHei UI", size=12)
        frame_kwargs = {
            "width": width,
            "height": height,
            "corner_radius": 8,
            "border_width": 1,
            "fg_color": self._FG_NORMAL,
            "border_color": theme.BORDER,
        }
        if "bg_color" in kwargs:
            frame_kwargs["bg_color"] = kwargs.pop("bg_color")
        kwargs.clear()
        super().__init__(master, **frame_kwargs)
        self.pack_propagate(False)
        self.grid_propagate(False)
        scale = theme.scale_factor()
        self._label = ctk.CTkLabel(
            self,
            text="",
            anchor="w",
            fg_color="transparent",
            text_color=theme.TEXT,
            font=self._font,
        )
        self._label.pack(
            side="left", fill="both", expand=True, padx=(int(10 * scale), 0)
        )
        self._arrow_canvas = tk.Canvas(
            self,
            width=int(22 * scale),
            height=int(22 * scale),
            bg=theme.color(self._FG_NORMAL),
            highlightthickness=0,
            bd=0,
            cursor="hand2",
        )
        self._arrow_canvas.pack(
            side="right",
            padx=(0, int(8 * scale)),
            pady=max(int((height - 22) * scale / 2), 0),
        )
        for widget in (self, self._label, self._arrow_canvas):
            try:
                widget.configure(cursor="hand2")
            except Exception:  # noqa: BLE001
                pass
            widget.bind("<Button-1>", self._on_click, add="+")
            widget.bind("<Enter>", self._on_enter, add="+")
            widget.bind("<Leave>", self._on_leave, add="+")
        self._arrow_canvas.bind(
            "<Configure>", lambda _e: self._draw_arrow(), add="+"
        )

        self._set_variable(variable)
        if variable is None:
            self._value = self._values[0] if self._values else ""
        self._update_label_text()
        self._apply_colors()
        theme.on_change(self._on_theme)
        self.bind("<Destroy>", self._on_destroy, add="+")
        self.bind("<Configure>", self._on_configure, add="+")

    # ---------------------------------------------------------------- 变量/文本

    def _set_variable(self, variable) -> None:
        if self._variable is not None and self._var_trace is not None:
            try:
                self._variable.trace_remove("write", self._var_trace)
            except Exception:  # noqa: BLE001
                pass
            self._var_trace = None
        self._variable = variable
        self._value = ""
        if variable is not None:
            try:
                self._value = str(variable.get())
                self._var_trace = variable.trace_add(
                    "write", self._on_variable_write
                )
            except Exception:  # noqa: BLE001
                self._var_trace = None

    def _on_variable_write(self, *_args) -> None:
        if self._variable is None:
            return
        try:
            self._value = str(self._variable.get())
        except Exception:  # noqa: BLE001
            return
        self._update_label_text()

    def _update_label_text(self) -> None:
        try:
            display = _ellipsize_text(
                self._value, self._measure_font, self._available_text_px()
            )
            self._label.configure(
                text=display,
                text_color=(
                    theme.MUTED if self._state == "disabled" else theme.TEXT
                ),
            )
        except Exception:  # noqa: BLE001
            pass

    def _available_text_px(self) -> int:
        scale = theme.scale_factor()
        try:
            win_w = self.winfo_width()
        except Exception:  # noqa: BLE001
            win_w = 0
        arrow_area = int(46 * scale)
        from_widget = win_w - arrow_area
        by_width = int((self._width - 36) * scale)
        return max(from_widget, by_width)

    def _on_configure(self, event=None) -> None:
        if event is not None and getattr(event, "widget", None) is not self:
            return
        self._update_label_text()

    def get(self) -> str:
        if self._variable is not None:
            try:
                return str(self._variable.get())
            except Exception:  # noqa: BLE001
                pass
        return self._value

    def set(self, value: str) -> None:
        value = "" if value is None else str(value)
        self._value = value
        self._update_label_text()
        if self._variable is not None:
            try:
                if str(self._variable.get()) != value:
                    self._variable.set(value)
            except Exception:  # noqa: BLE001
                pass

    # ---------------------------------------------------------------- 外观

    def _on_theme(self) -> None:
        try:
            self._apply_colors()
        except tk.TclError:
            pass

    def _apply_colors(self) -> None:
        hovered = self._hovered and self._state != "disabled"
        current_fg = self._FG_HOVER if hovered else self._FG_NORMAL
        border = theme.ACCENT if hovered else theme.BORDER
        try:
            self.configure(fg_color=current_fg, border_color=border)
        except Exception:  # noqa: BLE001
            return
        try:
            self._label.configure(
                bg_color=current_fg,
                fg_color="transparent",
                text_color=(
                    theme.MUTED if self._state == "disabled" else theme.TEXT
                ),
            )
        except Exception:  # noqa: BLE001
            pass
        try:
            self._arrow_canvas.configure(
                bg=theme.color(current_fg),
                cursor="arrow" if self._state == "disabled" else "hand2",
            )
        except tk.TclError:
            pass
        self._draw_arrow()

    def _draw_arrow(self) -> None:
        try:
            canvas = self._arrow_canvas
            canvas.delete("chevron")
            w = canvas.winfo_width()
            h = canvas.winfo_height()
            if w <= 1 or h <= 1:
                w = h = int(22 * theme.scale_factor())
            size = max(int(16 * theme.scale_factor()), 14)
            fill = (
                theme.muted()
                if self._state == "disabled"
                else theme.color(theme.TEXT)
            )
            _draw_chevron(
                canvas, w / 2.0, h / 2.0, size, fill, tags=("chevron",)
            )
        except tk.TclError:
            pass

    # ---------------------------------------------------------------- 交互

    def _pointer_inside(self) -> bool:
        try:
            x, y = self.winfo_pointerxy()
            widget = self.winfo_containing(x, y)
            while widget is not None:
                if widget is self:
                    return True
                widget = getattr(widget, "master", None)
        except Exception:  # noqa: BLE001
            pass
        return False

    def _on_enter(self, _event=None) -> None:
        if self._state == "disabled":
            return
        if not self._hovered:
            self._hovered = True
            self._apply_colors()

    def _on_leave(self, _event=None) -> None:
        if self._state == "disabled":
            return
        try:
            self.after(10, self._maybe_unhover)
        except tk.TclError:
            pass

    def _maybe_unhover(self) -> None:
        if self._hovered and not self._pointer_inside():
            self._hovered = False
            try:
                self._apply_colors()
            except tk.TclError:
                pass

    def _on_click(self, _event=None):
        if self._state == "disabled":
            return "break"
        self.toggle_menu()
        return "break"

    def toggle_menu(self) -> None:
        if self._state == "disabled" or not self._values:
            return
        items = [
            (value, lambda v=value: self._dropdown_callback(v))
            for value in self._values
        ]
        DropdownPopup.toggle(
            self,
            items,
            min_width=max(self.winfo_width(), 120),
            align="left",
            selected=self.get(),
        )

    def _open_dropdown_menu(self):
        self.toggle_menu()

    def _dropdown_callback(self, value) -> None:
        value = "" if value is None else str(value)
        self.set(value)
        if self._command is not None:
            self._command(value)
        for callback in list(self._select_callbacks):
            try:
                callback(SimpleNamespace(widget=self))
            except Exception:  # noqa: BLE001
                pass

    # ---------------------------------------------------------------- 兼容 API

    def configure(self, **kwargs):  # noqa: A003
        if "values" in kwargs:
            self._values = [str(item) for item in kwargs.pop("values")]
            if not self._value and self._values and self._variable is None:
                self._value = self._values[0]
                self._update_label_text()
        if "state" in kwargs:
            state = str(kwargs.pop("state")).lower()
            self._state = "disabled" if state == "disabled" else "normal"
            self._hovered = False
            self._apply_colors()
        if "command" in kwargs:
            self._command = kwargs.pop("command")
        if "variable" in kwargs:
            self._set_variable(kwargs.pop("variable"))
            self._update_label_text()
        if "width" in kwargs:
            self._width = kwargs.pop("width")
            try:
                super().configure(width=self._width)
            except Exception:  # noqa: BLE001
                pass
        if "height" in kwargs:
            self._height = kwargs.pop("height")
            try:
                super().configure(height=self._height)
            except Exception:  # noqa: BLE001
                pass
        if "bg_color" in kwargs:
            try:
                super().configure(bg_color=kwargs.pop("bg_color"))
            except Exception:  # noqa: BLE001
                pass
        kwargs.pop("readonly", None)
        allowed = {"fg_color", "border_color", "corner_radius", "border_width"}
        for key in list(kwargs):
            if key not in allowed:
                kwargs.pop(key, None)
        if kwargs:
            try:
                return super().configure(**kwargs)
            except Exception:  # noqa: BLE001
                return None
        return None

    config = configure

    def cget(self, key):
        if key == "values":
            return tuple(self._values)
        if key == "state":
            return self._state
        if key == "variable":
            return self._variable
        if key == "command":
            return self._command
        if key == "width":
            return self._width
        if key == "readonly":
            return True
        try:
            return super().cget(key)
        except Exception:  # noqa: BLE001
            return None

    def bind(self, sequence=None, func=None, add=None):  # noqa: A003
        if sequence == "<<ComboboxSelected>>":
            if func is not None:
                self._select_callbacks.append(func)
            return None
        return super().bind(sequence, func, add=add)

    def _on_destroy(self, event=None) -> None:
        if event is not None and getattr(event, "widget", None) is not self:
            return
        theme.off_change(self._on_theme)
        if self._variable is not None and self._var_trace is not None:
            try:
                self._variable.trace_remove("write", self._var_trace)
            except Exception:  # noqa: BLE001
                pass
            self._var_trace = None


class DropdownButton(ctk.CTkFrame):
    """带矢量下拉箭头的按钮，点击弹出统一圆角下拉菜单。"""

    def __init__(
        self,
        master,
        text: str,
        *,
        items: list[tuple[str, object]],
        accent: bool = False,
        danger: bool = False,
        width: int = 136,
        height: int = 34,
        corner_radius: int = 8,
        font=None,
        **kwargs,
    ) -> None:
        self._items = list(items)
        if danger:
            fg = kwargs.pop("fg_color", "#dc2626")
            hover = kwargs.pop("hover_color", "#b91c1c")
            text_color = kwargs.pop("text_color", "#ffffff")
        elif accent:
            fg = kwargs.pop("fg_color", theme.ACCENT)
            hover = kwargs.pop("hover_color", theme.ACCENT_HOVER)
            text_color = kwargs.pop("text_color", "#ffffff")
        else:
            fg = kwargs.pop("fg_color", ("#f3f4f6", "#2b2f36"))
            hover = kwargs.pop("hover_color", ("#e5e7eb", "#363b43"))
            text_color = kwargs.pop("text_color", theme.TEXT)
        kwargs.pop("command", None)
        self._fg_color = fg
        self._hover_color = hover
        self._text_color = text_color
        self._hovered = False
        self._height = height

        super().__init__(
            master,
            width=width,
            height=height,
            corner_radius=corner_radius,
            fg_color=fg,
            **kwargs,
        )
        self.pack_propagate(False)
        self.grid_propagate(False)
        scale = theme.scale_factor()
        if font is None:
            font = ctk.CTkFont(family="Microsoft YaHei UI", size=12)
        self._label = ctk.CTkLabel(
            self,
            text=text,
            fg_color="transparent",
            text_color=text_color,
            anchor="w",
            font=font,
        )
        self._label.pack(
            side="left", fill="both", expand=True, padx=(int(12 * scale), 0)
        )
        self._arrow_canvas = tk.Canvas(
            self,
            width=int(18 * scale),
            height=int(18 * scale),
            bg=theme.color(fg),
            highlightthickness=0,
            bd=0,
            cursor="hand2",
        )
        self._arrow_canvas.pack(
            side="right",
            padx=(0, int(8 * scale)),
            pady=max(int((height - 18) * scale / 2), 0),
        )
        for widget in (self, self._label, self._arrow_canvas):
            try:
                widget.configure(cursor="hand2")
            except Exception:  # noqa: BLE001
                pass
            widget.bind("<Button-1>", self._on_click, add="+")
            widget.bind("<Enter>", self._on_enter, add="+")
            widget.bind("<Leave>", self._on_leave, add="+")
        self._arrow_canvas.bind("<Configure>", lambda _e: self._redraw_arrow(), add="+")
        theme.on_change(self._on_theme)
        self._apply_colors()
        self.bind("<Destroy>", self._on_destroy, add="+")

    def _on_destroy(self, event) -> None:
        if event.widget is self:
            theme.off_change(self._on_theme)

    def _on_theme(self) -> None:
        try:
            self._apply_colors()
        except tk.TclError:
            pass

    def _pointer_inside(self) -> bool:
        try:
            x, y = self.winfo_pointerxy()
            widget = self.winfo_containing(x, y)
            while widget is not None:
                if widget is self:
                    return True
                widget = getattr(widget, "master", None)
        except Exception:  # noqa: BLE001
            pass
        return False

    def _apply_colors(self) -> None:
        current = self._hover_color if self._hovered else self._fg_color
        try:
            self.configure(fg_color=current)
            self._label.configure(bg_color=current)
        except tk.TclError:
            return
        try:
            self._arrow_canvas.configure(bg=theme.color(current))
        except tk.TclError:
            return
        self._redraw_arrow()

    def _redraw_arrow(self) -> None:
        try:
            canvas = self._arrow_canvas
            canvas.delete("chevron")
            w = canvas.winfo_width()
            h = canvas.winfo_height()
            if w <= 1 or h <= 1:
                w = int(18 * theme.scale_factor())
                h = w
            fill = theme.color(self._text_color)
            _draw_chevron(
                canvas,
                w / 2.0,
                h / 2.0,
                max(int(16 * theme.scale_factor()), 14),
                fill,
                tags=("chevron",),
            )
        except tk.TclError:
            pass

    def _on_enter(self, _event=None) -> None:
        if not self._hovered:
            self._hovered = True
            self._apply_colors()

    def _on_leave(self, _event=None) -> None:
        try:
            self.after(10, self._maybe_unhover)
        except tk.TclError:
            pass

    def _maybe_unhover(self) -> None:
        if self._hovered and not self._pointer_inside():
            self._hovered = False
            try:
                self._apply_colors()
            except tk.TclError:
                pass

    def _on_click(self, _event=None):
        self.toggle_menu()
        return "break"

    def toggle_menu(self) -> None:
        DropdownPopup.toggle(
            self,
            self._items,
            min_width=max(self.winfo_width(), 168),
            align="right",
        )


class Card(ctk.CTkFrame):
    """带标题的卡片容器；真正的控件放进 ``card.body``。可传 header_factory 在右上角放按钮。"""

    def __init__(self, master, title: str, *, header_factory=None, **kwargs) -> None:
        if "bg_color" not in kwargs:
            master_is_ctk = ctk is not None and isinstance(
                master, (ctk.CTkBaseClass, ctk.CTk, ctk.CTkToplevel)
            )
            if not master_is_ctk:
                kwargs["bg_color"] = theme.BG
        kwargs.setdefault("corner_radius", 10)
        kwargs.setdefault("fg_color", theme.CARD)
        kwargs.setdefault("border_width", 1)
        kwargs.setdefault("border_color", theme.BORDER)
        super().__init__(master, **kwargs)
        self.columnconfigure(0, weight=1)
        self.rowconfigure(1, weight=1)
        header = ctk.CTkFrame(self, fg_color="transparent")
        header.grid(row=0, column=0, sticky="ew", padx=14, pady=(10, 4))
        header.columnconfigure(0, weight=1)
        ctk.CTkLabel(
            header,
            text=title,
            anchor="w",
            text_color=theme.MUTED,
            font=ctk.CTkFont(family="Microsoft YaHei UI", size=12),
        ).grid(row=0, column=0, sticky="w")
        if header_factory is not None:
            right = header_factory(header)
            if right is not None:
                right.grid(row=0, column=1, sticky="e")
        self.body = ctk.CTkFrame(self, fg_color="transparent")
        self.body.grid(row=1, column=0, sticky="nsew", padx=10, pady=(0, 10))
        self.body.columnconfigure(0, weight=1)


def label(master, text: str = "", *, muted: bool = False, **kwargs) -> ctk.CTkLabel:
    kwargs.setdefault("anchor", "w")
    kwargs.setdefault("justify", "left")
    if "text" not in kwargs and "textvariable" not in kwargs:
        kwargs["text"] = text
    kwargs.setdefault("text_color", theme.MUTED if muted else theme.TEXT)
    kwargs.setdefault("font", ctk.CTkFont(family="Microsoft YaHei UI", size=12))
    return ctk.CTkLabel(master, **kwargs)


def button(master, text: str, command, *, accent: bool = False, danger: bool = False, **kwargs) -> ctk.CTkButton:
    kwargs.setdefault("corner_radius", 8)
    kwargs.setdefault("height", 34)
    kwargs.setdefault("font", ctk.CTkFont(family="Microsoft YaHei UI", size=12))
    if danger:
        kwargs.setdefault("fg_color", "#dc2626")
        kwargs.setdefault("hover_color", "#b91c1c")
        kwargs.setdefault("text_color", "#ffffff")
    elif accent:
        kwargs.setdefault("fg_color", theme.ACCENT)
        kwargs.setdefault("hover_color", theme.ACCENT_HOVER)
        kwargs.setdefault("text_color", "#ffffff")
    else:
        kwargs.setdefault("fg_color", ("#f3f4f6", "#2b2f36"))
        kwargs.setdefault("hover_color", ("#e5e7eb", "#363b43"))
        kwargs.setdefault("text_color", theme.TEXT)
    return ctk.CTkButton(master, text=text, command=command, **kwargs)


def close_later(window, delay: int = 120) -> None:
    """先隐藏、稍后再销毁，避开 CTkButton 悬停回调撞上已销毁控件。"""
    try:
        window._closing = True
    except Exception:  # noqa: BLE001
        pass
    grab_release = getattr(window, "grab_release", None)
    if callable(grab_release):
        try:
            grab_release()
        except Exception:  # noqa: BLE001
            pass
    try:
        window.withdraw()
    except Exception:  # noqa: BLE001
        pass
    try:
        window.after(delay, window.destroy)
    except Exception:  # noqa: BLE001
        try:
            window.destroy()
        except Exception:  # noqa: BLE001
            pass


def settings_row(parent, title: str, subtitle: str = "", control_factory=None, **kwargs):
    """统一的设置行：左边标题/说明，右边控件。

    用轻量 tk.Frame 做纯排版容器，大幅降低滚动区子窗口数，减少滑动残影。
    """
    is_card_child = isinstance(getattr(parent, "master", None), Card)
    bg_token = theme.CARD if is_card_child else theme.BG

    row = tk.Frame(parent, highlightthickness=0, bd=0)
    row.pack(fill="x", padx=14, pady=7)
    theme.tag_surface(row, bg_token)

    # 先 pack 右侧控件，确保无论左侧路径/说明有多长，右侧按钮永远不会被挤出可视区
    if control_factory is not None:
        control = control_factory(row)
        theme.bind_bg_token(control, bg_token)
        control.pack(side="right", padx=(14, 0))

    text = tk.Frame(row, highlightthickness=0, bd=0)
    text.pack(side="left", fill="x", expand=True)
    theme.tag_surface(text, bg_token)
    title_lbl = tk.Label(
        text,
        text=title,
        anchor="w",
        justify="left",
        bd=0,
        highlightthickness=0,
        font=("Microsoft YaHei UI", 10),
    )
    theme.tag_surface(title_lbl, bg_token, fg_token=theme.TEXT)
    title_lbl.pack(fill="x")
    sub_lbl = None
    wrap_px = int(420 * theme.scale_factor())
    if isinstance(subtitle, tk.StringVar):
        sub_lbl = tk.Label(
            text,
            textvariable=subtitle,
            anchor="w",
            justify="left",
            wraplength=wrap_px,
            bd=0,
            highlightthickness=0,
            font=("Microsoft YaHei UI", 9),
        )
        theme.tag_surface(sub_lbl, bg_token, fg_token=theme.MUTED)
        sub_lbl.pack(fill="x", pady=(2, 0))
    elif subtitle:
        sub_lbl = tk.Label(
            text,
            text=subtitle,
            anchor="w",
            justify="left",
            wraplength=wrap_px,
            bd=0,
            highlightthickness=0,
            font=("Microsoft YaHei UI", 9),
        )
        theme.tag_surface(sub_lbl, bg_token, fg_token=theme.MUTED)
        sub_lbl.pack(fill="x", pady=(2, 0))
    if sub_lbl is not None:
        def _sync_wrap(event, lbl=sub_lbl) -> None:
            avail = max(int(event.width) - 8, 120)
            try:
                if abs(int(lbl.cget("wraplength")) - avail) > 4:
                    lbl.configure(wraplength=avail)
            except (tk.TclError, ValueError):
                pass

        text.bind("<Configure>", _sync_wrap, add="+")
    return row


_ACTIVE_DIALOGS: list["Dialog"] = []
_DIALOG_OBSERVED_ROOTS: set[int] = set()


def _install_dialog_owner_observers(owner) -> None:
    """给对话框所属顶层窗口安装一次常驻 <Unmap>/<Map> 监听。"""
    if owner is None:
        return
    try:
        key = owner.winfo_id()
    except Exception:  # noqa: BLE001
        return
    if key in _DIALOG_OBSERVED_ROOTS:
        return
    _DIALOG_OBSERVED_ROOTS.add(key)
    try:
        owner.bind("<Unmap>", _on_dialog_owner_unmap, add="+")
        owner.bind("<Map>", _on_dialog_owner_map, add="+")
    except Exception:  # noqa: BLE001
        pass


def _on_dialog_owner_unmap(event=None) -> None:
    owner = getattr(event, "widget", None)
    if owner is None:
        return
    try:
        key = owner.winfo_id()
    except Exception:  # noqa: BLE001
        return
    if key not in _DIALOG_OBSERVED_ROOTS:
        return
    try:
        if owner.state() != "iconic":
            return
    except Exception:  # noqa: BLE001
        return
    for dlg in list(_ACTIVE_DIALOGS):
        try:
            if dlg._owner is not owner:
                continue
            if not dlg.winfo_exists():
                continue
            if owner.grab_current() is dlg:
                tk.Toplevel.grab_release(dlg)
        except Exception:  # noqa: BLE001
            continue


def _restore_owner_dialogs(owner) -> None:
    if owner is None:
        return
    alive: list["Dialog"] = []
    for dlg in list(_ACTIVE_DIALOGS):
        try:
            if not dlg.winfo_exists():
                continue
        except Exception:  # noqa: BLE001
            continue
        alive.append(dlg)
    _ACTIVE_DIALOGS[:] = alive
    try:
        if not owner.winfo_exists():
            return
        if owner.state() == "iconic":
            return
    except Exception:  # noqa: BLE001
        return
    matched: list["Dialog"] = []
    for dlg in list(_ACTIVE_DIALOGS):
        try:
            if dlg._owner is not owner:
                continue
            if not getattr(dlg, "_revealed", False):
                continue
            if getattr(dlg, "_closing", False):
                continue
            matched.append(dlg)
        except Exception:  # noqa: BLE001
            continue
    for dlg in matched:
        try:
            from gelauncher.ui import winframe

            needs_recenter = getattr(dlg, "_needs_recenter", False)
            if not needs_recenter:
                try:
                    dx, dy = dlg.winfo_x(), dlg.winfo_y()
                    dw, dh = dlg.winfo_width(), dlg.winfo_height()
                    sw, sh = dlg.winfo_screenwidth(), dlg.winfo_screenheight()
                    if (
                        dx < -10000
                        or dy < -10000
                        or dx + 40 < 0
                        or dy + 40 < 0
                        or dx >= sw
                        or dy >= sh
                        or (dw > 0 and dx + dw <= 0)
                        or (dh > 0 and dy + dh <= 0)
                    ):
                        needs_recenter = True
                except Exception:  # noqa: BLE001
                    needs_recenter = False
            if needs_recenter:
                try:
                    dlg._needs_recenter = False
                    dlg.center_on_parent()
                except Exception:  # noqa: BLE001
                    pass
            winframe.ensure_window_visible_enabled(dlg)
            dlg.withdraw()
            dlg.deiconify()
            dlg.lift()
            sync = getattr(dlg, "_sync_dwm_callback", None)
            if callable(sync):
                sync()
        except Exception:  # noqa: BLE001
            continue
    modal_target = None
    for dlg in matched:
        if getattr(dlg, "_wants_modal", False):
            modal_target = dlg
    if modal_target is not None:
        try:
            if modal_target.winfo_exists():
                tk.Toplevel.grab_set(modal_target)
                modal_target.focus_set()
        except Exception:  # noqa: BLE001
            pass


def _on_dialog_owner_map(event=None) -> None:
    owner = getattr(event, "widget", None)
    if owner is None:
        return
    try:
        key = owner.winfo_id()
    except Exception:  # noqa: BLE001
        return
    if key not in _DIALOG_OBSERVED_ROOTS:
        return
    try:
        if owner.state() == "iconic":
            return
    except Exception:  # noqa: BLE001
        return
    try:
        owner.after_idle(lambda o=owner: _restore_owner_dialogs(o))
    except Exception:  # noqa: BLE001
        pass


class Dialog(ctk.CTkToplevel):
    """所有对话框的基类：禁用 CTk 自带标题栏闪烁/抢焦点黑魔法，离屏居中着色后再显示。"""

    # 关键：关闭 CTkToplevel._windows_set_titlebar_color 的 withdraw/after(5)/after(10) 机制，
    # 否则 resizable(False, False) 会在 10ms 后把刚打开的弹窗再次 withdraw 导致 grab_set 死锁！
    # 我们的标题栏配色和圆角由 winframe.sync_window_theme 统一接管。
    _deactivate_windows_window_header_manipulation = True

    def __init__(self, master=None, **kwargs) -> None:
        owner = (
            master.winfo_toplevel()
            if (master is not None and hasattr(master, "winfo_toplevel"))
            else master
        )
        kwargs.setdefault("fg_color", theme.BG)
        super().__init__(master, **kwargs)
        self._owner = owner
        self._wants_modal = False
        self._needs_recenter = False
        _ACTIVE_DIALOGS.append(self)
        if owner is not None:
            _install_dialog_owner_observers(owner)
            try:
                if owner.state() == "iconic" or not owner.winfo_viewable():
                    self._needs_recenter = True
            except Exception:  # noqa: BLE001
                pass
        try:
            self.withdraw()
            tk.Toplevel.configure(self, bg=theme.color(theme.BG))
        except tk.TclError:
            pass
        try:
            theme.apply_window_icon(self)
        except Exception:  # noqa: BLE001 - 图标只是装饰
            pass

        def _sync_dwm() -> None:
            try:
                tk.Toplevel.configure(self, bg=theme.color(theme.BG))
            except tk.TclError:
                pass
            try:
                from gelauncher.ui import winframe

                winframe.sync_window_theme(
                    self,
                    theme.color(theme.TITLEBAR),
                    theme.color(theme.BORDER),
                    theme.dark(),
                )
            except Exception:  # noqa: BLE001
                pass
            try:
                theme.sync_tree(self)
            except Exception:  # noqa: BLE001
                pass

        self._sync_dwm_callback = _sync_dwm
        self._revealed = False
        theme.on_change(_sync_dwm)

        def _on_destroy(event=None) -> None:
            if event is not None and getattr(event, "widget", None) is not self:
                return
            theme.off_change(_sync_dwm)
            try:
                _ACTIVE_DIALOGS.remove(self)
            except ValueError:
                pass

        self._on_theme_destroy = _on_destroy
        self.bind("<Destroy>", _on_destroy, add="+")
        self.after_idle(self._reveal_dialog)

    def transient(self, master=None):  # noqa: A003
        if master is not None and hasattr(master, "winfo_toplevel"):
            master = master.winfo_toplevel()
        return super().transient(master)

    def grab_set(self) -> None:
        self._wants_modal = True
        owner = getattr(self, "_owner", None)
        if owner is not None:
            try:
                if owner.state() == "iconic":
                    return
            except Exception:  # noqa: BLE001
                pass
        super().grab_set()

    def grab_release(self) -> None:
        self._wants_modal = False
        try:
            super().grab_release()
        except Exception:  # noqa: BLE001
            pass

    def destroy(self) -> None:
        try:
            _ACTIVE_DIALOGS.remove(self)
        except ValueError:
            pass
        try:
            if self.grab_current() is self:
                tk.Toplevel.grab_release(self)
        except Exception:  # noqa: BLE001
            pass
        super().destroy()
        owner = getattr(self, "_owner", None)
        if owner is None:
            return
        try:
            if not owner.winfo_exists() or owner.state() == "iconic":
                return
        except Exception:  # noqa: BLE001
            return
        target = None
        for dlg in list(_ACTIVE_DIALOGS):
            try:
                if dlg._owner is not owner or not dlg.winfo_exists():
                    continue
            except Exception:  # noqa: BLE001
                continue
            if getattr(dlg, "_wants_modal", False):
                target = dlg
        if target is not None:
            try:
                tk.Toplevel.grab_set(target)
            except Exception:  # noqa: BLE001
                pass

    def _reveal_dialog(self) -> None:
        if self._revealed:
            return
        self._revealed = True
        try:
            if not self.winfo_exists():
                return
        except tk.TclError:
            return
        try:
            owner = getattr(self, "_owner", None)
            if owner is not None and (
                owner.state() == "iconic" or not owner.winfo_viewable()
            ):
                self._needs_recenter = True
        except Exception:  # noqa: BLE001
            pass
        try:
            self.update_idletasks()
            self.center_on_parent()
            self._sync_dwm_callback()
            self.deiconify()
            self.lift()
            self.update_idletasks()
            self._sync_dwm_callback()
        except tk.TclError:
            pass

    def center_on_parent(self) -> None:
        try:
            self.update_idletasks()
            # 用 CTk 真实缩放后的目标宽高（并与 reqwidth/reqheight 取较大值），
            # 绝不读 withdraw 期间过期的 winfo_width()（会停在默认 200x200 导致严重偏心）
            cw = getattr(self, "_current_width", 0) or 0
            ch = getattr(self, "_current_height", 0) or 0
            scaled_w = int(self._apply_window_scaling(cw)) if cw > 0 else 0
            scaled_h = int(self._apply_window_scaling(ch)) if ch > 0 else 0
            screen_w = self.winfo_screenwidth()
            screen_h = self.winfo_screenheight()
            width = min(max(scaled_w, self.winfo_reqwidth(), 1), max(screen_w - 24, 1))
            height = min(max(scaled_h, self.winfo_reqheight(), 1), max(screen_h - 60, 1))
            parent = self.master
            root = parent.winfo_toplevel() if hasattr(parent, "winfo_toplevel") else parent
            px, py = root.winfo_rootx(), root.winfo_rooty()
            pw, ph = root.winfo_width(), root.winfo_height()
            try:
                state = root.state()
                viewable = bool(root.winfo_viewable())
            except Exception:  # noqa: BLE001
                state, viewable = "", False
            if (
                state == "iconic"
                or not viewable
                or pw <= 1
                or ph <= 1
                or px < -10000
                or py < -10000
            ):
                px, py = 0, 0
                pw, ph = screen_w, screen_h
            x = px + (pw - width) // 2
            y = py + (ph - height) // 2
            x = max(12, min(x, max(screen_w - width - 12, 12)))
            y = max(12, min(y, max(screen_h - height - 48, 12)))
            tk.Toplevel.geometry(self, f"{width}x{height}+{x}+{y}")
        except Exception:  # noqa: BLE001 - 居中失败不影响功能
            pass
