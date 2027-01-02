"""去掉系统标题栏，但保留窗口边框（可缩放、任务栏、贴边分屏）。

自定义标题栏由 ui/titlebar.py 负责绘制。
"""

from __future__ import annotations

import sys
import tkinter as tk


def _hex_to_colorref(hex_color: str) -> int:
    """将 #RRGGBB 转为 Windows COLORREF (0x00BBGGRR)。"""
    value = str(hex_color).strip().lstrip("#")
    if len(value) != 6:
        return 0
    try:
        r = int(value[0:2], 16)
        g = int(value[2:4], 16)
        b = int(value[4:6], 16)
    except ValueError:
        return 0
    return (b << 16) | (g << 8) | r


def _main_hwnd(root, user32, wintypes, ctypes) -> int:
    """取窗口顶层 HWND，并给 GetParent 声明严格的 64 位安全原型。"""
    target = root
    try:
        target = root.winfo_toplevel()
    except Exception:  # noqa: BLE001
        pass
    try:
        hwnd = int(target.wm_frame(), 16)
        if hwnd:
            return hwnd
    except Exception:  # noqa: BLE001
        pass
    try:
        wid = int(target.winfo_id())
    except Exception:  # noqa: BLE001
        return 0
    if not wid:
        return 0
    try:
        user32.GetParent.argtypes = [wintypes.HWND]
        user32.GetParent.restype = wintypes.HWND
        parent = user32.GetParent(wintypes.HWND(wid))
        return int(parent or wid)
    except Exception:  # noqa: BLE001
        return wid


def sync_window_theme(
    root, titlebar_hex: str, border_hex: str, is_dark: bool
) -> None:
    """同步 DWM 深色标题栏、Win11 圆角、标题栏与边框颜色。"""
    if sys.platform != "win32":
        return
    try:
        import ctypes
        from ctypes import wintypes

        user32 = ctypes.windll.user32
        dwmapi = ctypes.windll.dwmapi
        dwmapi.DwmSetWindowAttribute.argtypes = [
            wintypes.HWND,
            wintypes.DWORD,
            ctypes.c_void_p,
            wintypes.DWORD,
        ]
        dwmapi.DwmSetWindowAttribute.restype = ctypes.c_long

        hwnd = _main_hwnd(root, user32, wintypes, ctypes)
        if not hwnd:
            return

        def _set_int(attribute: int, value: int) -> None:
            try:
                data = ctypes.c_int(value)
                dwmapi.DwmSetWindowAttribute(
                    wintypes.HWND(hwnd),
                    wintypes.DWORD(attribute),
                    ctypes.byref(data),
                    ctypes.sizeof(data),
                )
            except Exception:  # noqa: BLE001 - Win10 等不支持该属性时忽略
                pass

        def _set_color(attribute: int, hex_color: str) -> None:
            try:
                data = wintypes.DWORD(_hex_to_colorref(hex_color))
                dwmapi.DwmSetWindowAttribute(
                    wintypes.HWND(hwnd),
                    wintypes.DWORD(attribute),
                    ctypes.byref(data),
                    ctypes.sizeof(data),
                )
            except Exception:  # noqa: BLE001
                pass

        _set_int(20, 1 if is_dark else 0)  # DWMWA_USE_IMMERSIVE_DARK_MODE
        _set_int(33, 2)  # DWMWA_WINDOW_CORNER_PREFERENCE = DWMWCP_ROUND
        _set_color(35, titlebar_hex)  # DWMWA_CAPTION_COLOR
        _set_color(36, "#f2f2f2" if is_dark else "#1a1a1a")  # DWMWA_TEXT_COLOR
        _set_color(34, border_hex)  # DWMWA_BORDER_COLOR
    except Exception:  # noqa: BLE001 - 非 Windows/权限问题忽略
        pass


def freeze_redraw(widget, *, child: bool = False) -> int:
    """用 Win32 WM_SETREDRAW=0 冻结窗口重绘，防止切页期间逐块刷黑框；返回 hwnd。"""
    if sys.platform != "win32":
        return 0
    try:
        import ctypes
        from ctypes import wintypes

        user32 = ctypes.windll.user32
        user32.SendMessageW.argtypes = [
            wintypes.HWND,
            wintypes.UINT,
            wintypes.WPARAM,
            wintypes.LPARAM,
        ]
        user32.SendMessageW.restype = ctypes.c_ssize_t
        hwnd = 0
        if child and widget is not None:
            try:
                is_top = widget is widget.winfo_toplevel()
            except Exception:  # noqa: BLE001
                is_top = True
            if not is_top:
                try:
                    hwnd = int(widget.winfo_id())
                except Exception:  # noqa: BLE001
                    hwnd = 0
        if not hwnd:
            hwnd = _main_hwnd(widget, user32, wintypes, ctypes)
        if not hwnd:
            return 0
        WM_SETREDRAW = 0x000B
        user32.SendMessageW(wintypes.HWND(hwnd), WM_SETREDRAW, 0, 0)
        return hwnd
    except Exception:  # noqa: BLE001
        return 0


