"""启动器全局日志（AppLogger）与日志窗口的隔离测试。"""

from __future__ import annotations

import re
import threading
from pathlib import Path

import pytest

from gelauncher.config import app_log_path, app_logs_dir, meta_cache_dir
from gelauncher.core.app_log import AppLogger


# --------------------------------------------------------------------------- #
# 纯核心测试（不依赖 Tk）
# --------------------------------------------------------------------------- #


def test_ring_buffer_truncates_and_seq_is_monotonic(tmp_path: Path):
    logger = AppLogger(tmp_path / "app.log", max_lines=3)
    for text in ("a", "b", "c", "d"):
        logger.log(text)
    snap = logger.snapshot()
    assert [seq for seq, _ in snap] == [2, 3, 4]
    assert [line.split(" ", 3)[3] for _, line in snap] == ["b", "c", "d"]
    assert logger.lines() == [line for _, line in snap]


def test_multiline_format_and_level_normalization(tmp_path: Path):
    logger = AppLogger(tmp_path / "app.log")
    entries = logger.log("first\n  second\n\tthird", level="warn", scope="ui")
    assert len(entries) == 3
    first = entries[0][1]
    assert re.match(r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2} \[WARN\] \[ui\] first$", first)
    assert entries[1][1] == "  second"
    assert entries[2][1] == "\tthird"

    assert logger.log("", level="ERROR") == []
    bad = logger.log("fallback", level="nonsense")
    assert " [INFO] fallback" in bad[0][1]


def test_file_write_and_rotation(tmp_path: Path):
    path = tmp_path / "logs" / "gelauncher.log"
    logger = AppLogger(path, max_bytes=80)
    logger.log("A" * 200)
    backup = path.with_name(path.name + ".1")
    assert backup.is_file()
    assert ("A" * 200) in backup.read_text(encoding="utf-8")
    assert path.is_file()
    assert path.read_text(encoding="utf-8") == ""

    logger.log("after rotation")
    logger.close()
    assert "after rotation" in path.read_text(encoding="utf-8")


def test_clear_buffer_keeps_file_and_seq(tmp_path: Path):
    path = tmp_path / "gelauncher.log"
    logger = AppLogger(path)
    entries = logger.log("before clear")
    seq = entries[0][0]
    logger.clear_buffer()
    assert logger.snapshot() == []
    assert path.is_file()
    assert "before clear" in path.read_text(encoding="utf-8")
    next_entries = logger.log("after clear")
    assert next_entries[0][0] == seq + 1
    logger.close()


def test_concurrent_writes_are_safe(tmp_path: Path):
    path = tmp_path / "gelauncher.log"
    logger = AppLogger(path, max_lines=10000)
    total = 8 * 50

    def worker(index: int) -> None:
        for i in range(50):
            logger.info(f"thread-{index}-{i}")

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    snap = logger.snapshot()
    assert len(snap) == total
    assert [seq for seq, _ in snap] == list(range(1, total + 1))
    logger.close()
    assert len(path.read_text(encoding="utf-8").splitlines()) == total


def test_paths_follow_config_dir_env(monkeypatch, tmp_path: Path):
    cfg = tmp_path / "isolated-config"
    monkeypatch.setenv("GELAUNCHER_CONFIG_DIR", str(cfg))
    assert app_logs_dir() == cfg / "logs"
    assert app_log_path() == cfg / "logs" / "gelauncher.log"
    assert app_logs_dir().parent == meta_cache_dir().parent.parent


# --------------------------------------------------------------------------- #
# 隔离 UI 测试
# --------------------------------------------------------------------------- #


