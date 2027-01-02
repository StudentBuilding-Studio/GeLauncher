"""更新弹窗 / 设置页入口 / 应用更新与发布脚本的隔离测试。"""

from __future__ import annotations

import hashlib
import base64
import builtins
import importlib.util
import json
import subprocess
import time
import tkinter
import urllib.error
from pathlib import Path

import pytest

from gelauncher import __version__
from gelauncher.config import Config
from gelauncher.core.updater import UpdateInfo
from gelauncher.ui import app as ui_app
from gelauncher.ui import pages as ui_pages


pytest.importorskip("customtkinter")


def _update_info(version: str = "9.9.9", *, notes: str = "修复若干问题\n新增自动更新") -> UpdateInfo:
    return UpdateInfo(
        version=version,
        tag=f"v{version}",
        title=f"GeLauncher {version}",
        notes=notes,
        published_at="2025-02-01T00:00:00Z",
        asset_name=f"GeLauncher-{version}.exe",
        download_url=f"https://example.invalid/GeLauncher-{version}.exe",
        sha256="a" * 64,
        size=2 * 1024 * 1024,
        source="cnb",
        release_url="https://cnb.cool/studentbuilding-studio/GeLauncher/-/releases",
    )


@pytest.fixture
def app(tmp_path: Path, monkeypatch):
    """隔离配置目录并屏蔽启动后台任务，测试期间不发真实网络请求。"""
    monkeypatch.setenv("GELAUNCHER_CONFIG_DIR", str(tmp_path / "config"))
    try:
        root = tkinter.Tk()
    except tkinter.TclError:
        pytest.skip("当前环境没有可用的窗口系统")
    root.withdraw()

    dialogs: list[tuple[str, str]] = []
    for module in (ui_app, ui_pages):
        monkeypatch.setattr(
            module.messagebox,
            "showerror",
            lambda title, text, _d=dialogs: _d.append(("error", str(text))),
        )
        monkeypatch.setattr(
            module.messagebox,
            "showinfo",
            lambda title, text, _d=dialogs: _d.append(("info", str(text))),
        )
        monkeypatch.setattr(
            module.messagebox,
            "showwarning",
            lambda title, text, _d=dialogs: _d.append(("warn", str(text))),
        )

    monkeypatch.setattr(ui_app.LauncherApp, "_preload", lambda self: None)
    monkeypatch.setattr(
        ui_app.LauncherApp, "_cleanup_updates_async", lambda self: None
    )
    monkeypatch.setattr(ui_app.LauncherApp, "detect_java", lambda self: None)
    monkeypatch.setattr(
        ui_app.LauncherApp, "_updates_disabled", True, raising=False
    )

    config = Config(game_dir=str(tmp_path / "mc"))
    application = ui_app.LauncherApp(root, config)
    application.dialogs = dialogs  # type: ignore[attr-defined]
    root.update_idletasks()
    try:
        yield application
    finally:
        dialog = getattr(application, "_update_dialog", None)
        if dialog is not None:
            try:
                dialog.destroy()
            except Exception:  # noqa: BLE001
                pass
        for window in list(application.log_windows.values()):
            try:
                window.destroy()
            except tkinter.TclError:
                pass
        try:
            root.destroy()
        except tkinter.TclError:
            pass


def _wait_update_done(app, timeout: float = 3.0) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        app._poll()
        if not app._update_checking:
            return
        time.sleep(0.01)
    raise AssertionError("等待更新检查结果超时")


# ------------------------------------------------------------------ 设置页


def test_settings_about_has_update_controls_and_saves_switch(app):
    settings = app.pages["settings"]
    app.show_page("settings", animate=False)
    assert hasattr(settings, "auto_check_update_var")
    assert hasattr(settings, "check_update_button")
    assert str(settings.check_update_button.cget("text")) == "检查更新"

    settings.auto_check_update_var.set(False)
    settings.save()
    assert app.config.auto_check_update is False
    assert Config.load().auto_check_update is False

    settings.auto_check_update_var.set(True)
    settings.save()
    assert app.config.auto_check_update is True
    assert Config.load().auto_check_update is True


