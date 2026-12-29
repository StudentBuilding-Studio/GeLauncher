"""自动更新核心：版本比较、多源拉取、强制校验、无脚本自更新与清理。"""

from __future__ import annotations

import hashlib
import json
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from gelauncher.core import updater
from gelauncher.core.updater import (
    CNB_LATEST_URL,
    GITHUB_LATEST_URL,
    UpdateCancelledError,
    UpdateError,
    UpdateInfo,
    apply_update,
    check_for_update,
    cleanup_after_update,
    download_update,
    fetch_from_cnb,
    fetch_from_github,
    is_newer,
    is_prerelease_tag,
    launch_update_helper,
    normalize_version,
    parse_sha256sums,
    parse_version,
    pick_exe_asset,
    resolve_install_target,
)


class FakeResponse:
    def __init__(self, data: bytes, status: int = 200, headers: dict | None = None):
        self._data = data
        self._pos = 0
        self.status = status
        self.headers = headers or {}

    def read(self, n: int = -1) -> bytes:
        if n is None or n < 0:
            chunk = self._data[self._pos :]
            self._pos = len(self._data)
            return chunk
        chunk = self._data[self._pos : self._pos + n]
        self._pos += len(chunk)
        return chunk

    def close(self) -> None:
        pass

    def getcode(self) -> int:
        return self.status

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class FakeOpener:
    def __init__(self, routes: dict[str, object]):
        self.routes = routes
        self.requests = []

    def open(self, request, timeout=None):
        self.requests.append(request)
        url = request.full_url
        if url not in self.routes:
            raise AssertionError(f"未预期的请求：{url}")
        route = self.routes[url]
        if isinstance(route, Exception):
            raise route
        if isinstance(route, bytes):
            return FakeResponse(route)
        return route


def _info(version: str = "0.2.0", **overrides) -> UpdateInfo:
    payload = b"MZ" + b"launcher-binary" * 100
    base = UpdateInfo(
        version=version,
        tag=f"v{version}",
        title=f"GeLauncher {version}",
        notes="notes",
        published_at="2025-01-01T00:00:00Z",
        asset_name=f"GeLauncher-{version}.exe",
        download_url=f"https://example.invalid/{version}.exe",
        sha256=hashlib.sha256(payload).hexdigest(),
        size=len(payload),
        source="cnb",
        release_url="https://example.invalid/release",
    )
    return replace(base, **overrides)


# ------------------------------------------------------------------ 版本比较


def test_version_normalize_and_parse():
    assert normalize_version(" v0.1.5 ") == "0.1.5"
    assert normalize_version("V1.2") == "1.2"
    assert parse_version("v1.2.3") == (1, 2, 3)
    assert parse_version("1.2") == (1, 2)
    with pytest.raises(ValueError):
        parse_version("abc")
    with pytest.raises(ValueError):
        parse_version("")


def test_prerelease_detection_and_newer():
    for tag in ("v0.1.5-alpha", "0.1.5-beta.1", "0.1.5-rc1", "0.1.5-dev", "0.1.5-pre"):
        assert is_prerelease_tag(tag) is True
    for tag in ("v0.1.5", "0.1.5", "1.2.3"):
        assert is_prerelease_tag(tag) is False

    assert is_newer("0.1.5", "0.1.4") is True
    assert is_newer("v0.2", "0.1.9") is True
    assert is_newer("0.1.4", "0.1.4") is False
    assert is_newer("0.1.4", "0.1.5") is False
    assert is_newer("0.1.5-beta", "0.1.4") is False
    assert is_newer("garbage", "0.1.4") is False


# ------------------------------------------------------------------ 校验与资产挑选


