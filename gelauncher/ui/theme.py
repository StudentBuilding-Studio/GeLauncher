"""外观/主题入口：CustomTkinter 的初始化、配色和深浅色切换。

只在这里决定"用什么窗口/什么主题"，其它模块不直接 import customtkinter。
颜色用 (浅色, 深色) 二元组定义，CTk 控件可直接吃二元组自动切换；
Canvas/ttk 这种只认单一颜色的地方用 color() 解析当前模式。
"""

from __future__ import annotations

import tkinter as tk

try:
    import customtkinter as ctk
except Exception:  # noqa: BLE001 - 没装就退回普通 Tk
    ctk = None

MODE_SYSTEM = "system"
MODE_LIGHT = "light"
MODE_DARK = "dark"

MODE_LABELS = {"跟随系统": MODE_SYSTEM, "浅色": MODE_LIGHT, "深色": MODE_DARK}

ACCENT = "#2563eb"
ACCENT_HOVER = "#1d4ed8"
DANGER = "#dc2626"
DANGER_HOVER = "#b91c1c"

TITLEBAR = ("#e4e7ec", "#1c1f24")
SIDEBAR = ("#eceff3", "#16181c")
SURFACE = SIDEBAR
BG = ("#f4f6f8", "#111315")
CARD = ("#ffffff", "#1f2228")
TEXT = ("#1a1a1a", "#f2f2f2")
MUTED = ("#6b7280", "#9aa4b2")
BORDER = ("#d8dde4", "#323740")

ROW_BG = ("#f8fafc", "#262a31")
ROW_ALT = ("#f3f6fa", "#22262c")
ROW_HOVER = ("#eaf0f6", "#313640")
ROW_SELECTED = ("#dbeafe", "#1e3a5f")

_current_mode = MODE_SYSTEM
_listeners: list = []
_ttk_root = None
_ui_root = None
_SCALE_CACHE: float | None = None


def available() -> bool:
    return ctk is not None


def is_ctk(root) -> bool:
    return ctk is not None and isinstance(root, ctk.CTk)


def _icon_path() -> str | None:
    import sys
    from pathlib import Path

    candidates = []
    if getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS"):
        candidates.append(Path(sys._MEIPASS) / "GeLauncher.ico")
    repo = Path(__file__).resolve().parents[2]
    candidates.append(repo / "packaging" / "GeLauncher.ico")
    candidates.append(repo / "GeLauncher.ico")
    for item in candidates:
        if item.is_file():
            return str(item)
    return None


def apply_window_icon(root) -> None:
    """设置窗口图标。

    注意：Windows 上 tk 的 iconphoto 对带 alpha 的 PNG 处理很差
    （透明区域会变成白色噪点），所以这里用 ico + iconbitmap；
    ico 里已经包含 16~256 全套尺寸，系统会按 DPI 取合适的那帧。
    """
    path = _icon_path()
    if path is None:
        return
    try:
        root.iconbitmap(default=path)
        # CustomTkinter 在 after(200) 时会检查这个标志，
        # 不置位的话它会用自带图标覆盖掉我们的
        try:
            root._iconbitmap_method_called = True
        except Exception:  # noqa: BLE001
            pass
        # 任务栏/Alt+Tab 用系统真实尺寸重新加载一次，避免小图放大
        try:
            from gelauncher.ui.winframe import apply_hicon

            root.after(150, lambda: apply_hicon(root, path))
        except Exception:  # noqa: BLE001
            pass
    except Exception:  # noqa: BLE001 - 非 Windows/缺 ico 时忽略
        pass


def _fix_default_font() -> None:
    """CustomTkinter 默认字体是 Roboto，Windows 没装会回退成衬线字体。"""
    if ctk is None:
        return
    try:
        ctk.ThemeManager.theme["CTkFont"]["family"] = "Microsoft YaHei UI"
        ctk.ThemeManager.theme["CTkFont"]["size"] = 13
    except Exception:  # noqa: BLE001
        pass


def make_root() -> tk.Tk:
    global _ui_root
    if ctk is None:
        root = tk.Tk()
        _ui_root = root
        apply_window_icon(root)
        return root
    _fix_default_font()
    ctk.set_appearance_mode(_current_mode)
    ctk.set_default_color_theme("blue")
    root = ctk.CTk()
    _ui_root = root
    apply_window_icon(root)
    # CTk 在 after(200) 里还有一次标题栏图标处理，500ms 后再兜一遍，
    # 确保最终显示的是我们的图标（而不是它自带的占位图标）
    root.after(500, lambda: apply_window_icon(root))
    return root