@pytest.fixture
def isolated_app(tmp_path: Path, monkeypatch):
    tkinter = pytest.importorskip("tkinter")
    monkeypatch.setenv("GELAUNCHER_CONFIG_DIR", str(tmp_path / "cfg"))
    from gelauncher.config import Config
    from gelauncher.core.layout import GameLayout
    from gelauncher.ui import app as ui_app
    from gelauncher.ui import pages as ui_pages

    try:
        root = tkinter.Tk()
    except tkinter.TclError:
        pytest.skip("当前环境没有可用的窗口系统")
    root.withdraw()

    for module in (ui_app, ui_pages):
        monkeypatch.setattr(module.messagebox, "showerror", lambda *a, **k: None)
        monkeypatch.setattr(module.messagebox, "showinfo", lambda *a, **k: None)
        monkeypatch.setattr(module.messagebox, "showwarning", lambda *a, **k: None)
        monkeypatch.setattr(module.messagebox, "askyesno", lambda *a, **k: True)
    monkeypatch.setattr(ui_app.LauncherApp, "_preload", lambda self: None)

    layout = GameLayout(tmp_path / ".minecraft")
    (layout.root / "versions").mkdir(parents=True, exist_ok=True)
    config = Config(game_dir=str(layout.root))
    application = ui_app.LauncherApp(root, config)
    root.update_idletasks()
    try:
        yield application
    finally:
        windows = list(application.log_windows.values())
        if application.app_log_window is not None:
            windows.append(application.app_log_window)
        for window in windows:
            try:
                window.destroy()
            except tkinter.TclError:
                pass
        application.app_logger.close()
        try:
            root.destroy()
        except tkinter.TclError:
            pass


def test_settings_button_and_open_singleton(isolated_app):
    app = isolated_app
    settings = app.pages["settings"]
    assert hasattr(settings, "open_app_log_button")
    settings._open_app_log()

    window = app.app_log_window
    assert window is not None
    assert window.title() == "启动器日志 - Ge 启动器"
    assert window.log_path is None
    assert window.log_dir == app_logs_dir()
    assert app.open_app_log_window() is window


def test_loaded_history_and_poll_does_not_duplicate(isolated_app):
    app = isolated_app
    app.log_app("唯一启动器日志-XYZ")
    window = app.open_app_log_window()
    content = window.text.get("1.0", "end")
    assert "唯一启动器日志-XYZ" in content
    assert content.count("唯一启动器日志-XYZ") == 1

    app._poll()
    content = window.text.get("1.0", "end")
    assert content.count("唯一启动器日志-XYZ") == 1


def test_close_reopen_and_clear_behavior(isolated_app):
    app = isolated_app
    window = app.open_app_log_window()
    command = window.protocol("WM_DELETE_WINDOW")
    if callable(command):
        command()
    else:
        window.tk.call(command)
    assert app.app_log_window is None

    app.log_app("关闭之后新增的日志-ABC")
    reopened = app.open_app_log_window()
    assert reopened is not window
    assert "关闭之后新增的日志-ABC" in reopened.text.get("1.0", "end")

    disk_path = app_log_path()
    assert disk_path.is_file()
    before = disk_path.read_text(encoding="utf-8")
    assert "关闭之后新增的日志-ABC" in before

    reopened.clear()
    assert reopened.text.get("1.0", "end").strip() == ""
    assert app.app_logger.snapshot() == []
    assert disk_path.is_file()
    assert disk_path.read_text(encoding="utf-8") == before

    # 清空后关窗再重开，再跑 _poll()，之前滞留在队列里的旧消息不能复活
    command2 = reopened.protocol("WM_DELETE_WINDOW")
    if callable(command2):
        command2()
    else:
        reopened.tk.call(command2)
    reopened_again = app.open_app_log_window()
    app._poll()
    assert reopened_again.text.get("1.0", "end").strip() == ""


def test_crash_log_also_writes_error_app_log(isolated_app):
    app = isolated_app
    app._write_crash_log("Traceback demo boom")
    assert app.crash_log.is_file()
    snap = app.app_logger.snapshot()
    assert any(
        " [ERROR] [ui] " in line and "界面未捕获异常" in line
        for _seq, line in snap
    )
    assert any("Traceback demo boom" in line for _seq, line in snap)