def test_parse_sha256sums_formats_and_strict_hex():
    digest = "a" * 64
    other = "B" * 64
    text = "\n".join(
        [
            f"{digest}  GeLauncher-0.2.0.exe",
            f"{other} *dist/GeLauncher.exe",
            "z" * 64 + "  bad-length.exe",
            "1234  too-short.exe",
            "",
        ]
    )
    sums = parse_sha256sums(text)
    assert sums["gelauncher-0.2.0.exe"] == digest
    assert sums["dist/gelauncher.exe"] == other.lower()
    assert sums["gelauncher.exe"] == other.lower()
    assert "bad-length.exe" not in sums
    assert "too-short.exe" not in sums


def test_pick_exe_asset_prefers_version_then_prefix_then_bare():
    assets = [
        {"name": "notes.txt"},
        {"name": "GeLauncher.exe"},
        {"name": "GeLauncher-0.2.0.exe"},
    ]
    assert pick_exe_asset(assets, "0.2.0")["name"] == "GeLauncher-0.2.0.exe"
    assert pick_exe_asset([{"name": "notes.txt"}, {"name": "GeLauncher.exe"}], "0.3.0")[
        "name"
    ] == "GeLauncher.exe"
    assets2 = [
        {"name": "GeLauncher.exe"},
        {"name": "GeLauncher-0.1.9-beta.exe"},
    ]
    assert pick_exe_asset(assets2, "0.3.0")["name"] == "GeLauncher-0.1.9-beta.exe"
    assert pick_exe_asset([{"name": "readme.md"}], "0.2.0") is None


# ------------------------------------------------------------------ 多源拉取


def test_fetch_from_cnb_uses_browser_download_url_and_hash_value():
    digest = "a" * 64
    payload = {
        "tag_name": "v0.2.0",
        "name": "GeLauncher 0.2.0",
        "body": "更新说明",
        "published_at": "2025-01-02T00:00:00Z",
        "draft": False,
        "prerelease": False,
        "assets": [
            {
                "name": "GeLauncher-0.2.0.exe",
                "browser_download_url": "https://cnb.cool/download/GeLauncher-0.2.0.exe",
                "url": "https://cnb.cool/auth-only/GeLauncher-0.2.0.exe",
                "hash_algo": "sha256",
                "hash_value": digest,
                "size": 1234,
            }
        ],
    }
    opener = FakeOpener({CNB_LATEST_URL: json.dumps(payload).encode()})
    info = fetch_from_cnb(opener=opener)
    assert info is not None
    assert info.version == "0.2.0"
    assert info.source == "cnb"
    assert info.download_url == "https://cnb.cool/download/GeLauncher-0.2.0.exe"
    assert info.sha256 == digest
    assert info.size == 1234
    assert info.release_url == (
        "https://cnb.cool/studentbuilding-studio/GeLauncher/-/releases/tag/v0.2.0"
    )
    request = opener.requests[0]
    assert request.full_url == CNB_LATEST_URL
    assert request.get_header("User-agent").startswith("gelauncher/")
    assert request.get_header("Accept") == "application/json"


@pytest.mark.parametrize(
    "overrides",
    [
        {"draft": True},
        {"prerelease": True},
        {"tag_name": "v0.2.0-beta.1"},
    ],
)
def test_fetch_from_cnb_skips_draft_and_prerelease(overrides):
    payload = {
        "tag_name": "v0.2.0",
        "name": "GeLauncher 0.2.0",
        "assets": [
            {
                "name": "GeLauncher-0.2.0.exe",
                "browser_download_url": "https://cnb.cool/download/GeLauncher-0.2.0.exe",
                "hash_algo": "sha256",
                "hash_value": "a" * 64,
            }
        ],
    }
    payload.update(overrides)
    opener = FakeOpener({CNB_LATEST_URL: json.dumps(payload).encode()})
    assert fetch_from_cnb(opener=opener) is None


