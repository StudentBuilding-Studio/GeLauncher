"""Java 自动选择 + 自动安装 的核心逻辑测试。"""

from __future__ import annotations

import io
import zipfile
from pathlib import Path

import pytest

from gelauncher.core import java, java_install
from gelauncher.core.java import JavaRuntime
from gelauncher.core.net import DownloadReport


def _runtime(path: str, version: str) -> JavaRuntime:
    return JavaRuntime(path=Path(path), version=version)


def test_choose_java_picks_smallest_satisfying(monkeypatch):
    table = {"C:/a/java.exe": _runtime("C:/a/java.exe", "21.0.1"), "C:/b/java.exe": _runtime("C:/b/java.exe", "25.0.1")}
    monkeypatch.setattr(java, "probe_java_cached", lambda p: table.get(str(p)))

    runtime, ok = java.choose_java(17, ["C:/a/java.exe", "C:/b/java.exe"])
    assert ok and runtime.major == 21

    runtime, ok = java.choose_java(26, ["C:/a/java.exe", "C:/b/java.exe"])
    assert not ok and runtime.major == 25

    # 全局默认满足要求时优先用它
    runtime, ok = java.choose_java(17, ["C:/a/java.exe", "C:/b/java.exe"], preferred="C:/b/java.exe")
    assert ok and runtime.major == 25

    runtime, ok = java.choose_java(17, [])
    assert runtime is None and not ok


def test_install_java_extracts_zip(tmp_path, monkeypatch):
    payload = io.BytesIO()
    with zipfile.ZipFile(payload, "w") as archive:
        archive.writestr("jdk-17.0.9+9/bin/java.exe", b"fake java")
        archive.writestr("jdk-17.0.9+9/bin/server/jvm.dll", b"dll")

    class FakeFetcher:
        def download(self, job):
            job.destination.parent.mkdir(parents=True, exist_ok=True)
            job.destination.write_bytes(payload.getvalue())
            report = DownloadReport()
            report.downloaded = 1
            return report

    monkeypatch.setattr(
        java_install, "probe_java", lambda path: _runtime(str(path), "17.0.9")
    )
    runtime = java_install.install_java(tmp_path / "java", 17, fetcher=FakeFetcher())
    assert runtime.major == 17
    expected = tmp_path / "java" / "temurin-17" / "jdk-17.0.9+9" / "bin" / "java.exe"
    assert expected.is_file()
    assert not (tmp_path / "java" / "temurin-17.zip").exists()

def test_java_major_compatible():
    assert java.java_major_compatible(8, 8)
    assert not java.java_major_compatible(8, 17)
    assert not java.java_major_compatible(8, 25)
    assert java.java_major_compatible(17, 17)
    assert java.java_major_compatible(17, 21)
    assert java.java_major_compatible(None, 25)


def test_choose_java_enforces_java8_even_when_java25_preferred(monkeypatch):
    table = {
        "C:/jdk8/java.exe": _runtime("C:/jdk8/java.exe", "1.8.0_432"),
        "C:/jdk25/java.exe": _runtime("C:/jdk25/java.exe", "25.0.1"),
    }
    monkeypatch.setattr(java, "probe_java_cached", lambda p: table.get(str(p)))

    # 要求 Java 8 时，即使全局默认是 Java 25 也必须挑 Java 8
    runtime, ok = java.choose_java(
        8,
        ["C:/jdk25/java.exe", "C:/jdk8/java.exe"],
        preferred="C:/jdk25/java.exe",
    )
    assert ok and runtime is not None and runtime.major == 8

    # 没有 Java 8 时不能把 Java 25 判成满足要求
    runtime2, ok2 = java.choose_java(8, ["C:/jdk25/java.exe"])
    assert not ok2 and runtime2 is not None and runtime2.major == 25


def test_version_required_java_version_legacy_and_launchwrapper():
    from gelauncher.core.models import VersionJson

    v164_forge = VersionJson(
        id="1.6.4",
        main_class="net.minecraft.launchwrapper.Launch",
        java_version=None,
    )
    assert v164_forge.required_java_version() == 8

    v164_vanilla = VersionJson(
        id="1.6.4",
        main_class="net.minecraft.client.main.Main",
        minecraft_arguments="--username ${auth_player_name}",
        java_version=None,
    )
    assert v164_vanilla.required_java_version() == 8

    v121 = VersionJson(id="1.21.4", java_version=21)
    assert v121.required_java_version() == 21