def test_settings_update_status_and_check_button(app, monkeypatch):
    settings = app.pages["settings"]
    app.show_page("settings", animate=False)
    assert settings.update_status_var.get() == "点击右侧检查最新正式版"
    calls = []
    monkeypatch.setattr(
        app,
        "check_for_updates_async",
        lambda **kwargs: calls.append(kwargs),
    )
    settings._check_update()
    assert calls == [{"manual": True}]

    settings.set_update_status("正在检查更新…", checking=True)
    assert settings.update_status_var.get() == "正在检查更新…"
    assert str(settings.check_update_button.cget("state")) == "disabled"
    settings.set_update_status("检查更新失败", checking=False)
    assert str(settings.check_update_button.cget("state")) == "normal"


# ------------------------------------------------------------------ 检查更新消息流


def test_silent_check_failure_does_not_popup(app, monkeypatch):
    def fail(**kwargs):
        raise ui_app.updater.UpdateError("CNB 不可用")

    monkeypatch.setattr(ui_app.updater, "check_for_update", fail)
    app.check_for_updates_async(manual=False)
    _wait_update_done(app)
    assert not any(kind == "error" for kind, _text in app.dialogs)
    assert app.pages["settings"].update_status_var.get() == "检查更新失败"


def test_manual_check_latest_shows_info(app, monkeypatch):
    monkeypatch.setattr(
        ui_app.updater, "check_for_update", lambda *a, **k: (None, [])
    )
    app.check_for_updates_async(manual=True)
    _wait_update_done(app)
    assert any(kind == "info" and "已是最新版本" in text for kind, text in app.dialogs)
    assert (
        app.pages["settings"].update_status_var.get()
        == f"已是最新版本（{__version__}）"
    )


def test_manual_check_new_version_opens_dialog(app, monkeypatch):
    info = _update_info()
    monkeypatch.setattr(
        ui_app.updater, "check_for_update", lambda *a, **k: (info, [])
    )
    opened = []
    monkeypatch.setattr(
        app, "open_update_dialog", lambda item: opened.append(item)
    )
    app.check_for_updates_async(manual=True)
    _wait_update_done(app)
    assert opened == [info]
    assert (
        app.pages["settings"].update_status_var.get()
        == f"发现新版本 {info.version}"
    )


def test_skipped_version_does_not_open_dialog(app, monkeypatch):
    info = _update_info()
    app.config.skipped_update_version = info.version
    monkeypatch.setattr(
        ui_app.updater, "check_for_update", lambda *a, **k: (info, [])
    )
    opened = []
    monkeypatch.setattr(
        app, "open_update_dialog", lambda item: opened.append(item)
    )
    app.check_for_updates_async(manual=False)
    _wait_update_done(app)
    assert opened == []


# ------------------------------------------------------------------ 更新弹窗


def test_update_dialog_source_mode_offers_download_page(app):
    from gelauncher.ui.update_dialog import UpdateDialog

    info = _update_info(notes="## 新版本 0.2.0\n\n- 修复 `abc` 问题\n- **重点**优化")
    dialog = UpdateDialog(
        app.root,
        app,
        info,
        can_self_update_fn=lambda: (False, None, "source"),
    )
    try:
        app.root.update_idletasks()
        assert str(dialog.title()) == f"发现新版本 {info.version}"
        assert (
            str(dialog.version_badge_label.cget("text"))
            == f"{__version__} → {info.version}"
        )
        assert str(dialog.source_meta_label.cget("text")) == "来源  CNB 国内镜像"
        assert str(dialog.size_meta_label.cget("text")) == "大小  2.0 MB"
        assert "·" not in str(dialog.source_meta_label.cget("text"))
        assert "·" not in str(dialog.size_meta_label.cget("text"))
        assert str(dialog.open_page_button.cget("text")) == "打开下载页"
        assert "源码或目录版运行" in dialog.status_var.get()
        rendered = dialog.notes_text.get("1.0", "end")
        assert "该版本未附带更新说明" not in rendered
        assert "新版本 0.2.0" in rendered
        assert "##" not in rendered
        assert "`" not in rendered
        assert "**" not in rendered
        assert "• 修复 abc 问题" in rendered
        # 平时隐藏进度条，不显示带蓝点的空条
        assert dialog.progress_bar.winfo_manager() == ""
    finally:
        dialog.destroy()