def test_fetch_from_cnb_falls_back_to_sha256sums_txt():
    digest = "c" * 64
    sums_url = "https://cnb.cool/download/SHA256SUMS.txt"
    payload = {
        "tag_name": "v0.2.0",
        "name": "GeLauncher 0.2.0",
        "assets": [
            {
                "name": "GeLauncher-0.2.0.exe",
                "browser_download_url": "https://cnb.cool/download/GeLauncher-0.2.0.exe",
                "url": "https://cnb.cool/auth-only/GeLauncher-0.2.0.exe",
            },
            {
                "name": "SHA256SUMS.txt",
                "browser_download_url": sums_url,
                "url": "https://cnb.cool/auth-only/SHA256SUMS.txt",
            },
        ],
    }
    opener = FakeOpener(
        {
            CNB_LATEST_URL: json.dumps(payload).encode(),
            sums_url: f"{digest}  GeLauncher-0.2.0.exe\n".encode(),
        }
    )
    info = fetch_from_cnb(opener=opener)
    assert info is not None
    assert info.sha256 == digest
    assert opener.requests[-1].full_url == sums_url


def test_fetch_from_github_reads_digest_or_sums_and_skips_prerelease():
    digest = "d" * 64
    payload = {
        "tag_name": "v0.2.0",
        "name": "GeLauncher 0.2.0",
        "body": "notes",
        "published_at": "2025-01-02T00:00:00Z",
        "html_url": "https://github.com/StudentBuilding-Studio/GeLauncher/releases/tag/v0.2.0",
        "draft": False,
        "prerelease": False,
        "assets": [
            {
                "name": "GeLauncher-0.2.0.exe",
                "browser_download_url": "https://github.com/download/GeLauncher-0.2.0.exe",
                "digest": f"sha256:{digest}",
                "size": 42,
            }
        ],
    }
    opener = FakeOpener({GITHUB_LATEST_URL: json.dumps(payload).encode()})
    info = fetch_from_github(opener=opener)
    assert info is not None
    assert info.sha256 == digest
    assert info.source == "github"
    assert info.release_url.startswith("https://github.com/")
    request = opener.requests[0]
    assert request.get_header("Accept") == "application/vnd.github+json"
    assert request.get_header("User-agent").startswith("gelauncher/")

    sums_url = "https://github.com/download/SHA256SUMS.txt"
    payload2 = dict(payload)
    payload2["assets"] = [
        {
            "name": "GeLauncher-0.2.0.exe",
            "browser_download_url": "https://github.com/download/GeLauncher-0.2.0.exe",
        },
        {"name": "SHA256SUMS.txt", "browser_download_url": sums_url},
    ]
    opener2 = FakeOpener(
        {
            GITHUB_LATEST_URL: json.dumps(payload2).encode(),
            sums_url: f"{'e' * 64} *GeLauncher-0.2.0.exe\n".encode(),
        }
    )
    info2 = fetch_from_github(opener=opener2)
    assert info2 is not None
    assert info2.sha256 == "e" * 64

    payload3 = dict(payload, prerelease=True)
    opener3 = FakeOpener({GITHUB_LATEST_URL: json.dumps(payload3).encode()})
    assert fetch_from_github(opener=opener3) is None


def test_check_for_update_falls_back_from_cnb_to_github(monkeypatch):
    info = _info(source="github")

    def broken(**kwargs):
        raise UpdateError("CNB 不可用")

    def works(**kwargs):
        return info

    monkeypatch.setattr(updater, "fetch_from_cnb", broken)
    monkeypatch.setattr(updater, "fetch_from_github", works)
    result, errors = check_for_update("0.1.4")
    assert result == info
    assert any("CNB" in error for error in errors)


def test_check_for_update_all_sources_fail_raises():
    def broken1(**kwargs):
        raise UpdateError("源1挂了")

    def broken2(**kwargs):
        raise UpdateError("源2挂了")

    with pytest.raises(UpdateError) as excinfo:
        check_for_update("0.1.4", providers=[broken1, broken2])
    message = str(excinfo.value)
    assert "源1挂了" in message and "源2挂了" in message


