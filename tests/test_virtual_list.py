"""虚拟列表与搜索过滤性能回归测试（不访问真实配置/网络）。"""

from __future__ import annotations

import json
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

tkinter = pytest.importorskip("tkinter")

import tkinter as tk  # noqa: E402

from gelauncher.core.layout import GameLayout  # noqa: E402
from gelauncher.ui.instance_list import InstanceList  # noqa: E402


@pytest.fixture(autouse=True)
def _isolated_env(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("GELAUNCHER_CONFIG_DIR", str(tmp_path / "config-isolated"))


def _make_root() -> tk.Tk:
    try:
        root = tk.Tk()
    except tk.TclError:
        pytest.skip("当前环境没有可用窗口系统")
    root.geometry("700x420+60+60")
    root.deiconify()
    root.update_idletasks()
    return root


def _pump(root: tk.Misc, seconds: float, predicate=None) -> None:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        try:
            root.update()
        except tk.TclError:
            return
        if predicate is not None and predicate():
            return
        time.sleep(0.01)


def test_instance_list_virtual_scroll_and_legacy_api():
    root = _make_root()
    tree = None
    try:
        tree = InstanceList(
            root,
            headers=("名称", "类型", "时间"),
            column_widths=(260, 120, 160),
            row_height=40,
        )
        tree.pack(fill="both", expand=True)
        root.update_idletasks()
        root.update()
        rows = [
            (
                f"ver-{i}",
                f"版本 {i}",
                (f"类型{i % 3}", f"2024-01-{(i % 28) + 1:02d}"),
            )
            for i in range(1500)
        ]
        started = time.perf_counter()
        tree.set_rows(rows)
        tree.flush_redraw()
        elapsed = time.perf_counter() - started
        assert elapsed < 1.0
        assert len(tree.get_children()) == 1500
        assert tree.item("ver-1490") == {
            "text": "版本 1490",
            "values": ["类型2", "2024-01-07"],
        }
        assert 0 < len(tree._rendered) < 60
        assert tree._body.find_withtag("row:ver-0")

        tree.yview("moveto", 0.5)
        root.update_idletasks()
        assert not tree._body.find_withtag("row:ver-0")
        assert any(iid.startswith("ver-") for iid in tree._rendered.values())
        assert "ver-0" not in tree._rendered.values()

        tree.see("ver-1490")
        root.update_idletasks()
        assert tree.selection() == ("ver-1490",)
        assert "ver-1490" in tree._rendered.values()
        target_index = tree._index_map["ver-1490"]
        y_canvas = target_index * tree.row_height + tree.row_height // 2
        event_y = int(y_canvas - tree._body.canvasy(0))
        assert tree._row_at(event_y) == "ver-1490"
        assert len(tree._rendered) < 60

        tree.insert("", "end", iid="new-row", text="新行", values=("x", "y"))
        assert "new-row" in tree.get_children()
        assert tree.get_children()[-1] == "new-row"
        assert tree.item("new-row") == {"text": "新行", "values": ["x", "y"]}
        tree.delete("new-row")
        assert "new-row" not in tree.get_children()
        tree.selection_set("ver-1490")
        assert tree.selection() == ("ver-1490",)
        tree.selection_set("missing-iid")
        assert tree.selection() == ("ver-1490",)

        # set_rows 后立即调用 see()（尚未 flush_redraw），也应正确滚动并渲染目标行
        tree.set_rows(rows)
        tree.see("ver-1490")
        tree.flush_redraw()
        assert tree.selection() == ("ver-1490",)
        assert "ver-1490" in tree._rendered.values()
        assert len(tree._rendered) < 60
    finally:
        if tree is not None:
            tree.destroy()
        root.destroy()


def test_fit_text_binary_and_column_layout_cache():
    root = _make_root()
    tree = None

    class CountingFont:
        def __init__(self) -> None:
            self.calls = 0

        def measure(self, text: str) -> int:
            self.calls += 1
            return len(text) * 8

    try:
        tree = InstanceList(
            root,
            headers=("名称", "值", "值2"),
            column_widths=(200, 100, 100),
        )
        font = CountingFont()
        assert tree._fit_text("", font, 80) == ""
        assert font.calls == 0
        assert tree._fit_text("short", font, 80) == "short"
        font.calls = 0
        fitted = tree._fit_text("abcdefghijklmnopqrstuvwxyz", font, 80)
        assert fitted == "abcdefghi…"
        assert font.calls <= 8

        rows = [
            (f"r{i}", f"name{i}", ("x" * (i % 20 + 1), str(i)))
            for i in range(100)
        ]
        tree._font_value = font
        tree._font_mono = font
        tree.set_rows(rows)
        font.calls = 0
        layout = tree._column_layout(600, 2)
        key = (600, 2, tree._data_rev)
        assert key in tree._layout_cache
        assert font.calls <= 24
        calls_after_first = font.calls
        assert tree._column_layout(600, 2) == layout
        assert font.calls == calls_after_first
    finally:
        if tree is not None:
            tree.destroy()
        root.destroy()


def test_vanilla_install_dialog_modes_labels_dates_and_bulk_refresh():
    from gelauncher.ui import install_dialog
    from gelauncher.ui.install_dialog import (
        VanillaInstallDialog,
        format_release_time,
        version_type_label,
    )

    assert VanillaInstallDialog.MODES == (
        ("正式版", "release"),
        ("快照", "snapshot"),
        ("远古版", "old"),
        ("全部", None),
    )
    assert version_type_label("release") == "正式版"
    assert version_type_label("snapshot") == "快照"
    assert version_type_label("old_alpha") == "远古版"
    assert version_type_label("old_beta") == "远古版"
    assert version_type_label("old_custom") == "远古版"
    assert version_type_label("other") == "other"
    assert format_release_time("2010-07-08T22:00:00+00:00") == "2010-07-08"
    assert format_release_time("") == ""
    assert format_release_time("bad-date") == ""

    fake_versions = []
    for i in range(1200):
        kind = ("release", "snapshot", "old_alpha")[i % 3]
        fake_versions.append(
            SimpleNamespace(
                id=f"v-{i:04d}",
                type=kind,
                release_time=f"2010-07-{i % 28 + 1:02d}T22:00:00+00:00",
                url="u",
            )
        )
    fake_versions.append(
        SimpleNamespace(
            id="old-beta-1",
            type="old_beta",
            release_time="2010-12-20T00:00:00+00:00",
            url="u",
        )
    )

    monkeypatch_versions = lambda fetcher, ttl=600, allow_stale=True: list(fake_versions)
    import gelauncher.core.install_vanilla as install_vanilla

    original = install_vanilla.remote_versions
    install_vanilla.remote_versions = monkeypatch_versions
    root = _make_root()
    dialog = None
    try:
        class AppStub:
            def make_meta_fetcher(self):
                return None

            def make_fetcher(self):
                return None

        dialog = VanillaInstallDialog(root, AppStub(), lambda *_a: None)
        _pump(root, 3.0, lambda: dialog.ready)
        assert dialog.ready

        started = time.perf_counter()
        dialog.mode_var.set("全部")
        dialog.filter_var.set("")
        dialog.refresh_rows()
        dialog.mode_var.set("快照")
        dialog.refresh_rows()
        assert dialog.tree.get_children()
        assert all(
            dialog.tree.item(iid)["values"][0] == "快照"
            for iid in dialog.tree.get_children()
        )
        dialog.mode_var.set("远古版")
        dialog.refresh_rows()
        children = dialog.tree.get_children()
        assert "old-beta-1" in children
        assert all(
            dialog.tree.item(iid)["values"][0] == "远古版"
            for iid in children
        )
        assert dialog.tree.item(children[0])["values"][1] == "2010-07-03"
        dialog.mode_var.set("正式版")
        dialog.refresh_rows()
        assert all(
            dialog.tree.item(iid)["values"][0] == "正式版"
            for iid in dialog.tree.get_children()
        )
        assert time.perf_counter() - started < 1.0
    finally:
        install_vanilla.remote_versions = original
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


def test_versions_page_filter_uses_memory_without_reloading_disk(tmp_path: Path, monkeypatch):
    from gelauncher.config import Config
    import gelauncher.config as config_module
    from gelauncher.ui import app as ui_app

    layout_root = tmp_path / "mc"
    layout = GameLayout(layout_root)
    for version_id in ("1.20.1", "1.21.8"):
        path = layout.version_json_path(version_id)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps(
                {
                    "id": version_id,
                    "type": "release",
                    "mainClass": "net.minecraft.client.main.Main",
                }
            ),
            encoding="utf-8",
        )
    load_calls = {"count": 0}
    original_load_json = GameLayout.load_json

    def counting_load_json(self, version_id):
        load_calls["count"] += 1
        return original_load_json(self, version_id)

    monkeypatch.setattr(GameLayout, "load_json", counting_load_json)
    monkeypatch.setattr(config_module, "config_path", lambda: tmp_path / "config.json")
    monkeypatch.setattr(ui_app.LauncherApp, "_preload", lambda self: None)

    root = _make_root()
    app = None
    try:
        config = Config(game_dir=str(layout_root))
        app = ui_app.LauncherApp(root, config)
        root.update_idletasks()
        page = app.pages["versions"]
        baseline = load_calls["count"]
        assert baseline > 0
        assert set(page.tree.get_children()) == {"1.20.1", "1.21.8"}

        page.filter_var.set("1.20")
        page._schedule_filter_refresh()
        _pump(root, 0.5, lambda: page.tree.get_children() == ("1.20.1",))
        assert page.tree.get_children() == ("1.20.1",)
        assert load_calls["count"] == baseline

        page.filter_var.set("1.21")
        page._schedule_filter_refresh()
        _pump(root, 0.5, lambda: page.tree.get_children() == ("1.21.8",))
        assert page.tree.get_children() == ("1.21.8",)
        assert load_calls["count"] == baseline
        assert app.status_var.get() == "共 1 个实例"
    finally:
        if app is not None:
            try:
                app.app_logger.close()
            except Exception:
                pass
        try:
            root.destroy()
        except tk.TclError:
            pass