def test_update_dialog_self_update_skip_persists_version(app, tmp_path: Path):
    from gelauncher.ui.update_dialog import UpdateDialog

    info = _update_info("0.2.0")
    target = tmp_path / "GeLauncher.exe"
    dialog = UpdateDialog(
        app.root,
        app,
        info,
        can_self_update_fn=lambda: (True, target, "nuitka-onefile"),
    )
    try:
        app.root.update_idletasks()
        assert str(dialog.update_button.cget("text")) == "立即更新"
        assert str(dialog.skip_button.cget("text")) == "跳过此版本"
        assert str(dialog.later_button.cget("text")) == "稍后提醒"
        assert dialog.progress_bar.winfo_manager() == ""
        dialog._skip_version()
    finally:
        if not dialog._destroyed:
            dialog.destroy()
    assert app.config.skipped_update_version == "0.2.0"
    assert Config.load().skipped_update_version == "0.2.0"


# ------------------------------------------------------------------ 矢量图标


def test_nav_icons_and_vector_ctk_image_without_pil(app, monkeypatch):
    import customtkinter as ctk

    from gelauncher.ui import icons

    for kind in ("versions", "accounts", "settings"):
        img = icons.nav_icon(app.root, kind, 18, "#1a1a1a")
        assert isinstance(img, tkinter.PhotoImage)
        assert (int(img.width()), int(img.height())) == (18, 18)
        assert icons.nav_icon(app.root, kind, 18, "#1a1a1a") is img

        vector = icons.nav_ctk_image(
            app.root,
            kind,
            size=18,
            light_color="#1a1a1a",
            dark_color="#f2f2f2",
        )
        assert isinstance(vector, ctk.CTkImage)
        assert isinstance(vector, icons.VectorCTkImage)
        light = vector.create_scaled_photo_image(1.0, "light")
        dark = vector.create_scaled_photo_image(1.0, "dark")
        scaled = vector.create_scaled_photo_image(1.5, "light")
        assert isinstance(light, tkinter.PhotoImage)
        assert (int(light.width()), int(light.height())) == (18, 18)
        assert (int(dark.width()), int(dark.height())) == (18, 18)
        assert (int(scaled.width()), int(scaled.height())) == (27, 27)

    real_import = builtins.__import__

    def block_pil(name, *args, **kwargs):
        if name == "PIL" or name.startswith("PIL."):
            raise ImportError("PIL blocked for test")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", block_pil)
    fresh = icons.nav_icon(app.root, "settings", 21, "#123456")
    assert isinstance(fresh, tkinter.PhotoImage)
    assert int(fresh.width()) == 21


def test_sidebar_nav_uses_vector_icons_and_updates_active(app):
    from gelauncher.ui import icons

    assert tuple(ui_app.NAV_ITEMS) == (
        ("versions", "版本"),
        ("accounts", "账号"),
        ("settings", "设置"),
    )
    sidebar_nav = app._sidebar_nav
    assert sidebar_nav.winfo_children() == []
    assert sidebar_nav.active_key == app.current_page == "versions"
    for key, label in ui_app.NAV_ITEMS:
        button = app.nav_buttons[key]
        assert str(button.cget("text")) == label
        assert str(button.cget("compound")) == "left"
        assert str(button.cget("anchor")) == "w"
        normal, active = app._nav_icons[key]
        assert isinstance(normal, icons.VectorCTkImage)
        assert isinstance(active, icons.VectorCTkImage)
        expected = active if key == app.current_page else normal
        assert button.cget("image") is expected

    app.show_page("accounts", animate=False)
    app.root.update_idletasks()
    assert sidebar_nav.active_key == "accounts"
    assert sidebar_nav.winfo_children() == []
    assert app.nav_buttons["accounts"].cget("image") is app._nav_icons["accounts"][1]
    for key in ("versions", "settings"):
        assert app.nav_buttons[key].cget("image") is app._nav_icons[key][0]