def test_check_for_update_latest_returns_none(monkeypatch):
    info = _info(version="0.1.4")
    monkeypatch.setattr(updater, "fetch_from_cnb", lambda **kwargs: info)
    monkeypatch.setattr(updater, "fetch_from_github", lambda **kwargs: _info(version="0.2.0"))
    result, errors = check_for_update("0.1.4")
    assert result is None
    assert errors == []


def test_check_for_update_prefer_official_order(monkeypatch):
    calls: list[str] = []
    info = _info(source="github")

    def cnb(**kwargs):
        calls.append("cnb")
        return _info(source="cnb")

    def github(**kwargs):
        calls.append("github")
        return info

    monkeypatch.setattr(updater, "fetch_from_cnb", cnb)
    monkeypatch.setattr(updater, "fetch_from_github", github)
    result, _ = check_for_update("0.1.4", prefer_official=True)
    assert result == info
    assert calls == ["github"]


# ------------------------------------------------------------------ 下载与校验


def test_download_update_success_and_progress(tmp_path: Path):
    payload = b"MZ" + b"payload" * 20000
    info = _info(
        download_url="https://example.invalid/download.exe",
        sha256=hashlib.sha256(payload).hexdigest(),
        size=len(payload),
    )
    opener = FakeOpener({info.download_url: payload})
    events: list[tuple[int, int, str]] = []
    out = download_update(
        info,
        tmp_path,
        progress=lambda done, total, stage: events.append((done, total, stage)),
        opener=opener,
    )
    assert out == tmp_path / "GeLauncher-0.2.0.exe"
    assert out.read_bytes() == payload
    assert not (tmp_path / "GeLauncher-0.2.0.exe.part").exists()
    assert events and events[-1][0] == len(payload)


def test_download_update_rejects_missing_sha(tmp_path: Path):
    info = _info(sha256="")
    with pytest.raises(UpdateError, match="SHA-256"):
        download_update(info, tmp_path, opener=FakeOpener({}))
    assert not list(tmp_path.iterdir())


def test_download_update_rejects_bad_sha_and_cleans_part(tmp_path: Path):
    payload = b"MZ" + b"x" * 100
    info = _info(
        download_url="https://example.invalid/download.exe",
        sha256="0" * 64,
        size=len(payload),
    )
    opener = FakeOpener({info.download_url: payload})
    with pytest.raises(UpdateError, match="SHA-256"):
        download_update(info, tmp_path, opener=opener)
    assert not (tmp_path / "GeLauncher-0.2.0.exe.part").exists()
    assert not (tmp_path / "GeLauncher-0.2.0.exe").exists()


def test_download_update_rejects_non_mz_and_cleans_part(tmp_path: Path):
    payload = b"<html>error</html>"
    info = _info(
        download_url="https://example.invalid/download.exe",
        sha256=hashlib.sha256(payload).hexdigest(),
        size=len(payload),
    )
    with pytest.raises(UpdateError, match="MZ"):
        download_update(info, tmp_path, opener=FakeOpener({info.download_url: payload}))
    assert not list(tmp_path.iterdir())


def test_download_update_cancel_cleans_part(tmp_path: Path):
    payload = b"MZ" + b"y" * (200 * 1024)
    info = _info(
        download_url="https://example.invalid/download.exe",
        sha256=hashlib.sha256(payload).hexdigest(),
        size=len(payload),
    )

    class CancelAfterFirst:
        def __init__(self):
            self.calls = 0

        def check(self):
            self.calls += 1
            return self.calls > 1

    with pytest.raises(UpdateCancelledError):
        download_update(
            info,
            tmp_path,
            cancel=CancelAfterFirst(),
            opener=FakeOpener({info.download_url: payload}),
        )
    assert not (tmp_path / "GeLauncher-0.2.0.exe.part").exists()


# ------------------------------------------------------------------ 目标路径 / 替换


