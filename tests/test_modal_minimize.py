"""对话框在 Windows 最小化/还原场景下的模态与可见性回归测试（不访问真实网络）。"""

from __future__ import annotations

import sys
import time
import tkinter as tk
from pathlib import Path
from types import SimpleNamespace

import pytest

from gelauncher.core import microsoft

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="仅 Windows 测试 Win32 窗口行为")


@pytest.fixture(autouse=True)
def _isolated_config(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("GELAUNCHER_CONFIG_DIR", str(tmp_path / "config-isolated"))


if sys.platform == "win32":
    import ctypes
    from ctypes import wintypes

    _user32 = ctypes.windll.user32
    _user32.IsIconic.argtypes = [wintypes.HWND]
    _user32.IsIconic.restype = wintypes.BOOL
    _user32.IsWindowVisible.argtypes = [wintypes.HWND]
    _user32.IsWindowVisible.restype = wintypes.BOOL
    _user32.IsWindowEnabled.argtypes = [wintypes.HWND]
    _user32.IsWindowEnabled.restype = wintypes.BOOL
    _user32.ShowWindowAsync.argtypes = [wintypes.HWND, ctypes.c_int]
    _user32.ShowWindowAsync.restype = wintypes.BOOL
    _user32.PostMessageW.argtypes = [
        wintypes.HWND,
        wintypes.UINT,
        wintypes.WPARAM,
        wintypes.LPARAM,
    ]
    _user32.PostMessageW.restype = wintypes.BOOL

    WM_SYSCOMMAND = 0x0112
    SC_RESTORE = 0xF120
    SW_MINIMIZE = 6


def _pump(root: tk.Misc, seconds: float = 0.05) -> None:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        try:
            root.update()
        except tk.TclError:
            return
        time.sleep(0.01)


def _wait_until(root: tk.Misc, predicate, timeout: float = 3.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            try:
                matched = predicate()
            except Exception:  # noqa: BLE001
                matched = False
            if matched:
                return True
            root.update()
        except tk.TclError:
            return False
        time.sleep(0.01)
    try:
        return bool(predicate())
    except Exception:  # noqa: BLE001
        return False


def _hwnd(widget) -> int:
    from gelauncher.ui import winframe

    return winframe._main_hwnd(widget, _user32, wintypes, ctypes)


@pytest.fixture
def modal_pair():
    from gelauncher.ui import winframe
    from gelauncher.ui.widgets import Dialog

    try:
        root = tk.Tk()
    except tk.TclError:
        pytest.skip("当前环境没有可用窗口系统")
    root.geometry("520x360+80+80")
    winframe.hide_native_titlebar(root)
    root.deiconify()
    root.update()
    dlg = Dialog(root)
    dlg.transient(root)
    dlg.resizable(False, False)
    dlg.geometry("240x160+120+120")
    root.update()
    _wait_until(root, lambda: bool(dlg.winfo_exists() and dlg.winfo_viewable()))
    dlg.grab_set()
    _pump(root, 0.1)
    assert root.grab_current() is dlg
    try:
        yield root, dlg
    finally:
        try:
            if dlg.winfo_exists():
                dlg.destroy()
        except tk.TclError:
            pass
        try:
            root.destroy()
        except tk.TclError:
            pass


def test_iconify_releases_grab_and_sc_restore_restores_dialog(modal_pair):
    root, dlg = modal_pair
    main_hwnd = _hwnd(root)
    assert _hwnd(dlg) and main_hwnd

    root.iconify()
    assert _wait_until(root, lambda: root.state() == "iconic")
    assert _wait_until(root, lambda: root.grab_current() is None)

    _user32.PostMessageW(wintypes.HWND(main_hwnd), WM_SYSCOMMAND, SC_RESTORE, 0)
    assert _wait_until(root, lambda: root.state() == "normal")
    assert _wait_until(root, lambda: not _user32.IsIconic(wintypes.HWND(main_hwnd)))
    _wait_until(root, lambda: root.grab_current() is dlg)
    dlg_hwnd = _hwnd(dlg)
    assert _wait_until(root, lambda: bool(_user32.IsWindowVisible(wintypes.HWND(dlg_hwnd))))
    assert bool(_user32.IsWindowEnabled(wintypes.HWND(dlg_hwnd)))
    assert _wait_until(root, lambda: root.grab_current() is dlg)


def test_show_window_async_minimize_restores_via_sc_restore(modal_pair):
    root, dlg = modal_pair
    main_hwnd = _hwnd(root)

    _user32.ShowWindowAsync(wintypes.HWND(main_hwnd), SW_MINIMIZE)
    assert _wait_until(root, lambda: root.state() == "iconic")
    assert _wait_until(root, lambda: root.grab_current() is None)

    _user32.PostMessageW(wintypes.HWND(main_hwnd), WM_SYSCOMMAND, SC_RESTORE, 0)
    assert _wait_until(root, lambda: root.state() == "normal")
    assert not _user32.IsIconic(wintypes.HWND(main_hwnd))
    _wait_until(root, lambda: root.grab_current() is dlg)
    dlg_hwnd = _hwnd(dlg)
    assert _wait_until(root, lambda: bool(_user32.IsWindowVisible(wintypes.HWND(dlg_hwnd))))
    assert bool(_user32.IsWindowEnabled(wintypes.HWND(dlg_hwnd)))
    assert _wait_until(root, lambda: root.grab_current() is dlg)


def test_destroy_dialog_while_parent_minimized(modal_pair):
    root, dlg = modal_pair
    main_hwnd = _hwnd(root)
    root.iconify()
    assert _wait_until(root, lambda: root.state() == "iconic")
    assert _wait_until(root, lambda: root.grab_current() is None)

    dlg.destroy()
    _pump(root, 0.05)
    _user32.PostMessageW(wintypes.HWND(main_hwnd), WM_SYSCOMMAND, SC_RESTORE, 0)
    assert _wait_until(root, lambda: root.state() == "normal")
    assert not _user32.IsIconic(wintypes.HWND(main_hwnd))
    assert root.grab_current() is None


def test_transient_accepts_frame_and_normalizes_to_toplevel():
    from gelauncher.ui.widgets import Dialog

    try:
        root = tk.Tk()
    except tk.TclError:
        pytest.skip("当前环境没有可用窗口系统")
    root.withdraw()
    try:
        frame = tk.Frame(root)
        frame.pack()
        dlg = Dialog(root)
        dlg.transient(frame)
        target = dlg.transient()
        assert str(target) == str(root)
        dlg.destroy()
    finally:
        root.destroy()


def test_microsoft_login_success_restores_minimized_owner(monkeypatch):
    from gelauncher.ui import msa_login

    monkeypatch.setattr(
        msa_login.MicrosoftLoginDialog, "_start", lambda self: None
    )
    try:
        root = tk.Tk()
    except tk.TclError:
        pytest.skip("当前环境没有可用窗口系统")
    root.geometry("480x320+100+100")
    root.deiconify()
    root.update()
    dialog = msa_login.MicrosoftLoginDialog(root, "client-id")
    root.update()
    _wait_until(root, lambda: dialog.winfo_exists() and dialog.winfo_viewable())
    dialog.grab_set()
    _pump(root, 0.1)
    try:
        root.iconify()
        assert _wait_until(root, lambda: root.state() == "iconic")
        assert _wait_until(root, lambda: root.grab_current() is None)
        token = SimpleNamespace(refresh_token="REFRESH")
        session = SimpleNamespace(
            name="Steve",
            uuid="uuid-1",
            access_token="ACCESS",
            expires_at=9_999_999_999,
        )
        dialog.messages.put(("success", (token, session, "consumers")))
        assert _wait_until(root, lambda: root.state() == "normal")
        assert _wait_until(
            root,
            lambda: not dialog.winfo_exists(),
        )
        assert dialog.result is not None
        assert dialog.result["name"] == "Steve"
    finally:
        try:
            if dialog.winfo_exists():
                dialog.destroy()
        except tk.TclError:
            pass
        try:
            root.destroy()
        except tk.TclError:
            pass


def test_poll_device_token_cancelled_stops_immediately(monkeypatch):
    calls: list[tuple] = []

    def fake_request(method, url, *, form=None, json_body=None, headers=None, timeout=30.0):
        calls.append((method, url))
        return 400, {"error": "authorization_pending"}

    monkeypatch.setattr(microsoft, "_request", fake_request)
    device = microsoft.DeviceCode("DEV", "CODE", "https://x", 900, 5)
    with pytest.raises(microsoft.MSAuthError) as excinfo:
        microsoft.poll_device_token(
            "cid", device, sleep=lambda _s: None, cancelled=lambda: True
        )
    assert "已取消登录" in str(excinfo.value)
    assert calls == []

    flag = {"cancelled": False}
    sleep_calls: list[float] = []

    def fake_sleep(seconds: float) -> None:
        sleep_calls.append(seconds)
        flag["cancelled"] = True

    with pytest.raises(microsoft.MSAuthError) as excinfo:
        microsoft.poll_device_token(
            "cid",
            device,
            sleep=fake_sleep,
            cancelled=lambda: flag["cancelled"],
        )
    assert "已取消登录" in str(excinfo.value)
    assert len(calls) == 1
    assert sleep_calls == [5]


def test_danger_confirm_created_while_owner_iconic_stays_on_screen_and_restores():
    import re

    from gelauncher.ui.confirm import DangerConfirmDialog

    root = tk.Tk()
    root.geometry("520x360+100+100")
    root.deiconify()
    root.update()
    dialog = None
    try:
        root.iconify()
        assert _wait_until(root, lambda: root.state() == "iconic")
        _pump(root, 0.1)
        dialog = DangerConfirmDialog(root, title="t", message="m")
        _pump(root, 0.25)
        sw, sh = root.winfo_screenwidth(), root.winfo_screenheight()
        match = re.match(r"\d+x\d+\+(-?\d+)\+(-?\d+)", dialog.geometry())
        assert match
        x, y = int(match.group(1)), int(match.group(2))
        assert x >= 0 and y >= 0
        assert x < sw and y < sh

        main_hwnd = _hwnd(root)
        _user32.PostMessageW(
            wintypes.HWND(main_hwnd), WM_SYSCOMMAND, SC_RESTORE, 0
        )
        assert _wait_until(root, lambda: root.state() == "normal")
        assert _wait_until(root, lambda: root.grab_current() is dialog)
        assert _wait_until(
            root, lambda: dialog.winfo_exists() and dialog.winfo_viewable()
        )
        dialog_hwnd = _hwnd(dialog)
        assert _wait_until(
            root,
            lambda: bool(_user32.IsWindowVisible(wintypes.HWND(dialog_hwnd))),
        )
        x, y = dialog.winfo_x(), dialog.winfo_y()
        w, h = dialog.winfo_width(), dialog.winfo_height()
        assert x >= 0 and y >= 0
        assert x + w <= sw and y + h <= sh
        root_cx = root.winfo_rootx() + root.winfo_width() // 2
        dialog_cx = x + w // 2
        root_cy = root.winfo_rooty() + root.winfo_height() // 2
        dialog_cy = y + h // 2
        assert abs(dialog_cx - root_cx) <= 60
        assert abs(dialog_cy - root_cy) <= 60
    finally:
        if dialog is not None:
            try:
                if dialog.winfo_exists():
                    dialog.destroy()
            except tk.TclError:
                pass
        try:
            root.destroy()
        except tk.TclError:
            pass


def test_close_later_releases_grab_and_is_not_resurrected(modal_pair):
    from gelauncher.ui.widgets import _restore_owner_dialogs, close_later

    root, dlg = modal_pair
    assert root.grab_current() is dlg
    close_later(dlg)
    assert getattr(dlg, "_closing", False) is True
    assert root.grab_current() is None
    _restore_owner_dialogs(root)
    assert root.grab_current() is None
    _pump(root, 0.02)
    assert not dlg.winfo_exists() or not dlg.winfo_viewable()
    assert _wait_until(root, lambda: not dlg.winfo_exists(), timeout=1.0)


def test_poll_launch_crashed_does_not_block_stopped_and_keeps_schedule():
    import queue

    from gelauncher.ui import app as ui_app

    root = tk.Tk()
    root.withdraw()
    try:
        app = ui_app.LauncherApp.__new__(ui_app.LauncherApp)
        app.root = root
        app.messages = queue.Queue()
        app.pages = {}
        app.processes = {"root|a1.0.4": object()}
        app.log_windows = {}
        calls = []
        app._show_launch_failure = lambda *a, **k: calls.append((a, k))
        key = "root|a1.0.4"
        app.messages.put(("launch_crashed", "a1.0.4", 1, "missing.log"))
        app.messages.put(("stopped", key))
        app._poll()
        assert key not in app.processes
        assert calls == []
        assert root.tk.call("after", "info")
        root.update()
        assert calls
    finally:
        try:
            root.destroy()
        except tk.TclError:
            pass