# ------------------------------------------------------------------ 应用更新 / UAC


def test_apply_downloaded_update_uac_cancel_reacquires_lock(
    app, tmp_path: Path, monkeypatch
):
    from gelauncher.ui import confirm as confirm_module

    info = _update_info("0.2.0")
    downloaded = tmp_path / "downloaded.exe"
    target = tmp_path / "GeLauncher.exe"
    downloaded.write_bytes(b"new")
    target.write_bytes(b"old")

    calls = []
    monkeypatch.setattr(ui_app.updater, "is_dir_writable", lambda _p: False)

    def fake_launch(new_exe, target_exe, **kwargs):
        calls.append((new_exe, target_exe, kwargs))
        raise ui_app.updater.UpdateCancelledError("已取消管理员授权")

    monkeypatch.setattr(ui_app.updater, "launch_update_helper", fake_launch)
    asked = []
    monkeypatch.setattr(
        confirm_module,
        "ask_confirm",
        lambda parent, **kwargs: asked.append(kwargs) or True,
    )
    events = []
    monkeypatch.setattr(
        ui_app.single_instance,
        "release",
        lambda: events.append("release"),
    )
    monkeypatch.setattr(
        ui_app.single_instance,
        "acquire",
        lambda *a, **k: events.append(("acquire", a, k)) or True,
    )

    result = app.apply_downloaded_update(downloaded, target, info)
    assert result is False
    assert len(calls) == 1
    assert calls[0][2]["elevate"] is True
    assert calls[0][2]["new_version"] == "0.2.0"
    assert calls[0][2]["old_version"] == __version__
    assert [entry["title"] for entry in asked] == ["需要管理员权限"]
    assert asked[0]["confirm_text"] == "继续"
    assert events == ["release", ("acquire", (), {})]
    assert app.status_var.get() == "已取消管理员授权"
    assert bool(app.root.winfo_exists()) is True
    assert not any(kind == "error" for kind, _text in app.dialogs)


# ------------------------------------------------------------------ 发布脚本


def _load_publish_module():
    path = Path(__file__).resolve().parent.parent / "scripts" / "publish_release.py"
    spec = importlib.util.spec_from_file_location("publish_release_test", path)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


def test_prepare_artifacts(tmp_path: Path):
    module = _load_publish_module()
    dist = tmp_path / "dist"
    dist.mkdir()
    source = dist / "GeLauncher.exe"
    payload = b"MZ" + b"artifact" * 100
    source.write_bytes(payload)
    digest = hashlib.sha256(payload).hexdigest()

    versioned, sums, returned = module.prepare_artifacts(source, "0.2.0", dist)
    assert versioned == dist / "GeLauncher-0.2.0.exe"
    assert versioned.read_bytes() == payload
    assert returned == digest
    assert sums == dist / "SHA256SUMS.txt"
    assert sums.read_text(encoding="utf-8") == (
        f"{digest}  GeLauncher-0.2.0.exe\n"
    )

    # 源路径已经就是版本化副本时不再重复复制
    versioned2, sums2, digest2 = module.prepare_artifacts(
        versioned, "0.2.0", dist
    )
    assert versioned2 == versioned
    assert sums2.read_text(encoding="utf-8") == (
        f"{digest2}  GeLauncher-0.2.0.exe\n"
    )


class _FakeHTTPResponse:
    def __init__(self, data: bytes = b"", status: int = 200):
        self._data = data
        self.status = status

    def read(self) -> bytes:
        return self._data

    def close(self) -> None:
        pass


def _header(request, name: str):
    for key, value in request.headers.items():
        if key.lower() == name.lower():
            return value
    return None