def test_install_java_checks_sha256(tmp_path, monkeypatch):
    import hashlib
    import io
    import json
    import zipfile

    from gelauncher.core import java_install

    payload = io.BytesIO()
    with zipfile.ZipFile(payload, "w") as archive:
        archive.writestr("jdk/bin/java.exe", b"fake")
    body = payload.getvalue()

    class FakeFetcher:
        def get_bytes(self, url, label="", ttl=0):
            return json.dumps(
                [{"binary": {"package": {"checksum": hashlib.sha256(b"other").hexdigest()}}}]
            ).encode()

        def download(self, job):
            job.destination.write_bytes(body)
            from gelauncher.core.net import DownloadReport

            report = DownloadReport()
            report.downloaded = 1
            return report

    monkeypatch.setattr(java_install, "probe_java", lambda path: None)
    try:
        java_install.install_java(tmp_path / "java", 17, fetcher=FakeFetcher())
    except java_install.JavaInstallError as exc:
        assert "sha256" in str(exc)
    else:  # pragma: no cover
        raise AssertionError("校验失败时应当报错")
    assert not (tmp_path / "java" / "temurin-17.zip").exists()


def _version(version_id: str, *, main_class="net.minecraft.client.main.Main", **kwargs):
    from gelauncher.core.models import Library, VersionJson

    kwargs.setdefault("java_version", None)
    return VersionJson(
        id=version_id,
        main_class=main_class,
        libraries=tuple(kwargs.pop("libraries", ())),
        **kwargs,
    )


def test_allows_newer_java_soft_and_evaluate():
    from gelauncher.core.java import evaluate_java_compatibility
    from gelauncher.core.models import Library

    vanilla_1165 = _version("1.16.5", java_version=8)
    assert vanilla_1165.allows_newer_java_soft()
    assert evaluate_java_compatibility(vanilla_1165, 21) == "soft_warn"
    assert evaluate_java_compatibility(vanilla_1165, 8) == "ok"

    forge_1165 = _version(
        "1.16.5-forge",
        java_version=8,
        libraries=[Library(name="net.minecraftforge:forge:1.16.5-36.2.39")],
    )
    assert not forge_1165.allows_newer_java_soft()
    assert evaluate_java_compatibility(forge_1165, 21) == "incompatible"

    fabric_1165 = _version(
        "1.16.5-fabric",
        main_class="net.fabricmc.loader.impl.launch.knot.KnotClient",
        java_version=8,
        libraries=[Library(name="net.fabricmc:fabric-loader:0.15.11")],
    )
    assert not fabric_1165.allows_newer_java_soft()
    assert evaluate_java_compatibility(fabric_1165, 21) == "incompatible"

    legacy_1122 = _version(
        "1.12.2",
        java_version=None,
        minecraft_arguments="--username ${auth_player_name}",
    )
    assert legacy_1122.required_java_version() == 8
    assert not legacy_1122.allows_newer_java_soft()
    assert evaluate_java_compatibility(legacy_1122, 21) == "incompatible"

    launchwrapper = _version(
        "1.16.5-lw",
        main_class="net.minecraft.launchwrapper.Launch",
        java_version=8,
    )
    assert not launchwrapper.allows_newer_java_soft()
    assert evaluate_java_compatibility(launchwrapper, 21) == "incompatible"

    v1204 = _version("1.20.4", java_version=17)
    assert evaluate_java_compatibility(v1204, 17) == "ok"
    assert evaluate_java_compatibility(v1204, 21) == "soft_warn"
    assert evaluate_java_compatibility(v1204, 25) == "soft_warn"
    assert evaluate_java_compatibility(v1204, 8) == "incompatible"
    v1214 = _version("1.21.4", java_version=21)
    assert evaluate_java_compatibility(v1214, 21) == "ok"
    assert evaluate_java_compatibility(v1214, 25) == "soft_warn"
    assert evaluate_java_compatibility(v1214, 17) == "incompatible"


class _FakeRoot:
    def __init__(self) -> None:
        self.updates = 0

    def update_idletasks(self) -> None:
        self.updates += 1


class _FakeConfig:
    def __init__(self, manual: str = "", java_path: str = "") -> None:
        self.manual = manual
        self.java_path = java_path

    def instance(self, version_id: str, root=None):
        return {"java_path": self.manual}


class _FakeLayout:
    def __init__(self, versions: dict, root: Path) -> None:
        self.versions = versions
        self.root = root

    def load_json(self, version_id: str):
        return self.versions[version_id]