def test_resolve_install_target():
    assert resolve_install_target(Path("C:/x/GeLauncher-0.1.4.exe"), "0.1.5") == Path(
        "C:/x/GeLauncher-0.1.5.exe"
    )
    assert resolve_install_target(Path("C:/x/GeLauncher.exe"), "0.1.5") == Path(
        "C:/x/GeLauncher.exe"
    )


def test_apply_update_replaces_and_cleans_backup(tmp_path: Path, monkeypatch):
    target = tmp_path / "GeLauncher.exe"
    source = tmp_path / "downloaded.exe"
    target.write_bytes(b"old")
    source.write_bytes(b"new-binary")
    monkeypatch.setattr(updater, "wait_for_process_exit", lambda pid, timeout=15.0: True)
    monkeypatch.setattr(updater.subprocess, "Popen", lambda *a, **k: None)

    result = apply_update(
        target,
        source_exe=source,
        old_pid=123,
        new_version="0.2.0",
        relaunch=False,
    )
    assert result == target
    assert target.read_bytes() == b"new-binary"
    assert not (tmp_path / "GeLauncher.exe.old").exists()
    assert not (tmp_path / "GeLauncher.exe.new").exists()


def test_apply_update_failure_rolls_back_original(tmp_path: Path, monkeypatch):
    target = tmp_path / "GeLauncher.exe"
    target.write_bytes(b"old-original")
    missing_source = tmp_path / "missing.exe"
    monkeypatch.setattr(updater, "wait_for_process_exit", lambda pid, timeout=15.0: True)

    with pytest.raises(UpdateError):
        apply_update(
            target,
            source_exe=missing_source,
            old_pid=123,
            new_version="0.2.0",
            relaunch=False,
        )
    assert target.read_bytes() == b"old-original"
    assert not (tmp_path / "GeLauncher.exe.old").exists()
    assert not (tmp_path / "GeLauncher.exe.new").exists()


def test_apply_update_elevated_uses_explorer(tmp_path: Path, monkeypatch):
    target = tmp_path / "GeLauncher.exe"
    source = tmp_path / "downloaded.exe"
    target.write_bytes(b"old")
    source.write_bytes(b"new")
    monkeypatch.setattr(updater, "wait_for_process_exit", lambda pid, timeout=15.0: True)
    calls = []
    monkeypatch.setattr(
        updater.subprocess,
        "Popen",
        lambda args, **kwargs: calls.append((args, kwargs)),
    )

    result = apply_update(
        target,
        source_exe=source,
        old_pid=123,
        new_version="0.2.0",
        elevated=True,
        relaunch=True,
    )
    assert result == target
    assert calls == [(["explorer.exe", str(target)], {})]


# ------------------------------------------------------------------ 提权助手


def test_launch_update_helper_normal(monkeypatch):
    calls = []
    monkeypatch.setattr(
        updater.subprocess,
        "Popen",
        lambda args, **kwargs: calls.append((args, kwargs)),
    )
    launch_update_helper(
        Path("C:/updates/GeLauncher-0.2.0.exe"),
        Path("C:/app/GeLauncher.exe"),
        old_pid=321,
        new_version="0.2.0",
        old_version="0.1.4",
    )
    assert len(calls) == 1
    args, kwargs = calls[0]
    assert args[0] == str(Path("C:/updates/GeLauncher-0.2.0.exe"))
    assert args[1:] == [
        "--apply-update",
        "--pid",
        "321",
        "--target",
        str(Path("C:/app/GeLauncher.exe")),
        "--new-version",
        "0.2.0",
        "--old-version",
        "0.1.4",
    ]
    assert kwargs["close_fds"] is True
    assert kwargs["creationflags"] == (
        updater.DETACHED_PROCESS | updater.CREATE_NEW_PROCESS_GROUP
    )