def test_publish_to_cnb_full_mock_http(tmp_path: Path, monkeypatch):
    module = _load_publish_module()
    exe = tmp_path / "GeLauncher-0.2.0.exe"
    sums = tmp_path / "SHA256SUMS.txt"
    exe.write_bytes(b"MZ-exe-bytes")
    sums.write_text("a" * 64 + "  GeLauncher-0.2.0.exe\n", encoding="utf-8")

    requests = []

    def fake_urlopen(request, timeout=None):
        method = request.get_method()
        url = request.full_url
        requests.append(
            {
                "method": method,
                "url": url,
                "headers": dict(request.headers),
                "data": request.data or b"",
                "request": request,
            }
        )
        if method == "GET" and "/-/releases/tags/" in url:
            raise urllib.error.HTTPError(url, 404, "Not Found", {}, None)
        if method == "POST" and url.endswith("/-/releases"):
            return _FakeHTTPResponse(json.dumps({"id": "rid-9"}).encode())
        if method == "POST" and url.endswith("/asset-upload-url"):
            body = json.loads(request.data.decode("utf-8"))
            name = body["asset_name"]
            return _FakeHTTPResponse(
                json.dumps(
                    {
                        "upload_url": f"https://upload.example/{name}",
                        "verify_url": f"https://verify.example/{name}",
                    }
                ).encode()
            )
        if method == "PUT":
            return _FakeHTTPResponse(b"")
        if method == "POST" and url.startswith("https://verify.example/"):
            return _FakeHTTPResponse(b"")
        raise AssertionError(f"未预期的请求：{method} {url}")

    monkeypatch.setattr(
        module.urllib.request, "urlopen", fake_urlopen
    )
    result = module.publish_to_cnb(
        "studentbuilding-studio/GeLauncher",
        "v0.2.0",
        "GeLauncher 0.2.0",
        "更新说明",
        [exe, sums],
        "secret-token",
    )
    assert result == "rid-9"
    methods = [item["method"] for item in requests]
    assert methods == [
        "GET",
        "POST",
        "POST",
        "PUT",
        "POST",
        "POST",
        "PUT",
        "POST",
    ]
    get_req = requests[0]
    assert get_req["url"] == (
        "https://api.cnb.cool/studentbuilding-studio/GeLauncher"
        "/-/releases/tags/v0.2.0"
    )
    assert _header(get_req["request"], "Authorization") == "Bearer secret-token"

    create_req = requests[1]
    assert create_req["url"] == (
        "https://api.cnb.cool/studentbuilding-studio/GeLauncher/-/releases"
    )
    create_body = json.loads(create_req["data"].decode("utf-8"))
    assert create_body == {
        "tag_name": "v0.2.0",
        "target_commitish": "main",
        "name": "GeLauncher 0.2.0",
        "body": "更新说明",
        "draft": False,
        "prerelease": False,
        "make_latest": "true",
    }
    assert _header(create_req["request"], "Authorization") == "Bearer secret-token"

    upload_url_req = requests[2]
    upload_body = json.loads(upload_url_req["data"].decode("utf-8"))
    assert upload_body == {
        "asset_name": exe.name,
        "size": len(b"MZ-exe-bytes"),
        "overwrite": True,
        "ttl": 0,
    }
    put_req = requests[3]
    assert put_req["url"] == f"https://upload.example/{exe.name}"
    assert put_req["data"] == b"MZ-exe-bytes"
    assert _header(put_req["request"], "Content-Type") == "application/octet-stream"
    assert _header(put_req["request"], "Content-Length") == str(len(b"MZ-exe-bytes"))
    verify_req = requests[4]
    assert verify_req["url"] == f"https://verify.example/{exe.name}"
    assert _header(verify_req["request"], "Authorization") == "Bearer secret-token"

    # 第二个附件（SHA256SUMS.txt）也走完整上传+校验
    assert requests[5]["url"].endswith("/asset-upload-url")
    assert requests[6]["url"] == f"https://upload.example/{sums.name}"
    assert requests[7]["url"] == f"https://verify.example/{sums.name}"
    assert all("secret-token" not in item["url"] for item in requests)