def _fake_app(versions, tmp_path, choices, *, manual="", after_scan=None):
    from gelauncher.ui.app import LauncherApp

    class FakeApp:
        _find_compatible_java = LauncherApp._find_compatible_java
        _ensure_java_for_launch = LauncherApp._ensure_java_for_launch

        def __init__(self):
            self.layout = _FakeLayout(versions, tmp_path)
            self.config = _FakeConfig(manual=manual)
            self.root = _FakeRoot()
            self._selected_java = None
            self._choices = list(choices)
            self._after_scan = list(after_scan if after_scan is not None else choices)
            self.scan_calls = 0
            self.install_calls = []
            self.statuses = []

        def java_choices(self):
            return list(self._choices)

        def set_status(self, text):
            self.statuses.append(text)

        def scan_installed_javas(self):
            self.scan_calls += 1
            self._choices = list(self._after_scan)
            return []

        def _start_java_install(self, required):
            self.install_calls.append(required)
            return False

    return FakeApp()


def test_find_compatible_java_uses_cache_without_rescan(tmp_path, monkeypatch):
    java8 = tmp_path / "jdk8" / "java.exe"
    java8.parent.mkdir(parents=True)
    java8.write_text("fake")
    runtime8 = _runtime(str(java8), "1.8.0_432")
    monkeypatch.setattr(java, "probe_java_cached", lambda p: runtime8 if str(p) == str(java8) else None)

    app = _fake_app({}, tmp_path, [str(java8)], after_scan=[str(java8)])
    found = app._find_compatible_java(8)
    assert found is not None and found.major == 8
    assert app.scan_calls == 0


def test_find_compatible_java_rescans_once_when_cache_misses(tmp_path, monkeypatch):
    java21 = tmp_path / "jdk21" / "java.exe"
    java8 = tmp_path / "jdk8" / "java.exe"
    for path in (java21, java8):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("fake")
    table = {str(java21): _runtime(str(java21), "21.0.1"), str(java8): _runtime(str(java8), "1.8.0_432")}
    monkeypatch.setattr(java, "probe_java_cached", lambda p: table.get(str(p)))

    app = _fake_app({}, tmp_path, [str(java21)], after_scan=[str(java21), str(java8)])
    found = app._find_compatible_java(8)
    assert found is not None and found.major == 8
    assert app.scan_calls == 1


def test_ensure_java_1165_manual_java21_passes_without_scan_or_dialog(tmp_path, monkeypatch):
    manual = tmp_path / "jdk21" / "java.exe"
    manual.parent.mkdir(parents=True)
    manual.write_text("fake")
    runtime21 = _runtime(str(manual), "21.0.1")
    monkeypatch.setattr(java, "probe_java_cached", lambda p: runtime21 if str(p) == str(manual) else None)
    monkeypatch.setattr(java, "probe_java", lambda p: runtime21 if str(p) == str(manual) else None)

    import gelauncher.ui.confirm as confirm

    def fail_confirm(*args, **kwargs):
        raise AssertionError("1.16.5 原版 + Java 21 不应弹窗")

    monkeypatch.setattr(confirm, "ask_confirm", fail_confirm)
    version = _version("1.16.5", java_version=8)
    app = _fake_app({"1.16.5": version}, tmp_path, [str(manual)], manual=str(manual))
    assert app._ensure_java_for_launch("1.16.5") is True
    assert app._selected_java == manual
    assert app.scan_calls == 0
    assert app.install_calls == []


def test_ensure_java_1122_manual_java21_offers_local_java8(tmp_path, monkeypatch):
    manual = tmp_path / "jdk21" / "java.exe"
    java8 = tmp_path / "jdk8" / "java.exe"
    for path in (manual, java8):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("fake")
    table = {
        str(manual): _runtime(str(manual), "21.0.1"),
        str(java8): _runtime(str(java8), "1.8.0_432"),
    }
    monkeypatch.setattr(java, "probe_java_cached", lambda p: table.get(str(p)))
    monkeypatch.setattr(java, "probe_java", lambda p: table.get(str(p)))

    import gelauncher.ui.confirm as confirm

    calls = []

    def fake_confirm(parent, *, title, message, confirm_text="确定", cancel_text="取消"):
        calls.append(
            {
                "title": title,
                "message": message,
                "confirm_text": confirm_text,
                "cancel_text": cancel_text,
            }
        )
        return True

    monkeypatch.setattr(confirm, "ask_confirm", fake_confirm)
    version = _version(
        "1.12.2",
        java_version=None,
        minecraft_arguments="--username ${auth_player_name}",
    )
    app = _fake_app(
        {"1.12.2": version},
        tmp_path,
        [str(manual), str(java8)],
        manual=str(manual),
    )
    assert app._ensure_java_for_launch("1.12.2") is True
    assert len(calls) == 1
    assert calls[0]["confirm_text"] == "改用 Java 8"
    assert calls[0]["cancel_text"] == "仍用 Java 21"
    assert "下载" not in calls[0]["confirm_text"]
    assert app._selected_java == java8
    assert app.install_calls == []
    assert app.scan_calls == 0
