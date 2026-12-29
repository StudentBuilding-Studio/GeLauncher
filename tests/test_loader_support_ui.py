"""加载器兼容性 UI 集成测试：状态渲染、防串台、强制刷新、切源失效、主题切换。

全部使用隔离配置目录与本地假数据，不访问真实网络/真实 %APPDATA%。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

tkinter = pytest.importorskip("tkinter")

from gelauncher.config import Config  # noqa: E402
from gelauncher.core import install_loader  # noqa: E402
from gelauncher.core.install_loader import (  # noqa: E402
    LoaderSupportResult,
)
from gelauncher.core.layout import GameLayout  # noqa: E402
from gelauncher.ui import app as ui_app  # noqa: E402
from gelauncher.ui import pages as ui_pages  # noqa: E402

from conftest import FIXTURES  # noqa: E402


class FakeSupportCache:
    """只记录调用、可控制 peek 结果的内存缓存替身。"""

    def __init__(self) -> None:
        self.invalidated: list[str | None] = []
        self.peek_value = None
        self.peek_calls: list[tuple[str, str, str]] = []

    def peek(self, source_mode: str, kind: str, mc_version: str):
        self.peek_calls.append((source_mode, kind, mc_version))
        return self.peek_value

    def invalidate(self, source_mode: str | None = None) -> None:
        self.invalidated.append(source_mode)


def _write_version(layout: GameLayout, version_id: str, payload: dict) -> None:
    path = layout.version_json_path(version_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload), encoding="utf-8")


@pytest.fixture
def app(tmp_path: Path, monkeypatch):
    # 严格隔离配置目录
    monkeypatch.setenv("GELAUNCHER_CONFIG_DIR", str(tmp_path / "config-isolated"))
    try:
        root = tkinter.Tk()
    except tkinter.TclError:
        pytest.skip("当前环境没有可用的窗口系统")
    root.withdraw()

    from gelauncher.ui import loader_dialog

    for module in (ui_app, ui_pages, loader_dialog):
        monkeypatch.setattr(
            module.messagebox,
            "showerror",
            lambda title, text: None,
        )
        monkeypatch.setattr(
            module.messagebox,
            "showinfo",
            lambda title, text: None,
        )
        monkeypatch.setattr(
            module.messagebox,
            "showwarning",
            lambda title, text: None,
        )
        monkeypatch.setattr(
            module.messagebox,
            "askyesno",
            lambda title, text: True,
        )

    layout = GameLayout(tmp_path / ".minecraft")
    vanilla = json.loads((FIXTURES / "vanilla-1.21.8.json").read_text(encoding="utf-8"))
    v1218 = dict(vanilla)
    v1218["id"] = "1.21.8"
    v1218["jar"] = "1.21.8"
    _write_version(layout, "1.21.8", v1218)

    v1122 = dict(vanilla)
    v1122["id"] = "1.12.2"
    v1122["jar"] = "1.12.2"
    _write_version(layout, "1.12.2", v1122)
    # 给 1.12.2 装上 Forge，用于测试"已安装优先"和冲突优先级
    install_loader._merge_loader_json(
        layout,
        "1.12.2",
        {
            "mainClass": "net.minecraft.launchwrapper.Launch",
            "libraries": [
                {"name": "net.minecraftforge:forge:1.12.2-14.23.5.2860"}
            ],
        },
        loader="forge",
    )

    config = Config(game_dir=str(layout.root))
    application = ui_app.LauncherApp(root, config)
    support_cache = FakeSupportCache()
    application.loader_support = support_cache
    async_calls: list[dict] = []
    preload_calls: list[str] = []

    def fake_check_async(
        version_id: str,
        mc_version: str,
        *,
        kinds=None,
        force_refresh: bool = False,
        request_id: int = 0,
    ) -> None:
        async_calls.append(
            {
                "version_id": version_id,
                "mc_version": mc_version,
                "kinds": tuple(kinds) if kinds is not None else None,
                "force_refresh": force_refresh,
                "request_id": request_id,
            }
        )

    application.check_loader_support_async = fake_check_async
    application.async_calls = async_calls  # type: ignore[attr-defined]
    application.preload_loader_support = lambda: preload_calls.append(
        str(application.config.download_source or "auto")
    )
    application.preload_calls = preload_calls  # type: ignore[attr-defined]
    root.update_idletasks()
    try:
        yield application
    finally:
        for window in list(application.log_windows.values()):
            try:
                window.destroy()
            except tkinter.TclError:
                pass
        root.destroy()


def test_detecting_state_disables_buttons(app):
    versions = app.pages["versions"]
    versions.open("1.21.8")

    for kind in ("fabric", "forge", "neoforge"):
        button = versions._loader_action_buttons[kind]
        assert button.cget("state") == "disabled"
        assert button.cget("text") == "检测中…"
        assert (
            versions._loader_status_vars[kind].get()
            == "正在检测当前版本兼容性…"
        )
    assert versions._loader_refresh_button.cget("state") == "disabled"
    assert versions._loader_refresh_button.cget("text") == "检测中…"
    # 确实触发了异步检测
    assert app.async_calls
    assert set(app.async_calls[-1]["kinds"]) == {"fabric", "forge", "neoforge"}


def test_unsupported_result_blocks_install_dialog(app, monkeypatch):
    versions = app.pages["versions"]
    versions.open("1.21.8")
    req_id = versions._loader_support_req_id
    versions._on_loader_support_result(
        "1.21.8",
        "1.21.8",
        "neoforge",
        LoaderSupportResult("neoforge", "1.21.8", "unsupported"),
        req_id,
    )
    assert (
        versions._loader_status_vars["neoforge"].get() == "不支持 MC 1.21.8"
    )
    button = versions.neoforge_button
    assert button.cget("state") == "disabled"
    assert button.cget("text") == "不支持"

    opened: list[str] = []
    monkeypatch.setattr(
        versions, "_install_loader", lambda kind: opened.append(kind)
    )
    versions._on_loader_row_action("neoforge")
    assert opened == []


def test_installed_loader_and_priority_order(app, monkeypatch):
    versions = app.pages["versions"]
    versions.open("1.12.2")
    # 1.12.2 已装 Forge：直接显示已安装/卸载
    assert versions._loader_status_vars["forge"].get().startswith("已安装")
    assert "·" not in versions._loader_status_vars["forge"].get()
    assert versions.forge_button.cget("state") == "normal"
    assert versions.forge_button.cget("text") == "卸载"
    # 已安装行不参与异步检测
    assert "forge" not in app.async_calls[-1]["kinds"]

    req_id = versions._loader_support_req_id
    versions._on_loader_support_result(
        "1.12.2",
        "1.12.2",
        "neoforge",
        LoaderSupportResult("neoforge", "1.12.2", "unsupported"),
        req_id,
    )
    # 明确不支持优先于"与 Forge 冲突"
    assert (
        versions._loader_status_vars["neoforge"].get() == "不支持 MC 1.12.2"
    )
    assert versions.neoforge_button.cget("state") == "disabled"
    assert versions.neoforge_button.cget("text") == "不支持"

    # 支持但与已装 Forge 冲突的加载器显示"冲突"
    versions._on_loader_support_result(
        "1.12.2",
        "1.12.2",
        "fabric",
        LoaderSupportResult("fabric", "1.12.2", "supported"),
        req_id,
    )
    assert "冲突" in versions._loader_status_vars["fabric"].get()
    assert versions.fabric_button.cget("state") == "disabled"
    assert versions.fabric_button.cget("text") == "冲突"


def test_unknown_result_still_allows_install(app):
    versions = app.pages["versions"]
    versions.open("1.21.8")
    req_id = versions._loader_support_req_id
    versions._on_loader_support_result(
        "1.21.8",
        "1.21.8",
        "neoforge",
        LoaderSupportResult("neoforge", "1.21.8", "unknown", error="offline"),
        req_id,
    )
    assert (
        versions._loader_status_vars["neoforge"].get()
        == "未能获取兼容列表（仍可尝试安装）"
    )
    assert versions.neoforge_button.cget("state") == "normal"
    assert versions.neoforge_button.cget("text") == "安装"


def test_switching_instances_ignores_late_callback(app):
    versions = app.pages["versions"]
    versions.open("1.12.2")
    old_req_id = versions._loader_support_req_id
    old_base = versions._loader_support_base_mc
    assert old_base == "1.12.2"

    versions.open("1.21.8")
    new_req_id = versions._loader_support_req_id
    assert new_req_id != old_req_id
    assert versions._loader_support_base_mc == "1.21.8"

    # 1.12.2 的晚到回调不得覆写 1.21.8
    versions._on_loader_support_result(
        "1.12.2",
        "1.12.2",
        "neoforge",
        LoaderSupportResult("neoforge", "1.12.2", "unsupported"),
        old_req_id,
    )
    assert "neoforge" not in versions._loader_support_results
    assert "neoforge" in versions._loader_support_pending
    assert (
        versions._loader_status_vars["neoforge"].get()
        == "正在检测当前版本兼容性…"
    )
    assert versions.neoforge_button.cget("text") == "检测中…"


def test_refresh_forces_refresh_and_stale_status(app):
    versions = app.pages["versions"]
    versions.open("1.21.8")
    # 先让首轮检测全部返回，刷新按钮才会恢复可点
    for kind in ("fabric", "forge", "neoforge"):
        versions._on_loader_support_result(
            "1.21.8",
            "1.21.8",
            kind,
            LoaderSupportResult(kind, "1.21.8", "supported"),
            versions._loader_support_req_id,
        )
    app.async_calls.clear()

    button = versions._loader_refresh_button
    assert button.cget("text") == "↻ 刷新"
    assert button.cget("state") == "normal"
    command = getattr(button, "_command", None)
    if callable(command):
        command()
    else:
        versions._refresh_loader_support()

    assert app.async_calls
    call = app.async_calls[-1]
    assert call["force_refresh"] is True
    assert call["request_id"] == versions._loader_support_req_id

    versions._on_loader_support_result(
        "1.21.8",
        "1.21.8",
        "neoforge",
        LoaderSupportResult("neoforge", "1.21.8", "supported", stale=True),
        versions._loader_support_req_id,
        force_refresh=True,
    )
    assert app.status_var.get() == "刷新兼容列表失败，沿用本地缓存"


def test_download_source_change_invalidates_cache(app):
    settings = app.pages["settings"]
    settings.source_var.set("仅镜像（BMCLAPI）")
    settings.save()

    assert app.config.download_source == "mirror"
    assert app.loader_support.invalidated == [None]
    assert app.preload_calls and app.preload_calls[-1] == "mirror"


def test_theme_dark_light_dark_has_no_error(app):
    from gelauncher.ui import theme

    versions = app.pages["versions"]
    versions.open("1.12.2")
    for mode in ("dark", "light", "dark"):
        theme.set_mode(mode)
        app.root.update_idletasks()
        versions._render_loader_rows()