def set_mode(mode: str) -> None:
    """切换主题（system/light/dark），立即应用到所有已注册的界面。"""
    global _current_mode
    _current_mode = mode if mode in (MODE_SYSTEM, MODE_LIGHT, MODE_DARK) else MODE_SYSTEM
    if ctk is not None:
        _fix_default_font()
        ctk.set_appearance_mode(_current_mode)

    def _refresh() -> None:
        if _ui_root is not None:
            try:
                sync_tree(_ui_root)
            except Exception:  # noqa: BLE001
                pass
        for callback in list(_listeners):
            try:
                callback()
            except Exception:  # noqa: BLE001 - 单个界面出错不影响其它
                pass
        if _ttk_root is not None:
            _apply_ttk_style()
            try:
                _ttk_root.update_idletasks()
            except Exception:  # noqa: BLE001
                pass

    # 先同步刷一遍全部控件树与监听者，再在空闲/120ms 后补刷，
    # 应对 CTk 与 darkdetect 的异步外观模式切换。
    _refresh()
    if _ui_root is not None:
        try:
            _ui_root.after_idle(_refresh)
            _ui_root.after(120, _refresh)
        except Exception:  # noqa: BLE001
            pass


def tag_surface(widget, bg_token, *, fg_token=None) -> None:
    """给原生 tk 控件标记语义表面色，并立即按当前主题应用到 bg/fg。"""
    try:
        widget._theme_bg_token = bg_token
        if fg_token is not None:
            widget._theme_fg_token = fg_token
    except Exception:  # noqa: BLE001
        pass
    try:
        options = {"bg": color(bg_token)}
        if fg_token is not None:
            options["fg"] = color(fg_token)
        widget.configure(**options)
    except Exception:  # noqa: BLE001
        try:
            widget.configure(bg=color(bg_token))
        except Exception:  # noqa: BLE001
            pass


def _is_color_pair(value) -> bool:
    return (
        isinstance(value, (tuple, list))
        and len(value) == 2
        and all(isinstance(item, str) and item != "transparent" for item in value)
    )


def bind_bg_token(widget, bg_token) -> None:
    """递归修复 CTk 控件从原生 tk 容器缓存下来的单色 bg_color。"""
    if widget is None:
        return
    is_ctk_widget = ctk is not None and isinstance(widget, ctk.CTkBaseClass)
    if is_ctk_widget:
        try:
            current_bg = getattr(widget, "_bg_color", None)
            parent = getattr(widget, "master", None)
            parent_is_native = parent is not None and not isinstance(
                parent, ctk.CTkBaseClass
            )
            if (
                isinstance(current_bg, str)
                and current_bg != "transparent"
            ) or (current_bg == "transparent" and parent_is_native):
                widget.configure(bg_color=bg_token)
        except Exception:  # noqa: BLE001
            pass
        child_bg = bg_token
        if isinstance(widget, ctk.CTkFrame):
            fg = getattr(widget, "_fg_color", None)
            if _is_color_pair(fg):
                child_bg = fg
        try:
            children = widget.winfo_children()
        except Exception:  # noqa: BLE001
            return
        for child in children:
            bind_bg_token(child, child_bg)
        return
    try:
        children = widget.winfo_children()
    except Exception:  # noqa: BLE001
        return
    for child in children:
        bind_bg_token(child, bg_token)


def sync_tree(root) -> None:
    """递归刷新整棵控件树（含 grid_remove 隐藏的页面）的主题色。"""
    if root is None:
        return

    def _walk(widget, inherited_bg):
        if getattr(widget, "_theme_fixed_bg", False):
            return
        is_ctk_widget = ctk is not None and isinstance(widget, ctk.CTkBaseClass)
        bg_token = getattr(widget, "_theme_bg_token", None)
        if bg_token is not None and not is_ctk_widget:
            try:
                options = {"bg": color(bg_token)}
                fg_token = getattr(widget, "_theme_fg_token", None)
                if fg_token is not None:
                    options["fg"] = color(fg_token)
                widget.configure(**options)
            except Exception:  # noqa: BLE001
                pass
            inherited_bg = bg_token
        elif is_ctk_widget:
            try:
                current_bg = getattr(widget, "_bg_color", None)
                if _is_color_pair(inherited_bg) and isinstance(current_bg, str):
                    widget.configure(bg_color=inherited_bg)
            except Exception:  # noqa: BLE001
                pass
            if isinstance(widget, ctk.CTkFrame):
                try:
                    fg = getattr(widget, "_fg_color", None)
                    if _is_color_pair(fg):
                        inherited_bg = fg
                except Exception:  # noqa: BLE001
                    pass
        try:
            children = widget.winfo_children()
        except Exception:  # noqa: BLE001
            return
        for child in children:
            _walk(child, inherited_bg)

    try:
        _walk(root, None)
    except Exception:  # noqa: BLE001
        pass
    try:
        from gelauncher.ui import winframe

        winframe.sync_window_theme(
            root, color(TITLEBAR), color(BORDER), dark()
        )
    except Exception:  # noqa: BLE001
        pass