def test_launch_update_helper_elevated_shell_execute(monkeypatch):
    recorded = {}

    def shell_execute(hwnd, verb, file, params, directory, show):
        recorded.update(
            hwnd=hwnd,
            verb=verb,
            file=file,
            params=params,
            directory=directory,
            show=show,
        )
        return 42

    fake_shell32 = SimpleNamespace(ShellExecuteW=shell_execute)
    monkeypatch.setattr(
        updater.ctypes, "windll", SimpleNamespace(shell32=fake_shell32)
    )
    monkeypatch.setattr(updater.sys, "platform", "win32")
    launch_update_helper(
        Path("C:/updates/GeLauncher-0.2.0.exe"),
        Path("C:/app/GeLauncher.exe"),
        old_pid=321,
        new_version="0.2.0",
        old_version="0.1.4",
        elevate=True,
    )
    assert recorded["verb"] == "runas"
    assert recorded["file"] == str(Path("C:/updates/GeLauncher-0.2.0.exe"))
    assert recorded["directory"] == str(Path("C:/updates"))
    assert recorded["show"] == 1
    assert "--apply-update" in recorded["params"]
    assert "--elevated" in recorded["params"]


@pytest.mark.parametrize("code", [5, 1223])
def test_launch_update_helper_elevated_cancelled(monkeypatch, code):
    fake_shell32 = SimpleNamespace(ShellExecuteW=lambda *a: code)
    monkeypatch.setattr(
        updater.ctypes, "windll", SimpleNamespace(shell32=fake_shell32)
    )
    monkeypatch.setattr(updater.sys, "platform", "win32")
    with pytest.raises(UpdateCancelledError, match="管理员授权"):
        launch_update_helper(
            Path("C:/updates/GeLauncher-0.2.0.exe"),
            Path("C:/app/GeLauncher.exe"),
            old_pid=1,
            new_version="0.2.0",
            elevate=True,
        )


def test_launch_update_helper_elevated_other_error(monkeypatch):
    fake_shell32 = SimpleNamespace(ShellExecuteW=lambda *a: 2)
    monkeypatch.setattr(
        updater.ctypes, "windll", SimpleNamespace(shell32=fake_shell32)
    )
    monkeypatch.setattr(updater.sys, "platform", "win32")
    with pytest.raises(UpdateError, match="错误码 2"):
        launch_update_helper(
            Path("C:/updates/GeLauncher-0.2.0.exe"),
            Path("C:/app/GeLauncher.exe"),
            old_pid=1,
            new_version="0.2.0",
            elevate=True,
        )


# ------------------------------------------------------------------ 清理


def test_cleanup_after_update_removes_only_expected(tmp_path: Path):
    app_dir = tmp_path / "app"
    updates_dir = tmp_path / "updates"
    local = tmp_path / "local"
    cache = local / "GeLauncher"
    app_dir.mkdir()
    updates_dir.mkdir()
    cache.mkdir(parents=True)

    current = app_dir / "GeLauncher.exe"
    current.write_bytes(b"cur")
    old = app_dir / "GeLauncher.exe.old"
    old.write_bytes(b"old")
    new = app_dir / "GeLauncher-0.2.0.exe.new"
    new.write_bytes(b"new")
    unrelated_old = app_dir / "user.old"
    unrelated_old.write_bytes(b"keep")
    unrelated_new = app_dir / "notes.new"
    unrelated_new.write_bytes(b"keep")

    leftover_exe = updates_dir / "GeLauncher-0.2.0.exe"
    leftover_exe.write_bytes(b"x")
    leftover_part = updates_dir / "GeLauncher-0.2.0.exe.part"
    leftover_part.write_bytes(b"x")
    keep_txt = updates_dir / "keep.txt"
    keep_txt.write_text("keep", encoding="utf-8")

    old_cache = cache / "0.1.3"
    old_cache.mkdir()
    (old_cache / "a.dll").write_bytes(b"x")
    current_cache = cache / "0.2.0"
    current_cache.mkdir()
    (current_cache / "keep.txt").write_text("keep", encoding="utf-8")
    notes_cache = cache / "notes"
    notes_cache.mkdir()

    removed = cleanup_after_update(
        current,
        updates_dir,
        "0.2.0",
        local_appdata=local,
    )
    removed_set = set(removed)
    assert old in removed_set
    assert new in removed_set
    assert leftover_exe in removed_set
    assert leftover_part in removed_set
    assert old_cache in removed_set
    assert unrelated_old.exists()
    assert unrelated_new.exists()
    assert keep_txt.exists()
    assert current_cache.exists()
    assert notes_cache.exists()
    assert current.exists()