def test_publish_to_cnb_reuses_existing_release(tmp_path: Path, monkeypatch):
    module = _load_publish_module()
    file = tmp_path / "GeLauncher-0.2.0.exe"
    file.write_bytes(b"MZ")
    requests = []

    def fake_urlopen(request, timeout=None):
        method = request.get_method()
        url = request.full_url
        requests.append((method, url, request))
        if method == "GET":
            return _FakeHTTPResponse(json.dumps({"release_id": "rid-1"}).encode())
        if method == "POST" and url.endswith("/asset-upload-url"):
            return _FakeHTTPResponse(
                json.dumps(
                    {
                        "upload_url": "https://upload.example/x",
                        "verify_url": "https://verify.example/x",
                    }
                ).encode()
            )
        return _FakeHTTPResponse(b"")

    monkeypatch.setattr(module.urllib.request, "urlopen", fake_urlopen)
    release_id = module.publish_to_cnb(
        "studentbuilding-studio/GeLauncher",
        "v0.2.0",
        "title",
        "body",
        [file],
        "token",
    )
    assert release_id == "rid-1"
    assert [method for method, _url, _req in requests] == [
        "GET",
        "POST",
        "PUT",
        "POST",
    ]
    assert not any(
        method == "POST" and url.endswith("/-/releases")
        for method, url, _req in requests
    )


def test_resolve_cnb_token_priority(tmp_path: Path, monkeypatch):
    module = _load_publish_module()
    secret_file = tmp_path / "cnb_token"
    secret_file.write_text(
        "# 注释行\n\n  file-token-123  \nsecond-line\n", encoding="utf-8"
    )
    default_file = tmp_path / "default_token"
    default_file.write_text("# header\ndefault-token\n", encoding="utf-8")
    monkeypatch.setattr(module, "DEFAULT_CNB_TOKEN_FILE", default_file)
    monkeypatch.setenv("CNB_TOKEN", "env-token")
    monkeypatch.setenv("CNB_ACCESS_TOKEN", "access-token")

    token, source = module.resolve_cnb_token(secret_file)
    assert token == "file-token-123"
    assert str(secret_file) in source
    assert "file-token-123" not in source

    token, source = module.resolve_cnb_token()
    assert token == "env-token"
    assert "CNB_TOKEN" in source
    assert "env-token" not in source

    monkeypatch.delenv("CNB_TOKEN")
    token, source = module.resolve_cnb_token()
    assert token == "access-token"
    assert "CNB_ACCESS_TOKEN" in source

    monkeypatch.delenv("CNB_ACCESS_TOKEN")
    token, source = module.resolve_cnb_token()
    assert token == "default-token"
    assert str(default_file) in source

    missing = tmp_path / "missing_token"
    monkeypatch.setattr(module, "DEFAULT_CNB_TOKEN_FILE", missing)
    assert module.resolve_cnb_token() == ("", "")
    assert module.resolve_cnb_token(missing) == ("", "")


def test_push_to_cnb_uses_extra_header_and_redacts(tmp_path: Path, monkeypatch):
    module = _load_publish_module()
    token = "s3cr3t-token"
    expected = base64.b64encode(f"cnb:{token}".encode("utf-8")).decode("ascii")
    calls: list[tuple[list[str], dict]] = []

    def fake_run(cmd, **kwargs):
        calls.append((list(cmd), kwargs))
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr(module.subprocess, "run", fake_run)
    module.push_to_cnb(
        "studentbuilding-studio/GeLauncher", "main", "v1.2.3", token
    )
    cmd, kwargs = calls[0]
    assert "-c" in cmd
    header_arg = next(arg for arg in cmd if arg.startswith("http.extraHeader="))
    assert header_arg == f"http.extraHeader=Authorization: Basic {expected}"
    assert "push" in cmd
    assert "https://cnb.cool/studentbuilding-studio/GeLauncher.git" in cmd
    assert cmd[-2:] == ["main", "v1.2.3"]
    assert token not in " ".join(cmd)
    assert kwargs.get("check") is True

    def failing_run(cmd, **kwargs):
        raise subprocess.CalledProcessError(
            1, cmd, output="", stderr=f"fatal auth {token} / {expected}"
        )

    monkeypatch.setattr(module.subprocess, "run", failing_run)
    with pytest.raises(RuntimeError) as excinfo:
        module.push_to_cnb(
            "studentbuilding-studio/GeLauncher", "main", "v1.2.3", token
        )
    message = str(excinfo.value)
    assert token not in message
    assert expected not in message
    assert "***" in message


