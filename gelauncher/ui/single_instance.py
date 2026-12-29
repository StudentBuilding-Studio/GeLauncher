"""单实例锁：避免同时开两个启动器互相覆盖 config / 同时装同一个实例。"""

from __future__ import annotations

import sys
import time

_HANDLE = None


def acquire(name: str = "GeLauncher-SingleInstance", *, retry_ms: int = 0) -> bool:
    """拿到命名 mutex 返回 True；已有实例在跑返回 False。"""
    global _HANDLE
    if sys.platform != "win32":
        return True
    deadline = time.monotonic() + max(0, int(retry_ms)) / 1000.0
    while True:
        try:
            import ctypes
            from ctypes import wintypes

            kernel32 = ctypes.windll.kernel32
            kernel32.CreateMutexW.argtypes = [
                wintypes.LPVOID,
                wintypes.BOOL,
                wintypes.LPCWSTR,
            ]
            kernel32.CreateMutexW.restype = wintypes.HANDLE
            kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
            kernel32.CloseHandle.restype = wintypes.BOOL
            handle = kernel32.CreateMutexW(None, False, name)
            if not handle:
                return True  # 拿不到锁就不阻止启动
            if kernel32.GetLastError() == 183:  # ERROR_ALREADY_EXISTS
                kernel32.CloseHandle(handle)
                if retry_ms > 0 and time.monotonic() < deadline:
                    time.sleep(0.05)
                    continue
                return False
            _HANDLE = handle
            return True
        except Exception:  # noqa: BLE001
            return True


def release() -> None:
    """释放单实例锁（更新重启前调用，避免新进程误判已有实例）。"""
    global _HANDLE
    handle = _HANDLE
    _HANDLE = None
    if sys.platform != "win32" or handle is None:
        return
    try:
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.windll.kernel32
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.CloseHandle.restype = wintypes.BOOL
        kernel32.CloseHandle(handle)
    except Exception:  # noqa: BLE001
        pass


def notify_already_running(title: str = "Ge 启动器") -> None:
    try:
        import ctypes

        ctypes.windll.user32.MessageBoxW(
            0,
            "Ge 启动器已经在运行了。\n请切换到已有窗口，或先关闭它。",
            title,
            0x00000040,  # MB_ICONINFORMATION
        )
    except Exception:  # noqa: BLE001
        pass