def register_root(root) -> None:
    """登记主窗口引用，确保 set_mode / sync_tree 始终能遍历整棵控件树。"""
    global _ui_root
    if root is not None:
        _ui_root = root


def set_initial(mode: str) -> None:
    global _current_mode
    _current_mode = mode if mode in (MODE_SYSTEM, MODE_LIGHT, MODE_DARK) else MODE_SYSTEM
    if ctk is not None:
        _fix_default_font()
        ctk.set_appearance_mode(_current_mode)


def current_mode() -> str:
    return _current_mode


def dark() -> bool:
    if ctk is not None:
        try:
            return ctk.get_appearance_mode().lower() == "dark"
        except Exception:  # noqa: BLE001
            pass
    return _current_mode == MODE_DARK


def color(value) -> str:
    """(浅, 深) 二元组 → 当前模式下的单色。"""
    if isinstance(value, (tuple, list)):
        return value[1] if dark() else value[0]
    return value


def on_change(callback) -> None:
    _listeners.append(callback)


def off_change(callback) -> None:
    try:
        _listeners.remove(callback)
    except ValueError:
        pass


def bg() -> str:
    return color(BG)


def card() -> str:
    return color(CARD)


def text_color() -> str:
    return color(TEXT)


def muted() -> str:
    return color(MUTED)


def border() -> str:
    return color(BORDER)


def scale_factor() -> float:
    global _SCALE_CACHE
    if _SCALE_CACHE is None:
        try:
            from .dpi import system_dpi

            _SCALE_CACHE = max(1.0, system_dpi() / 96.0)
        except Exception:  # noqa: BLE001
            _SCALE_CACHE = 1.0
    return _SCALE_CACHE


def style_ttk(root) -> None:
    """把 ttk 控件的颜色调成和当前主题一致（页面里还有不少 ttk 控件）。"""
    global _ttk_root
    _ttk_root = root
    _apply_ttk_style()


def _apply_ttk_style() -> None:
    from tkinter import ttk

    root = _ttk_root
    if root is None:
        return
    try:
        import tkinter.font as tkfont

        linespace = tkfont.nametofont("TkDefaultFont").metrics("linespace")
    except Exception:  # noqa: BLE001
        linespace = 20

    background = bg()
    card_bg = card()
    foreground = text_color()
    muted_color = muted()
    border_color = border()

    style = ttk.Style(root)
    try:
        style.theme_use("clam")
    except tk.TclError:
        pass
    style.configure(".", background=background, foreground=foreground, fieldbackground=card_bg)
    style.configure("TFrame", background=background)
    style.configure("TLabel", background=background, foreground=foreground)
    style.configure("TLabelframe", background=background, bordercolor=border_color)
    style.configure("TLabelframe.Label", background=background, foreground=muted_color)
    style.configure("TButton", padding=(12, 6))
    # clam 的下拉/数值框箭头默认用深色，深色主题下几乎看不见
    style.configure(
        "TCombobox",
        fieldbackground=card_bg,
        background=card_bg,
        foreground=foreground,
        arrowcolor=foreground,
        arrowsize=12,
    )
    style.map(
        "TCombobox",
        fieldbackground=[("readonly", card_bg)],
        foreground=[("readonly", foreground)],
        arrowcolor=[("active", ACCENT), ("pressed", ACCENT)],
    )
    style.configure(
        "TSpinbox",
        fieldbackground=card_bg,
        background=card_bg,
        foreground=foreground,
        arrowcolor=foreground,
        arrowsize=12,
    )
    style.map(
        "TSpinbox",
        fieldbackground=[("readonly", card_bg)],
        foreground=[("readonly", foreground)],
        arrowcolor=[("active", ACCENT), ("pressed", ACCENT)],
    )
    style.configure(
        "Treeview", background=card_bg, fieldbackground=card_bg, rowheight=int(linespace * 1.6)
    )
    style.configure(
        "Treeview.Heading", background=background, foreground=muted_color, relief="flat"
    )
    style.map(
        "Treeview",
        background=[("selected", color(ROW_SELECTED))],
        foreground=[("selected", foreground)],
    )
    style.configure("Accent.TButton", background=ACCENT, foreground="#ffffff", padding=(14, 8))
    style.map(
        "Accent.TButton",
        background=[("active", ACCENT_HOVER), ("pressed", ACCENT_HOVER)],
        foreground=[("disabled", "#e5e7eb")],
    )
    style.configure(
        "Danger.TButton", background=DANGER, foreground="#ffffff", padding=(12, 8)
    )
    style.map(
        "Danger.TButton",
        background=[("active", DANGER_HOVER), ("pressed", "#991b1b")],
        foreground=[("disabled", "#f3f4f6")],
    )
    style.configure("Nav.TButton", anchor="w", padding=(12, 8))
    style.configure(
        "Status.TLabel", background=background, foreground=muted_color, padding=(4, 4)
    )