def unfreeze_redraw(hwnd: int, root=None) -> None:
    """恢复 WM_SETREDRAW=1 并用 RedrawWindow 一次性同步重绘全部子窗口。"""
    if sys.platform != "win32" or not hwnd:
        return
    try:
        import ctypes
        from ctypes import wintypes

        user32 = ctypes.windll.user32
        user32.SendMessageW.argtypes = [
            wintypes.HWND,
            wintypes.UINT,
            wintypes.WPARAM,
            wintypes.LPARAM,
        ]
        user32.SendMessageW.restype = ctypes.c_ssize_t
        user32.RedrawWindow.argtypes = [
            wintypes.HWND,
            ctypes.c_void_p,
            wintypes.HANDLE,
            wintypes.UINT,
        ]
        user32.RedrawWindow.restype = wintypes.BOOL
        WM_SETREDRAW = 0x000B
        user32.SendMessageW(wintypes.HWND(hwnd), WM_SETREDRAW, 1, 0)
        # RDW_INVALIDATE (0x1) | RDW_NOERASE (0x2) | RDW_ALLCHILDREN (0x80) | RDW_UPDATENOW (0x100)
        user32.RedrawWindow(
            wintypes.HWND(hwnd),
            None,
            None,
            0x0001 | 0x0002 | 0x0080 | 0x0100,
        )
    except Exception:  # noqa: BLE001
        pass
    if root is not None:
        try:
            root.update_idletasks()
        except tk.TclError:
            pass


def hide_native_titlebar(root) -> None:
    if sys.platform != "win32":
        return
    try:
        import ctypes
        from ctypes import wintypes

        user32 = ctypes.windll.user32
        user32.GetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int]
        user32.GetWindowLongW.restype = ctypes.c_long
        user32.SetWindowLongW.argtypes = [
            wintypes.HWND,
            ctypes.c_int,
            ctypes.c_long,
        ]
        user32.SetWindowLongW.restype = ctypes.c_long
        user32.SetWindowPos.argtypes = [
            wintypes.HWND,
            wintypes.HWND,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            wintypes.UINT,
        ]
        user32.SetWindowPos.restype = wintypes.BOOL

        hwnd = _main_hwnd(root, user32, wintypes, ctypes)
        if not hwnd:
            return

        GWL_STYLE = -16
        WS_CAPTION = 0x00C00000
        style = user32.GetWindowLongW(wintypes.HWND(hwnd), GWL_STYLE)
        user32.SetWindowLongW(
            wintypes.HWND(hwnd), GWL_STYLE, style & ~WS_CAPTION
        )

        SWP_NOSIZE = 0x0001
        SWP_NOMOVE = 0x0002
        SWP_NOZORDER = 0x0004
        SWP_FRAMECHANGED = 0x0020
        user32.SetWindowPos(
            wintypes.HWND(hwnd),
            wintypes.HWND(0),
            0,
            0,
            0,
            0,
            SWP_NOSIZE | SWP_NOMOVE | SWP_NOZORDER | SWP_FRAMECHANGED,
        )
        try:
            from gelauncher.ui import theme

            sync_window_theme(
                root,
                theme.color(theme.TITLEBAR),
                theme.color(theme.BORDER),
                theme.dark(),
            )
        except Exception:  # noqa: BLE001
            pass
    except Exception:  # noqa: BLE001 - 非 Windows/权限问题就退回原生标题栏
        pass