def test_cleanup_after_update_skips_current_exe_in_updates_dir(tmp_path: Path):
    updates_dir = tmp_path / "updates"
    updates_dir.mkdir()
    current = updates_dir / "GeLauncher-0.2.0.exe"
    current.write_bytes(b"running")
    leftover = updates_dir / "GeLauncher-0.1.4.exe"
    leftover.write_bytes(b"old")

    cleanup_after_update(current, updates_dir, "0.2.0", local_appdata=tmp_path / "none")
    assert current.exists()
    assert not leftover.exists()


# ------------------------------------------------------------------ 单实例 / 配置


def test_single_instance_release_clears_handle(monkeypatch):
    from gelauncher.ui import single_instance

    monkeypatch.setattr(single_instance, "_HANDLE", None)
    single_instance.release()
    assert single_instance._HANDLE is None

    monkeypatch.setattr(single_instance, "_HANDLE", 123456)
    monkeypatch.setattr(single_instance.sys, "platform", "win32")
    single_instance.release()
    assert single_instance._HANDLE is None


def test_config_update_fields_compat_and_serialization(tmp_path: Path, monkeypatch):
    from gelauncher import config as config_module
    from gelauncher.config import Config, updates_dir

    monkeypatch.setenv("GELAUNCHER_CONFIG_DIR", str(tmp_path / "cfg"))
    assert updates_dir() == tmp_path / "cfg" / "updates"

    cfg = Config()
    assert cfg.auto_check_update is True
    assert cfg.skipped_update_version == ""

    path = tmp_path / "config.json"
    path.write_text(
        json.dumps({"auto_check_update": False, "skipped_update_version": " 0.2.0 "}),
        encoding="utf-8",
    )
    loaded = Config.load(path)
    assert loaded.auto_check_update is False
    assert loaded.skipped_update_version == "0.2.0"

    saved = tmp_path / "saved.json"
    loaded.save(saved)
    data = json.loads(saved.read_text(encoding="utf-8"))
    assert data["auto_check_update"] is False
    assert data["skipped_update_version"] == "0.2.0"
    assert config_module.config_dir() == tmp_path / "cfg"


def test_current_executable_detects_nuitka_compiled_without_env(tmp_path: Path, monkeypatch):
    outer = tmp_path / "GeLauncher-0.1.5.exe"
    outer.write_bytes(b"MZ")
    cache_dir = tmp_path / "cache" / "0.1.5"
    cache_dir.mkdir(parents=True)
    inner = cache_dir / "GeLauncher.exe"
    inner.write_bytes(b"MZ")

    monkeypatch.delenv("NUITKA_ONEFILE_BINARY", raising=False)
    monkeypatch.setattr(updater.sys, "frozen", False, raising=False)
    monkeypatch.setattr(updater.sys, "argv", [str(outer)])
    monkeypatch.setattr(updater.sys, "executable", str(inner))
    fake_compiled = SimpleNamespace(containing_dir=str(tmp_path))
    monkeypatch.setattr(updater, "_nuitka_compiled_info", lambda: fake_compiled)

    path, mode = updater.current_executable()
    assert mode == "nuitka-onefile"
    assert path == outer.resolve()
    can_update, resolved, resolved_mode = updater.can_self_update()
    assert can_update is True
    assert resolved == outer.resolve()
    assert resolved_mode == "nuitka-onefile"