def test_publish_to_github_uses_notes_file_for_multiline_body(tmp_path: Path, monkeypatch):
    module = _load_publish_module()
    exe = tmp_path / "GeLauncher-0.1.6.1.exe"
    sums = tmp_path / "SHA256SUMS.txt"
    exe.write_bytes(b"MZ")
    sums.write_text("a" * 64 + "  GeLauncher-0.1.6.1.exe\n", encoding="utf-8")

    body = "GeLauncher 0.1.6.1\n\n问题修复：\n- 第一条\n- 第二条\n"
    recorded: list[tuple[list[str], str]] = []
    notes_paths: list[Path] = []

    monkeypatch.setattr(module, "_find_gh", lambda: r"C:\fake\gh.cmd")

    def fake_run_create(cmd, **kwargs):
        cmd_list = list(cmd)
        if cmd_list[1:3] == ["release", "view"]:
            return subprocess.CompletedProcess(cmd_list, 1, stdout="", stderr="not found")
        notes_text = ""
        if "--notes-file" in cmd_list:
            nf = Path(cmd_list[cmd_list.index("--notes-file") + 1])
            notes_paths.append(nf)
            notes_text = nf.read_text(encoding="utf-8")
        recorded.append((cmd_list, notes_text))
        return subprocess.CompletedProcess(cmd_list, 0, stdout="", stderr="")

    monkeypatch.setattr(module.subprocess, "run", fake_run_create)
    module.publish_to_github(
        "StudentBuilding-Studio/GeLauncher",
        "v0.1.6.1",
        "GeLauncher 0.1.6.1",
        body,
        [exe, sums],
    )
    assert len(recorded) == 1
    cmd_list, notes_text = recorded[0]
    assert cmd_list[1:4] == ["release", "create", "v0.1.6.1"]
    assert "--notes" not in cmd_list
    assert "--notes-file" in cmd_list
    assert all("\n" not in arg and "\r" not in arg for arg in cmd_list)
    assert str(exe) in cmd_list and str(sums) in cmd_list
    assert notes_text == body
    assert notes_paths and not notes_paths[-1].exists()

    # 已存在 Release 时应同步 upload 附件并 edit --notes-file
    recorded.clear()
    notes_paths.clear()

    def fake_run_existing(cmd, **kwargs):
        cmd_list = list(cmd)
        if cmd_list[1:3] == ["release", "view"]:
            return subprocess.CompletedProcess(cmd_list, 0, stdout="ok", stderr="")
        notes_text = ""
        if "--notes-file" in cmd_list:
            nf = Path(cmd_list[cmd_list.index("--notes-file") + 1])
            notes_paths.append(nf)
            notes_text = nf.read_text(encoding="utf-8")
        recorded.append((cmd_list, notes_text))
        return subprocess.CompletedProcess(cmd_list, 0, stdout="", stderr="")

    monkeypatch.setattr(module.subprocess, "run", fake_run_existing)
    module.publish_to_github(
        "StudentBuilding-Studio/GeLauncher",
        "v0.1.6.1",
        "GeLauncher 0.1.6.1",
        body,
        [exe, sums],
    )
    assert [cmd[1:3] for cmd, _ in recorded] == [
        ["release", "upload"],
        ["release", "edit"],
    ]
    assert "--notes" not in recorded[1][0]
    assert recorded[1][1] == body
    assert notes_paths and not notes_paths[-1].exists()