def apply_popup_rounded_corners(toplevel, border_hex: str) -> bool:
    """Win11 下给弹出窗口设置圆角与边框色；不支持时返回 False。"""
    if sys.platform != "win32":
        return False
    try:
        import ctypes
        from ctypes import wintypes

        user32 = ctypes.windll.user32
        dwmapi = ctypes.windll.dwmapi
        user32.GetParent.argtypes = [wintypes.HWND]
        user32.GetParent.restype = wintypes.HWND
        dwmapi.DwmSetWindowAttribute.argtypes = [
            wintypes.HWND,
            wintypes.DWORD,
            ctypes.c_void_p,
            wintypes.DWORD,
        ]
        dwmapi.DwmSetWindowAttribute.restype = ctypes.c_long

        wid = int(toplevel.winfo_id())
        parent = user32.GetParent(wintypes.HWND(wid))
        hwnd = int(parent or wid)
        if not hwnd:
            return False
        DWMWA_WINDOW_CORNER_PREFERENCE = 33
        DWMWA_BORDER_COLOR = 34
        DWMWCP_ROUND = 2
        corner = ctypes.c_int(DWMWCP_ROUND)
        result = dwmapi.DwmSetWindowAttribute(
            wintypes.HWND(hwnd),
            wintypes.DWORD(DWMWA_WINDOW_CORNER_PREFERENCE),
            ctypes.byref(corner),
            ctypes.sizeof(corner),
        )
        border = wintypes.DWORD(_hex_to_colorref(border_hex))
        try:
            dwmapi.DwmSetWindowAttribute(
                wintypes.HWND(hwnd),
                wintypes.DWORD(DWMWA_BORDER_COLOR),
                ctypes.byref(border),
                ctypes.sizeof(border),
            )
        except Exception:  # noqa: BLE001
            pass
        return result == 0
    except Exception:  # noqa: BLE001
        return False


def ensure_window_visible_enabled(widget) -> None:
    """强制显示并启用顶层窗口（异步 ShowWindow，避免同步重入 WndProc）。"""
    if sys.platform != "win32":
        return
    try:
        import ctypes
        from ctypes import wintypes

        user32 = ctypes.windll.user32
        user32.EnableWindow.argtypes = [wintypes.HWND, wintypes.BOOL]
        user32.EnableWindow.restype = wintypes.BOOL
        user32.ShowWindowAsync.argtypes = [wintypes.HWND, ctypes.c_int]
        user32.ShowWindowAsync.restype = wintypes.BOOL
        hwnd = _main_hwnd(widget, user32, wintypes, ctypes)
        if not hwnd:
            return
        user32.EnableWindow(wintypes.HWND(hwnd), True)
        user32.ShowWindowAsync(wintypes.HWND(hwnd), 5)  # SW_SHOW
    except Exception:  # noqa: BLE001
        pass


def apply_hicon(root, ico_path) -> None:
    """用 LoadImage 按系统图标尺寸加载 ico，再 WM_SETICON。

    Tk 的 iconbitmap 只会挑一帧很小的图标，任务栏（32/48px）看起来会糊；
    这里按 SM_CXICON（DPI 感知）取当前系统真实尺寸。
    """
    if sys.platform != "win32":
        return
    try:
        import ctypes
        from ctypes import wintypes

        user32 = ctypes.windll.user32
        user32.LoadImageW.argtypes = [
            wintypes.HINSTANCE,
            wintypes.LPCWSTR,
            wintypes.UINT,
            ctypes.c_int,
            ctypes.c_int,
            wintypes.UINT,
        ]
        user32.LoadImageW.restype = wintypes.HANDLE
        user32.GetSystemMetrics.argtypes = [ctypes.c_int]
        user32.GetSystemMetrics.restype = ctypes.c_int
        user32.SendMessageW.argtypes = [
            wintypes.HWND,
            wintypes.UINT,
            wintypes.WPARAM,
            wintypes.LPARAM,
        ]
        user32.SendMessageW.restype = ctypes.c_ssize_t

        hwnd = _main_hwnd(root, user32, wintypes, ctypes)
        if not hwnd:
            return

        IMAGE_ICON = 1
        LR_LOADFROMFILE = 0x10
        WM_SETICON = 0x0080
        ICON_SMALL = 0
        ICON_BIG = 1
        SM_CXICON, SM_CYICON = 11, 12
        SM_CXSMICON, SM_CYSMICON = 49, 50

        def load(cx: int, cy: int):
            return user32.LoadImageW(
                None, str(ico_path), IMAGE_ICON, cx, cy, LR_LOADFROMFILE
            )

        big = load(
            user32.GetSystemMetrics(SM_CXICON), user32.GetSystemMetrics(SM_CYICON)
        )
        small = load(
            user32.GetSystemMetrics(SM_CXSMICON), user32.GetSystemMetrics(SM_CYSMICON)
        )
        if big:
            user32.SendMessageW(
                wintypes.HWND(hwnd),
                WM_SETICON,
                wintypes.WPARAM(ICON_BIG),
                wintypes.LPARAM(int(big)),
            )
        if small:
            user32.SendMessageW(
                wintypes.HWND(hwnd),
                WM_SETICON,
                wintypes.WPARAM(ICON_SMALL),
                wintypes.LPARAM(int(small)),
            )
    except Exception:  # noqa: BLE001 - 设置失败就继续用 Tk 的图标
        pass
