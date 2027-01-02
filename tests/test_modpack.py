"""整合包解析与导入（用合成 zip，不联网）。"""

from __future__ import annotations

import hashlib
import json
import struct
import threading
import time as time_module
import urllib.parse
import zipfile
import zlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

import pytest

from gelauncher import cli
from gelauncher.config import Config
from gelauncher.core import install_loader, modpack, net
from gelauncher.core.cancel import Cancelled, CancelToken
from gelauncher.core.install_vanilla import InstallError, InstanceExistsError
from gelauncher.core.java import JavaError, JavaRuntime
from gelauncher.core.layout import GameLayout
from gelauncher.core.net import DownloadReport


def _zip(path: Path, entries: dict[str, bytes]) -> Path:
    with zipfile.ZipFile(path, "w") as archive:
        for name, data in entries.items():
            archive.writestr(name, data)
    return path


def _raw_zip(
    path: Path,
    entries: dict[str, bytes],
    *,
    encoding: str = "gbk",
    external_attrs: dict[str, int] | None = None,
) -> Path:
    """手写 zip：可精确控制文件名编码 / flag 位 / external_attr（用于 GBK、软链接测试）。"""
    attrs = external_attrs or {}
    out = bytearray()
    central: list[tuple[bytes, int, int, int, int]] = []
    for name, data in entries.items():
        raw_name = name.encode(encoding)
        crc = zlib.crc32(data) & 0xFFFFFFFF
        size = len(data)
        external = attrs.get(name, 0o100644 << 16)
        local_offset = len(out)
        out += struct.pack(
            "<IHHHHHIIIHH",
            0x04034B50,
            20,  # version needed
            0,   # flag bits: 不置 UTF-8 位
            0,   # stored
            0,   # time
            0x21,  # date: 1980-01-01
            crc,
            size,
            size,
            len(raw_name),
            0,
        )
        out += raw_name + data
        central.append((raw_name, crc, size, external, local_offset))
    cd_start = len(out)
    for raw_name, crc, size, external, local_offset in central:
        out += struct.pack(
            "<IHHHHHHIIIHHHHHII",
            0x02014B50,
            (3 << 8) | 20,  # made by: Unix
            20,
            0,
            0,
            0,
            0x21,
            crc,
            size,
            size,
            len(raw_name),
            0,
            0,
            0,
            0,
            external,
            local_offset,
        )
        out += raw_name
    cd_size = len(out) - cd_start
    count = len(central)
    out += struct.pack(
        "<IHHHHIIH",
        0x06054B50,
        0,
        0,
        count,
        count,
        cd_size,
        cd_start,
        0,
    )
    path.write_bytes(out)
    return path


def _fake_vanilla_install(
    layout: GameLayout,
    version_id: str,
    *,
    instance_name: str | None = None,
    fetcher=None,
    cancel=None,
    jar: bytes = b"jar",
    backup: bytes | None = None,
):
    report = SimpleNamespace(ok=True, downloads=DownloadReport())
    root = layout.version_dir(instance_name)
    root.mkdir(parents=True, exist_ok=True)
    layout.version_json_path(instance_name).write_text(
        json.dumps({"id": instance_name, "clientVersion": version_id}), encoding="utf-8"
    )
    layout.version_jar_path(instance_name).write_bytes(jar)
    if backup is not None:
        (root / f"{instance_name}.json.vanilla-backup").write_bytes(backup)
    return report


class RecordingFetcher:
    """记录下发的 DownloadJob，并把成功文件写到目标路径（不联网）。"""

    def __init__(self, *, fail_labels: set[str] | None = None, payload: bytes = b"downloaded"):
        self.jobs = []
        self.fail_labels = set(fail_labels or ())
        self.payload = payload

    def download_all(self, jobs, on_done=None, should_stop=None):
        report = DownloadReport()
        for job in jobs:
            self.jobs.append(job)
            label = job.label or job.destination.name
            if label in self.fail_labels:
                report.failures.append((label, "模拟下载失败"))
                continue
            job.destination.parent.mkdir(parents=True, exist_ok=True)
            job.destination.write_bytes(self.payload)
            report.downloaded += 1
        return report


def _fake_open_request(monkeypatch, handler):
    """替换 gelauncher.core.net.open_request，返回记录到的 (url, method, payload)。"""
    calls: list[tuple[str, str, dict | None]] = []

    class FakeResponse:
        def __init__(self, body: bytes):
            self._body = body

        def read(self):
            return self._body

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    def fake_open_request(url, *, method="GET", body=None, headers=None, timeout=20, insecure=False):
        payload = json.loads(body.decode("utf-8")) if body else None
        calls.append((url, method.upper(), payload))
        result = handler(url, method.upper(), payload)
        if isinstance(result, BaseException):
            raise result
        return FakeResponse(json.dumps(result).encode("utf-8"))

    monkeypatch.setattr(net, "open_request", fake_open_request)
    return calls


def test_detect_modrinth(tmp_path):
    manifest = {
        "formatVersion": 1,
        "game": "minecraft",
        "versionId": "1.0.0",
        "name": "Fabulous Pack",
        "files": [
            {
                "path": "mods/sodium.jar",
                "downloads": ["https://cdn.example/sodium.jar"],
                "hashes": {"sha1": "abc"},
                "fileSize": 123,
                "env": {"client": "required"},
            },
            {
                "path": "mods/serveronly.jar",
                "downloads": ["https://cdn.example/server.jar"],
                "env": {"client": "unsupported"},
            },
        ],
        "dependencies": {"minecraft": "1.20.1", "fabric-loader": "0.15.11"},
    }
    archive = _zip(tmp_path / "pack.mrpack", {"modrinth.index.json": json.dumps(manifest).encode()})
    info = modpack.detect(archive)
    assert info.provider == "Modrinth"
    assert info.game_version == "1.20.1"
    assert (info.loader, info.loader_version) == ("fabric", "0.15.11")
    assert [entry.path for entry in info.files] == ["mods/sodium.jar"]
    assert info.files[0].sha1 == "abc"
    assert "overrides/" in info.overrides


def test_modpack_info_summary_format():
    info = modpack.ModpackInfo(
        provider="Modrinth",
        name="测试包",
        version="1.0",
        game_version="1.20.1",
        loader="fabric",
        loader_version="0.15.11",
    )
    text = info.summary()
    assert "｜" not in text
    assert text == "测试包 1.0（Modrinth，MC 1.20.1，fabric 0.15.11）"


def test_detect_hmcl_export(tmp_path):
    pack = {
        "jar": {"id": "1.20.1"},
        "patches": [{"id": "forge", "version": "47.1.84"}],
        "libraries": [],
    }
    entries = {
        "modpack.json": json.dumps({"name": "HMCL 包", "version": "2"}).encode(),
        "minecraft/pack.json": json.dumps(pack).encode(),
        "minecraft/mods/a.jar": b"mod",
    }
    info = modpack.detect(_zip(tmp_path / "hmcl.zip", entries))
    assert info.provider == "HMCL"
    assert info.game_version == "1.20.1"
    assert (info.loader, info.loader_version) == ("forge", "47.1.84")
    assert info.overrides == ["minecraft/"]


def test_detect_mcbbs(tmp_path):
    manifest = {
        "manifestType": "minecraftModpack",
        "manifestVersion": 1,
        "name": "MCBBS 包",
        "version": "1.0",
        "addons": [
            {"id": "minecraft", "version": "1.12.2"},
            {"id": "forge", "version": "14.23.5.2859"},
        ],
        "files": [{"type": "addon", "path": "mods/x.jar", "hash": "deadbeef"}],
        "overrides": "overrides",
    }
    info = modpack.detect(_zip(tmp_path / "mcbbs.zip", {"mcbbs.packaging": json.dumps(manifest).encode()}))
    assert info.provider == "MCBBS"
    assert info.game_version == "1.12.2"
    assert (info.loader, info.loader_version) == ("forge", "14.23.5.2859")
    assert info.overrides == ["overrides/"]


def test_detect_manual_zip_with_version_json(tmp_path):
    version = {
        "id": "1.20.1",
        "mainClass": "net.fabricmc.loader.impl.launch.knot.KnotClient",
        "libraries": [{"name": "net.fabricmc:fabric-loader:0.15.11"}],
    }
    entries = {
        "mods/a.jar": b"mod",
        "config/x.toml": b"cfg",
        "versions/1.20.1/1.20.1.json": json.dumps(version).encode(),
    }
    info = modpack.detect(_zip(tmp_path / "manual.zip", entries))
    assert info.provider == "手动整合包"
    assert info.game_version == "1.20.1"
    assert (info.loader, info.loader_version) == ("fabric", "0.15.11")


def test_install_modpack_writes_files_and_metadata(tmp_path, monkeypatch):
    archive = tmp_path / "pack.mrpack"
    manifest = {
        "name": "测试包",
        "versionId": "1",
        "dependencies": {"minecraft": "1.20.1"},
        "files": [
            {
                "path": "mods/example.jar",
                "downloads": ["https://cdn.example/example.jar"],
                "hashes": {"sha1": "x"},
            }
        ],
    }
    _zip(
        archive,
        {
            "modrinth.index.json": json.dumps(manifest).encode(),
            "overrides/config/test.cfg": b"hello",
        },
    )
    layout = GameLayout(tmp_path / ".minecraft")
    monkeypatch.setattr(modpack.install_vanilla, "install_version", _fake_vanilla_install)

    info = modpack.detect(archive)
    report = modpack.install_modpack(
        layout, archive, instance_name="测试包", info=info, fetcher=RecordingFetcher()
    )
    assert report.ok
    root = layout.version_dir("测试包")
    assert (root / "mods/example.jar").read_bytes() == b"downloaded"
    assert (root / "config/test.cfg").read_bytes() == b"hello"
    metadata = json.loads((root / "gelauncher-modpack.json").read_text(encoding="utf-8"))
    assert metadata["provider"] == "Modrinth"
    assert metadata["gameVersion"] == "1.20.1"


def test_install_modpack_rejects_existing_instance(tmp_path, monkeypatch):
    archive = _zip(
        tmp_path / "pack.mrpack",
        {"modrinth.index.json": json.dumps({"name": "x", "dependencies": {"minecraft": "1.20.1"}}).encode()},
    )
    layout = GameLayout(tmp_path / ".minecraft")
    path = layout.version_json_path("已有实例")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{}", encoding="utf-8")

    info = modpack.detect(archive)
    with pytest.raises(modpack.install_vanilla.InstanceExistsError):
        modpack.install_modpack(
            layout,
            archive,
            instance_name="已有实例",
            info=info,
            fetcher=object(),
        )


def test_install_modpack_real_fetcher_reports_files_status(
    tmp_path, monkeypatch
):
    payload = b"mod-data-" * 20000
    digest = hashlib.sha1(payload).hexdigest()

    class ModHandler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):  # noqa: N802
            self.send_response(200)
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

    server = ThreadingHTTPServer(("127.0.0.1", 0), ModHandler)
    server.daemon_threads = True
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        long_name = "verylongname" * 4 + ".jar"
        manifest = {
            "name": "状态包",
            "versionId": "1",
            "dependencies": {"minecraft": "1.20.1"},
            "files": [
                {
                    "path": f"mods/{long_name}",
                    "downloads": ["https://cdn.example/mod.jar"],
                    "hashes": {"sha1": digest},
                    "fileSize": len(payload),
                }
            ],
        }
        archive = _zip(
            tmp_path / "status.mrpack",
            {"modrinth.index.json": json.dumps(manifest).encode()},
        )
        layout = GameLayout(tmp_path / ".minecraft")
        monkeypatch.setattr(
            modpack.install_vanilla, "install_version", _fake_vanilla_install
        )
        source = net.Source(
            name="official",
            host_map=(
                (
                    "cdn.example",
                    f"http://127.0.0.1:{server.server_address[1]}",
                ),
            ),
        )
        fetcher = net.Fetcher(
            sources=(source,),
            retries=1,
            timeout=5,
            threads=2,
            race=False,
        )
        stages: list[tuple[str, str]] = []

        def progress(stage: str, message: str) -> None:
            stages.append((stage, message))

        info = modpack.detect(archive)
        report = modpack.install_modpack(
            layout,
            archive,
            instance_name="状态包",
            info=info,
            fetcher=fetcher,
            progress=progress,
        )
        assert report.ok
        status_messages = [
            message for stage, message in stages if stage == "files_status"
        ]
        assert status_messages
        assert any("下载 " in message and "MB" in message for message in status_messages)
        assert any("…" in message for message in status_messages)
        assert any(
            stage == "files" and "完成" in message for stage, message in stages
        )
        assert (
            layout.version_dir("状态包") / "mods" / long_name
        ).read_bytes() == payload
    finally:
        server.shutdown()
        server.server_close()


def test_detect_mcbbs_packmeta_uses_game_addon(tmp_path):
    manifest = {
        "manifestType": "minecraftModpack",
        "name": "HMCL 导出的 MCBBS",
        "version": "1",
        "addons": [{"id": "game", "version": "1.16.5"}, {"id": "forge", "version": "36.2.42"}],
        "files": [{"type": "addon", "path": "config/a.toml", "hash": "x", "force": True}],
    }
    info = modpack.detect(_zip(tmp_path / "p.zip", {"mcbbs.packmeta": json.dumps(manifest).encode()}))
    assert info.provider == "MCBBS"
    assert info.game_version == "1.16.5"
    assert (info.loader, info.loader_version) == ("forge", "36.2.42")


def test_detect_multimc(tmp_path):
    entries = {
        "mmc-pack.json": json.dumps(
            {
                "formatVersion": 1,
                "components": [
                    {"uid": "net.minecraft", "version": "1.21.1"},
                    {"uid": "net.neoforged", "version": "21.1.233"},
                ],
            }
        ).encode(),
        "instance.cfg": b"name=\xe6\x88\x91\xe7\x9a\x84MultiMC\nInstanceType=OneSix\n",
        ".minecraft/mods/a.jar": b"mod",
    }
    info = modpack.detect(_zip(tmp_path / "mmc.zip", entries))
    assert info.provider == "MultiMC"
    assert info.game_version == "1.21.1"
    assert (info.loader, info.loader_version) == ("neoforge", "21.1.233")
    assert info.overrides == [".minecraft/"]
    assert info.name == "我的MultiMC"


def test_detect_curse_manifest(tmp_path):
    manifest = {
        "manifestType": "minecraftModpack",
        "name": "Curse 包",
        "version": "1",
        "overrides": ".minecraft",
        "minecraft": {
            "version": "1.20.1",
            "modLoaders": [{"id": "forge-47.4.16", "primary": True}],
        },
        "files": [{"projectID": 1, "fileID": 2, "required": True}],
    }
    info = modpack.detect(_zip(tmp_path / "c.zip", {"manifest.json": json.dumps(manifest).encode()}))
    assert info.provider == "CurseForge"
    assert info.game_version == "1.20.1"
    assert (info.loader, info.loader_version) == ("forge", "47.4.16")
    assert info.overrides == [".minecraft/"]
    assert info.files and info.files[0].project_id == 1


def test_install_curse_uses_api(tmp_path, monkeypatch):
    archive = _zip(
        tmp_path / "c.zip",
        {
            "manifest.json": json.dumps(
                {
                    "manifestType": "minecraftModpack",
                    "name": "c",
                    "minecraft": {"version": "1.20.1", "modLoaders": [{"id": "forge-47.4.16"}]},
                    "overrides": ".minecraft",
                    "files": [{"projectID": 11, "fileID": 22}],
                }
            ).encode(),
            ".minecraft/config/x.cfg": b"cfg",
        },
    )
    layout = GameLayout(tmp_path / ".minecraft")
    monkeypatch.setattr(modpack, "_install_loader", lambda *a, **k: False)
    monkeypatch.setattr(modpack.install_vanilla, "install_version", _fake_vanilla_install)
    monkeypatch.setattr(
        modpack, "_curse_file", lambda project, file, key: ("example.jar", ["https://cdn/example.jar"])
    )
    fetcher = RecordingFetcher(payload=b"mod")

    info = modpack.detect(archive)
    report = modpack.install_modpack(
        layout,
        archive,
        instance_name="c",
        info=info,
        curse_api_key="KEY",
        fetcher=fetcher,
    )
    assert report.ok
    root = layout.version_dir("c")
    assert (root / "mods/example.jar").read_bytes() == b"mod"
    assert (root / "config/x.cfg").read_bytes() == b"cfg"
    assert fetcher.jobs and fetcher.jobs[0].urls
    assert fetcher.jobs[0].urls == ["https://cdn/example.jar"]


# --------------------------------------------------------------------------- #
# MCBBS
# --------------------------------------------------------------------------- #


def test_mcbbs_curse_entry_without_path_is_kept_and_installed(tmp_path, monkeypatch):
    manifest = {
        "manifestType": "minecraftModpack",
        "name": "MCBBS Curse",
        "version": "1.0",
        "addons": [{"id": "minecraft", "version": "1.12.2"}],
        "files": [
            {"type": "curse", "projectID": 101, "fileID": 202},
            {"type": "addon", "path": "config/from-addon.txt", "hash": "x"},
        ],
        "overrides": "overrides",
    }
    archive = _zip(
        tmp_path / "mcbbs-curse.zip",
        {
            "mcbbs.packmeta": json.dumps(manifest).encode(),
            "overrides/config/from-addon.txt": b"addon",
        },
    )
    layout = GameLayout(tmp_path / ".minecraft")
    monkeypatch.setattr(modpack, "_install_loader", lambda *a, **k: False)
    monkeypatch.setattr(modpack.install_vanilla, "install_version", _fake_vanilla_install)
    monkeypatch.setattr(
        modpack, "_curse_file", lambda project, file, key: ("resolved-mod.jar", ["https://cdn/resolved.jar"])
    )

    info = modpack.detect(archive)
    assert info.provider == "MCBBS"
    curse_entries = [entry for entry in info.files if entry.project_id == 101]
    assert len(curse_entries) == 1
    assert curse_entries[0].path == ""
    assert (curse_entries[0].file_id, curse_entries[0].urls) == (202, [])

    fetcher = RecordingFetcher()
    report = modpack.install_modpack(
        layout,
        archive,
        instance_name="mcbbs-curse",
        info=info,
        curse_api_key="KEY",
        fetcher=fetcher,
    )
    assert report.ok and report.complete
    root = layout.version_dir("mcbbs-curse")
    assert (root / "mods/resolved-mod.jar").read_bytes() == b"downloaded"
    assert (root / "config/from-addon.txt").read_bytes() == b"addon"
    assert fetcher.jobs[0].urls == ["https://cdn/resolved.jar"]
    metadata = json.loads((root / "gelauncher-modpack.json").read_text(encoding="utf-8"))
    assert "mods/resolved-mod.jar" in metadata["files"]


def test_mcbbs_wrapped_outer_directory(tmp_path, monkeypatch):
    manifest = {
        "manifestType": "minecraftModpack",
        "name": "套一层目录的 MCBBS",
        "version": "1.0",
        "addons": [{"id": "minecraft", "version": "1.20.1"}],
        "files": [{"type": "curse", "projectID": 7, "fileID": 8}],
        "overrides": "overrides",
    }
    archive = _zip(
        tmp_path / "mcbbs-wrapped.zip",
        {
            "wrapped/mcbbs.packmeta": json.dumps(manifest).encode(),
            "wrapped/overrides/config/wrapped.txt": b"wrapped-cfg",
        },
    )
    layout = GameLayout(tmp_path / ".minecraft")
    monkeypatch.setattr(modpack, "_install_loader", lambda *a, **k: False)
    monkeypatch.setattr(modpack.install_vanilla, "install_version", _fake_vanilla_install)
    monkeypatch.setattr(
        modpack, "_curse_file", lambda project, file, key: ("wrapped-mod.jar", ["https://cdn/wrapped.jar"])
    )

    info = modpack.detect(archive)
    assert info.provider == "MCBBS"
    assert info.overrides == ["wrapped/overrides/"]
    assert [entry.project_id for entry in info.files] == [7]

    report = modpack.install_modpack(
        layout, archive, instance_name="mcbbs-wrapped", info=info, fetcher=RecordingFetcher()
    )
    assert report.ok
    root = layout.version_dir("mcbbs-wrapped")
    assert (root / "mods/wrapped-mod.jar").is_file()
    assert (root / "config/wrapped.txt").read_bytes() == b"wrapped-cfg"


@pytest.mark.parametrize("addon_id", ["optifine", "quilt"])
def test_mcbbs_unsupported_loader_note(tmp_path, addon_id):
    manifest = {
        "manifestType": "minecraftModpack",
        "name": "不支持加载器",
        "version": "1",
        "addons": [
            {"id": "minecraft", "version": "1.20.1"},
            {"id": addon_id, "version": "1.0"},
        ],
        "files": [],
    }
    info = modpack.detect(_zip(tmp_path / f"{addon_id}.zip", {"mcbbs.packmeta": json.dumps(manifest).encode()}))
    assert info.provider == "MCBBS"
    assert any(addon_id in note and "不支持" in note for note in info.notes)
    if addon_id == "quilt":
        assert info.loader is None


# --------------------------------------------------------------------------- #
# 手动整合包 / Modrinth 覆盖顺序与 sha512
# --------------------------------------------------------------------------- #


def test_install_manual_pack_root_empty(tmp_path, monkeypatch):
    version = {"id": "1.20.1", "mainClass": "net.minecraft.client.main.Main", "libraries": []}
    archive = _zip(
        tmp_path / "manual.zip",
        {
            "mods/a.jar": b"mod-a",
            "config/a.toml": b"cfg-a",
            "versions/1.20.1/1.20.1.json": json.dumps(version).encode(),
            "libraries/x/y.jar": b"lib",
            "assets/indexes/x.json": b"{}",
            "logs/latest.log": b"log",
            "launcher_profiles.json": b"{}",
        },
    )
    layout = GameLayout(tmp_path / ".minecraft")
    monkeypatch.setattr(modpack.install_vanilla, "install_version", _fake_vanilla_install)

    info = modpack.detect(archive)
    assert info.provider == "手动整合包"
    assert info.overrides == [""]
    assert info.skip == {"launcher_profiles.json"}

    report = modpack.install_modpack(
        layout, archive, instance_name="manual", info=info, fetcher=RecordingFetcher()
    )
    assert report.ok
    root = layout.version_dir("manual")
    assert (root / "mods/a.jar").read_bytes() == b"mod-a"
    assert (root / "config/a.toml").read_bytes() == b"cfg-a"
    for skipped in ("versions", "libraries", "assets", "logs", "launcher_profiles.json"):
        assert not (root / skipped).exists(), f"{skipped} 应该被跳过"


def test_modrinth_override_order_and_sha512(tmp_path, monkeypatch):
    sha512 = "ab" * 64
    manifest = {
        "name": "覆盖顺序",
        "versionId": "1",
        "dependencies": {"minecraft": "1.20.1"},
        "files": [
            {
                "path": "mods/order.jar",
                "downloads": ["https://cdn.example/order.jar"],
                "hashes": {"sha1": "aa" * 20, "sha512": sha512},
                "fileSize": 4,
            }
        ],
    }
    # 刻意让 client-overrides 在 zip 里排在 overrides 前面
    archive = _zip(
        tmp_path / "order.mrpack",
        {
            "modrinth.index.json": json.dumps(manifest).encode(),
            "client-overrides/config/a.txt": b"from-client",
            "overrides/config/a.txt": b"from-overrides",
        },
    )
    layout = GameLayout(tmp_path / ".minecraft")
    monkeypatch.setattr(modpack.install_vanilla, "install_version", _fake_vanilla_install)
    fetcher = RecordingFetcher()

    info = modpack.detect(archive)
    assert info.files[0].sha512 == sha512
    report = modpack.install_modpack(
        layout, archive, instance_name="order", info=info, fetcher=fetcher
    )
    assert report.ok
    root = layout.version_dir("order")
    assert (root / "config/a.txt").read_bytes() == b"from-client"
    assert fetcher.jobs[0].sha512 == sha512
    assert fetcher.jobs[0].sha1 == "aa" * 20
    assert fetcher.jobs[0].size == 4


# --------------------------------------------------------------------------- #
# CurseForge 批量解析 / classId 分流 / URL 编码 / primary
# --------------------------------------------------------------------------- #


def test_detect_curse_prefers_primary_loader(tmp_path):
    manifest = {
        "manifestType": "minecraftModpack",
        "name": "primary 测试",
        "version": "1",
        "minecraft": {
            "version": "1.20.1",
            "modLoaders": [
                {"id": "forge-47.4.16", "primary": False},
                {"id": "fabric-0.15.11", "primary": True},
            ],
        },
        "files": [],
    }
    info = modpack.detect(_zip(tmp_path / "primary.zip", {"manifest.json": json.dumps(manifest).encode()}))
    assert (info.loader, info.loader_version) == ("fabric", "0.15.11")


def test_curse_batch_resolve_and_install_routes_classid_and_encodes(tmp_path, monkeypatch):
    manifest = {
        "manifestType": "minecraftModpack",
        "name": "批量 Curse",
        "version": "1",
        "minecraft": {"version": "1.20.1", "modLoaders": []},
        "files": [
            {"projectID": 1, "fileID": 101},
            {"projectID": 2, "fileID": 102},
            {"projectID": 3, "fileID": 103},
        ],
    }
    archive = _zip(
        tmp_path / "curse-batch.zip",
        {"manifest.json": json.dumps(manifest).encode()},
    )
    layout = GameLayout(tmp_path / ".minecraft")
    monkeypatch.setattr(modpack, "_install_loader", lambda *a, **k: False)
    monkeypatch.setattr(modpack.install_vanilla, "install_version", _fake_vanilla_install)

    files_data = [
        {
            "id": 101,
            "fileName": "My Mod [1.0].jar",
            "downloadUrl": None,
            "hashes": [
                {"algo": 2, "value": "sha256-value"},
                {"algo": 1, "value": "1" * 40},
            ],
            "fileLength": 12345,
        },
        {
            "id": 102,
            "fileName": "Pack [v2].zip",
            "downloadUrl": None,
            "hashes": [],
            "fileLength": 222,
        },
        {
            "id": 103,
            "fileName": "Shader (fast).zip",
            "downloadUrl": None,
            "hashes": [],
            "fileLength": 333,
        },
    ]

    def handler(url, method, payload):
        if url.endswith("/v1/mods/files") and method == "POST":
            assert payload == {"fileIds": [101, 102, 103]}
            return {"data": files_data}
        if url.endswith("/v1/mods") and method == "POST":
            # .jar 不会来查 classId，非 .jar 的 zip 才会
            assert payload == {"modIds": [2, 3]}
            return {
                "data": [
                    {"id": 2, "classId": 12},
                    {"id": 3, "classId": 6552},
                ]
            }
        raise AssertionError(f"意外的 CurseForge 请求：{method} {url}")

    calls = _fake_open_request(monkeypatch, handler)
    fetcher = RecordingFetcher()

    info = modpack.detect(archive)
    report = modpack.install_modpack(
        layout, archive, instance_name="curse-batch", info=info, fetcher=fetcher
    )
    assert report.ok and report.complete
    root = layout.version_dir("curse-batch")
    assert (root / "mods/My Mod [1.0].jar").read_bytes() == b"downloaded"
    assert (root / "resourcepacks/Pack [v2].zip").read_bytes() == b"downloaded"
    assert (root / "shaderpacks/Shader (fast).zip").read_bytes() == b"downloaded"

    encoded = urllib.parse.quote("My Mod [1.0].jar", safe="")
    assert encoded == "My%20Mod%20%5B1.0%5D.jar"
    expected_urls = [
        f"https://edge.forgecdn.net/files/{101 // 1000}/{101 % 1000}/{encoded}",
        f"https://mod.mcimirror.top/files/{101 // 1000}/{101 % 1000}/{encoded}",
    ]
    mod_job = next(job for job in fetcher.jobs if job.label == "mods/My Mod [1.0].jar")
    assert list(mod_job.urls) == expected_urls
    assert mod_job.sha1 == "1" * 40
    assert mod_job.size == 12345
    assert any(call[0].endswith("/v1/mods/files") for call in calls)
    assert any(call[0].endswith("/v1/mods") for call in calls)


def test_curse_batch_keeps_files_when_mods_endpoint_fails(tmp_path, monkeypatch):
    entries = [modpack.ModpackFile(path="", project_id=9, file_id=901)]
    monkeypatch.setattr(time_module, "sleep", lambda _seconds: None)

    def handler(url, method, payload):
        if url.endswith("/v1/mods/files") and method == "POST":
            return {
                "data": [
                    {
                        "id": 901,
                        "fileName": "Resource [x].zip",
                        "downloadUrl": None,
                        "hashes": [{"algo": 1, "value": "9" * 40}],
                        "fileLength": 99,
                    }
                ]
            }
        if url.endswith("/v1/mods") and method == "POST":
            return RuntimeError("POST /mods 失败")
        raise AssertionError(f"意外请求：{method} {url}")

    _fake_open_request(monkeypatch, handler)
    results = modpack._resolve_curse_batch(entries, "", cancel=None)
    path, urls, sha1, size = results[(9, 901)]
    assert path == "mods/Resource [x].zip"
    assert urls[0] == (
        "https://edge.forgecdn.net/files/0/901/"
        + urllib.parse.quote("Resource [x].zip", safe="")
    )
    assert sha1 == "9" * 40
    assert size == 99


# --------------------------------------------------------------------------- #
# GBK 中文文件名 + 外层目录
# --------------------------------------------------------------------------- #


def test_gbk_zip_multimc_wrapped_detects_and_extracts(tmp_path, monkeypatch):
    entries = {
        "我的整合包/mmc-pack.json": json.dumps(
            {
                "formatVersion": 1,
                "components": [{"uid": "net.minecraft", "version": "1.21.1"}],
            }
        ).encode(),
        "我的整合包/instance.cfg": "name=我的整合包\nInstanceType=OneSix\n".encode("utf-8"),
        "我的整合包/.minecraft/resourcepacks/中文材质.zip": b"resourcepack-bytes",
        "我的整合包/.minecraft/config/中文配置.txt": b"cfg",
    }
    archive = _raw_zip(tmp_path / "gbk-mmc.zip", entries, encoding="gbk")
    with zipfile.ZipFile(archive) as raw:
        assert all((info.flag_bits & 0x800) == 0 for info in raw.infolist())

    layout = GameLayout(tmp_path / ".minecraft")
    monkeypatch.setattr(modpack.install_vanilla, "install_version", _fake_vanilla_install)

    info = modpack.detect(archive)
    assert info.provider == "MultiMC"
    assert info.name == "我的整合包"
    assert info.overrides == ["我的整合包/.minecraft/"]

    report = modpack.install_modpack(
        layout, archive, instance_name="gbk-mmc", info=info, fetcher=RecordingFetcher()
    )
    assert report.ok
    root = layout.version_dir("gbk-mmc")
    assert (root / "resourcepacks/中文材质.zip").read_bytes() == b"resourcepack-bytes"
    assert (root / "config/中文配置.txt").read_bytes() == b"cfg"


def test_gbk_zip_hmcl_wrapped_directory(tmp_path):
    pack = {"jar": {"id": "1.20.1"}, "patches": [{"id": "fabric", "version": "0.15.11"}], "libraries": []}
    entries = {
        "HMCL外层/modpack.json": json.dumps({"name": "外层 HMCL", "version": "1"}).encode(),
        "HMCL外层/minecraft/pack.json": json.dumps(pack).encode(),
        "HMCL外层/minecraft/mods/中文模组.jar": b"mod",
    }
    info = modpack.detect(_raw_zip(tmp_path / "gbk-hmcl.zip", entries, encoding="gbk"))
    assert info.provider == "HMCL"
    assert info.name == "外层 HMCL"
    assert info.game_version == "1.20.1"
    assert (info.loader, info.loader_version) == ("fabric", "0.15.11")
    assert info.overrides == ["HMCL外层/minecraft/"]
    assert info.skip == {"HMCL外层/minecraft/pack.json"}


# --------------------------------------------------------------------------- #
# 安全防线
# --------------------------------------------------------------------------- #


def test_protected_core_files_cannot_be_overwritten(tmp_path, monkeypatch):
    instance = "safeinst"
    original_json = json.dumps({"id": instance, "clientVersion": "1.20.1"}).encode()
    manifest = {
        "name": "安全测试",
        "versionId": "1",
        "dependencies": {"minecraft": "1.20.1"},
        "files": [
            {"path": f"{instance}.json", "downloads": ["https://cdn.example/e1"], "hashes": {}},
            {"path": f"{instance}.jar", "downloads": ["https://cdn.example/e2"], "hashes": {}},
            {
                "path": f"{instance}.json.vanilla-backup",
                "downloads": ["https://cdn.example/e3"],
                "hashes": {},
            },
            {"path": "gelauncher-modpack.json", "downloads": ["https://cdn.example/e4"], "hashes": {}},
        ],
    }
    archive = _zip(
        tmp_path / "protected.mrpack",
        {
            "modrinth.index.json": json.dumps(manifest).encode(),
            f"overrides/{instance}.json": b"EVIL_JSON",
            f"overrides/{instance}.jar": b"EVIL_JAR",
            f"overrides/{instance}.json.vanilla-backup": b"EVIL_BACKUP",
            "overrides/gelauncher-modpack.json": b"EVIL_META",
        },
    )
    layout = GameLayout(tmp_path / ".minecraft")

    def fake_install(layout, version_id, *, instance_name=None, fetcher=None, cancel=None):
        return _fake_vanilla_install(
            layout,
            version_id,
            instance_name=instance_name,
            fetcher=fetcher,
            cancel=cancel,
            jar=b"ORIGINAL_JAR",
            backup=b"ORIGINAL_BACKUP",
        )

    monkeypatch.setattr(modpack.install_vanilla, "install_version", fake_install)
    fetcher = RecordingFetcher(payload=b"EVIL_DOWNLOAD")
    info = modpack.detect(archive)
    report = modpack.install_modpack(
        layout, archive, instance_name=instance, info=info, fetcher=fetcher
    )
    assert report.ok
    root = layout.version_dir(instance)
    assert (root / f"{instance}.json").read_bytes() == original_json
    assert (root / f"{instance}.jar").read_bytes() == b"ORIGINAL_JAR"
    assert (root / f"{instance}.json.vanilla-backup").read_bytes() == b"ORIGINAL_BACKUP"
    metadata = json.loads((root / "gelauncher-modpack.json").read_text(encoding="utf-8"))
    assert metadata["provider"] == "Modrinth"
    assert not fetcher.jobs, "受保护路径不应生成下载任务"


def test_overrides_skips_malicious_paths_and_symlinks(tmp_path, monkeypatch):
    instance = "security"
    manifest = {
        "name": "危险覆盖",
        "versionId": "1",
        "dependencies": {"minecraft": "1.20.1"},
        "files": [],
    }
    overrides_entries = {
        "overrides/../escape.txt": b"escape",
        "overrides/C:drive.txt": b"drive",
        "overrides/CON.txt": b"con",
        "overrides/mods/NUL": b"nul",
        "overrides/bad\x01name.txt": b"ctrl",
        "overrides/link.txt": b"/etc/passwd",
        "overrides/mods/ok.jar": b"ok",
    }
    symlink_attrs = {"overrides/link.txt": 0o120777 << 16}
    archive = tmp_path / "malicious.mrpack"
    entries = {"modrinth.index.json": json.dumps(manifest).encode(), **overrides_entries}
    _raw_zip(archive, entries, encoding="utf-8", external_attrs=symlink_attrs)
    with zipfile.ZipFile(archive) as raw:
        link_info = next(info for info in raw.infolist() if info.filename == "overrides/link.txt")
        assert link_info.external_attr == 0o120777 << 16

    layout = GameLayout(tmp_path / ".minecraft")
    monkeypatch.setattr(modpack.install_vanilla, "install_version", _fake_vanilla_install)
    info = modpack.detect(archive)
    report = modpack.install_modpack(
        layout, archive, instance_name=instance, info=info, fetcher=RecordingFetcher()
    )
    assert report.ok
    root = layout.version_dir(instance)
    assert (root / "mods/ok.jar").read_bytes() == b"ok"
    for bad_name in ("C:drive.txt", "CON.txt", "bad\x01name.txt", "link.txt"):
        assert not (root / bad_name).exists(), f"{bad_name} 不应被解压"
    # Windows 上 Path("mods/NUL").exists() 会命中设备名，所以直接看目录内容
    assert sorted(entry.name for entry in (root / "mods").iterdir()) == ["ok.jar"]
    assert not (layout.versions_dir / "escape.txt").exists()
    assert not (tmp_path / "escape.txt").exists()
    assert not (tmp_path / ".minecraft" / "escape.txt").exists()


@pytest.mark.parametrize(
    "name",
    ["CON", "nul.txt", "COM1", "LPT9", "bad\x01name", "bad\nname"],
)
def test_validate_instance_name_rejects_reserved_and_control(name):
    with pytest.raises(InstallError):
        modpack.install_vanilla.validate_instance_name(name)


# --------------------------------------------------------------------------- #
# 取消与保留实例策略
# --------------------------------------------------------------------------- #


def test_cancel_during_curse_batch_resolution(tmp_path, monkeypatch):
    token = CancelToken()
    entries = [
        modpack.ModpackFile(path="", project_id=1, file_id=101),
        modpack.ModpackFile(path="", project_id=2, file_id=102),
    ]

    def handler(url, method, payload):
        if url.endswith("/v1/mods/files") and method == "POST":
            token.cancel()
            return {
                "data": [
                    {"id": 101, "fileName": "a.jar", "fileLength": 1},
                    {"id": 102, "fileName": "b.zip", "fileLength": 2},
                ]
            }
        raise AssertionError(f"取消后不应继续请求：{method} {url}")

    _fake_open_request(monkeypatch, handler)
    with pytest.raises(Cancelled):
        modpack._resolve_curse_batch(entries, "", cancel=token)


def test_cancel_during_overrides_extraction(tmp_path, monkeypatch):
    manifest = {
        "name": "取消耗时",
        "versionId": "1",
        "dependencies": {"minecraft": "1.20.1"},
        "files": [],
    }
    archive = _zip(
        tmp_path / "cancel.mrpack",
        {
            "modrinth.index.json": json.dumps(manifest).encode(),
            "overrides/config/a.txt": b"should-not-write",
        },
    )
    layout = GameLayout(tmp_path / ".minecraft")
    monkeypatch.setattr(modpack.install_vanilla, "install_version", _fake_vanilla_install)
    token = CancelToken()

    def progress(stage, message):
        if stage == "overrides":
            token.cancel()

    info = modpack.detect(archive)
    with pytest.raises(Cancelled):
        modpack.install_modpack(
            layout,
            archive,
            instance_name="cancelled",
            info=info,
            fetcher=RecordingFetcher(),
            progress=progress,
            cancel=token,
        )
    assert not (layout.version_dir("cancelled") / "config/a.txt").exists()


def test_partial_download_failure_keeps_instance_and_records_failed(tmp_path, monkeypatch):
    manifest = {
        "name": "部分失败",
        "versionId": "1",
        "dependencies": {"minecraft": "1.20.1"},
        "files": [
            {"path": "mods/good.jar", "downloads": ["https://cdn.example/good.jar"], "hashes": {}},
            {"path": "mods/bad.jar", "downloads": ["https://cdn.example/bad.jar"], "hashes": {}},
        ],
    }
    archive = _zip(tmp_path / "partial.mrpack", {"modrinth.index.json": json.dumps(manifest).encode()})
    layout = GameLayout(tmp_path / ".minecraft")
    monkeypatch.setattr(modpack.install_vanilla, "install_version", _fake_vanilla_install)
    fetcher = RecordingFetcher(fail_labels={"mods/bad.jar"})

    info = modpack.detect(archive)
    report = modpack.install_modpack(
        layout, archive, instance_name="partial", info=info, fetcher=fetcher
    )
    assert report.complete is False
    root = layout.version_dir("partial")
    assert root.is_dir()
    assert (root / "mods/good.jar").read_bytes() == b"downloaded"
    metadata = json.loads((root / "gelauncher-modpack.json").read_text(encoding="utf-8"))
    assert metadata["failed"] == ["mods/bad.jar"]


def test_install_modpack_writes_manifest_files(tmp_path, monkeypatch):
    manifest = {
        "name": "manifest",
        "versionId": "1",
        "dependencies": {"minecraft": "1.20.1"},
        "files": [
            {
                "path": "mods/example.jar",
                "downloads": ["https://cdn.example/example.jar"],
                "hashes": {"sha1": "abc", "sha512": "def"},
                "fileSize": 321,
            }
        ],
    }
    archive = _zip(
        tmp_path / "manifest.mrpack",
        {"modrinth.index.json": json.dumps(manifest).encode()},
    )
    layout = GameLayout(tmp_path / ".minecraft")
    monkeypatch.setattr(modpack.install_vanilla, "install_version", _fake_vanilla_install)
    info = modpack.detect(archive)
    modpack.install_modpack(
        layout, archive, instance_name="mf", info=info, fetcher=RecordingFetcher()
    )
    metadata = json.loads(
        (layout.version_dir("mf") / "gelauncher-modpack.json").read_text(encoding="utf-8")
    )
    assert metadata["manifestFiles"] == [
        {
            "path": "mods/example.jar",
            "urls": ["https://cdn.example/example.jar"],
            "sha1": "abc",
            "sha512": "def",
            "size": 321,
            "projectId": None,
            "fileId": None,
            "required": True,
        }
    ]


def test_install_curse_metadata_records_resolved_batch_fields(tmp_path, monkeypatch):
    archive = _zip(
        tmp_path / "c_batch.zip",
        {
            "manifest.json": json.dumps(
                {
                    "manifestType": "minecraftModpack",
                    "name": "cb",
                    "minecraft": {"version": "1.20.1", "modLoaders": [{"id": "forge-47.4.16"}]},
                    "files": [{"projectID": 11, "fileID": 22}],
                }
            ).encode()
        },
    )
    layout = GameLayout(tmp_path / ".minecraft")
    monkeypatch.setattr(modpack, "_install_loader", lambda *a, **k: False)
    monkeypatch.setattr(modpack.install_vanilla, "install_version", _fake_vanilla_install)
    monkeypatch.setattr(
        modpack,
        "_resolve_curse_batch",
        lambda entries, key, cancel=None, max_workers=6: {
            (11, 22): ("mods/resolved.jar", ["https://cdn/resolved.jar"], "a" * 40, 123)
        },
    )
    info = modpack.detect(archive)
    modpack.install_modpack(
        layout,
        archive,
        instance_name="cb",
        info=info,
        curse_api_key="KEY",
        fetcher=RecordingFetcher(payload=b"x"),
    )
    metadata = json.loads(
        (layout.version_dir("cb") / "gelauncher-modpack.json").read_text(encoding="utf-8")
    )
    assert metadata["manifestFiles"][0] == {
        "path": "mods/resolved.jar",
        "urls": ["https://cdn/resolved.jar"],
        "sha1": "a" * 40,
        "sha512": None,
        "size": 123,
        "projectId": 11,
        "fileId": 22,
        "required": True,
    }
    assert metadata["failed"] == []
    assert metadata["unresolved"] == []


def test_repair_modpack_files_modrinth_missing_and_skips_valid(tmp_path):
    layout = GameLayout(tmp_path / ".minecraft")
    root = layout.version_dir("mp")
    root.mkdir(parents=True, exist_ok=True)
    existing = root / "mods" / "ok.jar"
    existing.parent.mkdir(parents=True, exist_ok=True)
    existing.write_bytes(b"valid")
    metadata = {
        "provider": "Modrinth",
        "name": "mp",
        "version": "1",
        "gameVersion": "1.20.1",
        "loader": None,
        "loaderVersion": None,
        "notes": [],
        "files": ["mods/ok.jar", "mods/missing.jar"],
        "failed": ["mods/missing.jar"],
        "unresolved": [],
        "manifestFiles": [
            {
                "path": "mods/ok.jar",
                "urls": ["https://cdn.example/ok.jar"],
                "sha1": None,
                "sha512": None,
                "size": 5,
                "projectId": None,
                "fileId": None,
                "required": True,
            },
            {
                "path": "mods/missing.jar",
                "urls": ["https://cdn.example/missing.jar"],
                "sha1": None,
                "sha512": None,
                "size": 6,
                "projectId": None,
                "fileId": None,
                "required": True,
            },
        ],
    }
    (root / "gelauncher-modpack.json").write_text(
        json.dumps(metadata), encoding="utf-8"
    )
    fetcher = RecordingFetcher(payload=b"fixed!")
    result = modpack.repair_modpack_files(layout, "mp", fetcher=fetcher)
    assert result is not None
    assert result.checked == 2
    assert result.downloads.skipped == 1
    assert result.downloads.downloaded == 1
    assert result.unresolved == []
    assert result.notes == []
    assert [job.label for job in fetcher.jobs] == ["mods/missing.jar"]
    assert (root / "mods" / "missing.jar").read_bytes() == b"fixed!"
    updated = json.loads((root / "gelauncher-modpack.json").read_text(encoding="utf-8"))
    assert updated["failed"] == []
    assert updated["unresolved"] == []
    assert [item["path"] for item in updated["manifestFiles"]] == [
        "mods/ok.jar",
        "mods/missing.jar",
    ]


def test_repair_modpack_files_curse_batch_and_single_fallback(tmp_path, monkeypatch):
    layout = GameLayout(tmp_path / ".minecraft")
    root = layout.version_dir("cf")
    root.mkdir(parents=True, exist_ok=True)
    metadata = {
        "provider": "CurseForge",
        "files": ["", ""],
        "failed": ["project 11", "project 33"],
        "unresolved": ["project 11", "project 33"],
        "manifestFiles": [
            {
                "path": "",
                "urls": [],
                "sha1": None,
                "sha512": None,
                "size": None,
                "projectId": 11,
                "fileId": 22,
                "required": True,
            },
            {
                "path": "",
                "urls": [],
                "sha1": None,
                "sha512": None,
                "size": None,
                "projectId": 33,
                "fileId": 44,
                "required": True,
            },
        ],
    }
    (root / "gelauncher-modpack.json").write_text(
        json.dumps(metadata), encoding="utf-8"
    )
    monkeypatch.setattr(
        modpack,
        "_resolve_curse_batch",
        lambda entries, key, cancel=None, max_workers=6: {
            (11, 22): ("mods/batch.jar", ["https://cdn/batch.jar"], "b" * 40, 7)
        },
    )
    monkeypatch.setattr(
        modpack,
        "_curse_file",
        lambda project, file, key: ("single.jar", ["https://cdn/single.jar"]),
    )
    fetcher = RecordingFetcher(payload=b"payload")
    result = modpack.repair_modpack_files(
        layout, "cf", fetcher=fetcher, curse_api_key="KEY"
    )
    assert result is not None
    assert result.downloads.downloaded == 2
    assert result.unresolved == []
    assert sorted(job.label for job in fetcher.jobs) == [
        "mods/batch.jar",
        "mods/single.jar",
    ]
    updated = json.loads((root / "gelauncher-modpack.json").read_text(encoding="utf-8"))
    assert updated["failed"] == []
    assert updated["unresolved"] == []
    paths = [item["path"] for item in updated["manifestFiles"]]
    assert paths == ["mods/batch.jar", "mods/single.jar"]
    assert updated["manifestFiles"][0]["sha1"] == "b" * 40
    assert updated["manifestFiles"][0]["size"] == 7
    assert updated["manifestFiles"][0]["urls"] == ["https://cdn/batch.jar"]


def test_repair_modpack_files_legacy_missing_and_present(tmp_path):
    layout = GameLayout(tmp_path / ".minecraft")
    root = layout.version_dir("old")
    root.mkdir(parents=True, exist_ok=True)
    (root / "mods").mkdir(parents=True, exist_ok=True)
    (root / "mods" / "present.jar").write_bytes(b"x")
    metadata = {
        "provider": "Modrinth",
        "files": ["mods/present.jar", "mods/lost.jar"],
        "failed": ["mods/lost.jar"],
        "unresolved": [],
    }
    (root / "gelauncher-modpack.json").write_text(
        json.dumps(metadata), encoding="utf-8"
    )
    result = modpack.repair_modpack_files(layout, "old", fetcher=RecordingFetcher())
    assert result is not None
    assert result.unresolved == ["mods/lost.jar"]
    assert result.notes == [
        "有 1 个旧版导入缺失的整合包文件缺少下载信息，无法自动补全，请重新导入整合包"
    ]
    assert result.checked == 2

    (root / "mods" / "lost.jar").write_bytes(b"y")
    metadata["failed"] = []
    (root / "gelauncher-modpack.json").write_text(
        json.dumps(metadata), encoding="utf-8"
    )
    result2 = modpack.repair_modpack_files(layout, "old", fetcher=RecordingFetcher())
    assert result2 is not None
    assert result2.unresolved == []
    assert result2.notes == []


def test_repair_modpack_files_corrupt_metadata_returns_note(tmp_path):
    layout = GameLayout(tmp_path / ".minecraft")
    root = layout.version_dir("bad")
    root.mkdir(parents=True, exist_ok=True)
    (root / "gelauncher-modpack.json").write_text("{broken", encoding="utf-8")
    result = modpack.repair_modpack_files(layout, "bad", fetcher=RecordingFetcher())
    assert result is not None
    assert result.unresolved == []
    assert result.notes
    assert "损坏" in result.notes[0]


# --------------------------------------------------------------------------- #
# 加载器 Java 兼容选择 + CLI 回滚/退出码 + UI 并发守卫
# --------------------------------------------------------------------------- #


def test_resolve_loader_java_picks_java8_for_old_instance(tmp_path, monkeypatch):
    layout = GameLayout(tmp_path / "mc")
    path = layout.version_json_path("old")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"id": "old", "javaVersion": {"majorVersion": 8}}), encoding="utf-8")

    p8 = tmp_path / "jdk8" / "java.exe"
    p21 = tmp_path / "jdk21" / "java.exe"
    p25 = tmp_path / "jdk25" / "java.exe"
    runtimes = {
        str(p25): JavaRuntime(p25, "25.0.1"),
        str(p21): JavaRuntime(p21, "21.0.5"),
        str(p8): JavaRuntime(p8, "1.8.0_392"),
    }
    monkeypatch.setattr(install_loader, "probe_java_cached", lambda candidate: runtimes.get(str(candidate)))

    chosen = install_loader._resolve_loader_java(
        layout, "old", candidate_paths=[p25, p21, p8]
    )
    assert chosen.major == 8
    assert chosen.path == p8


def test_resolve_loader_java_without_any_java_raises_loader_error(tmp_path, monkeypatch):
    layout = GameLayout(tmp_path / "mc")
    path = layout.version_json_path("old")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"id": "old", "javaVersion": {"majorVersion": 8}}), encoding="utf-8")
    monkeypatch.setattr(install_loader, "probe_java_cached", lambda candidate: None)
    monkeypatch.setattr(install_loader, "installed_javas", lambda: [])

    def no_java(_required):
        raise JavaError("未找到 Java")

    monkeypatch.setattr(install_loader, "find_java", no_java)
    with pytest.raises(install_loader.LoaderInstallError) as excinfo:
        install_loader._resolve_loader_java(
            layout, "old", candidate_paths=[tmp_path / "missing" / "java.exe"]
        )
    assert not isinstance(excinfo.value, JavaError)
    assert "Java 8" in str(excinfo.value)


def _cli_modpack_args(archive: Path, layout: GameLayout, *, instance_name: str | None):
    return SimpleNamespace(
        file=archive,
        instance_name=instance_name,
        version=None,
        java=None,
        game_dir=layout.root,
        threads=1,
        source="official",
    )


def _simple_modrinth_archive(tmp_path: Path, name: str = "cli") -> Path:
    manifest = {
        "name": name,
        "versionId": "1",
        "dependencies": {"minecraft": "1.20.1"},
        "files": [],
    }
    return _zip(tmp_path / f"{name}.mrpack", {"modrinth.index.json": json.dumps(manifest).encode()})


def test_cli_import_modpack_cleans_up_created_instance_on_error(tmp_path, monkeypatch):
    layout = GameLayout(tmp_path / ".minecraft")
    archive = _simple_modrinth_archive(tmp_path)
    config = Config(game_dir=str(layout.root), download_source="official")

    def failing_install(layout, version_id, *, instance_name=None, fetcher=None, cancel=None):
        root = layout.version_dir(instance_name)
        root.mkdir(parents=True, exist_ok=True)
        layout.version_json_path(instance_name).write_text("{}", encoding="utf-8")
        report = SimpleNamespace(ok=False)
        report.downloads = DownloadReport()
        report.downloads.failures.append(("原版文件", "模拟失败"))
        return report

    monkeypatch.setattr(modpack.install_vanilla, "install_version", failing_install)
    code = cli.cmd_import_modpack(_cli_modpack_args(archive, layout, instance_name="新实例"), config)
    assert code == 1
    assert not layout.version_dir("新实例").exists()


def test_cli_import_modpack_never_deletes_existing_instance(tmp_path):
    layout = GameLayout(tmp_path / ".minecraft")
    archive = _simple_modrinth_archive(tmp_path)
    config = Config(game_dir=str(layout.root), download_source="official")
    existing = layout.version_dir("已有实例")
    existing.mkdir(parents=True, exist_ok=True)
    existing_json = layout.version_json_path("已有实例")
    existing_json.write_text('{"keep": true}', encoding="utf-8")

    code = cli.cmd_import_modpack(_cli_modpack_args(archive, layout, instance_name="已有实例"), config)
    assert code == 1
    assert existing.is_dir()
    assert existing_json.read_text(encoding="utf-8") == '{"keep": true}'


def test_cli_import_modpack_retains_instance_when_unresolved(tmp_path, monkeypatch):
    layout = GameLayout(tmp_path / ".minecraft")
    manifest = {
        "manifestType": "minecraftModpack",
        "name": "未解析包",
        "version": "1",
        "minecraft": {"version": "1.20.1", "modLoaders": []},
        "files": [{"projectID": 11, "fileID": 22}],
    }
    archive = _zip(tmp_path / "unresolved.zip", {"manifest.json": json.dumps(manifest).encode()})
    config = Config(game_dir=str(layout.root), download_source="official")
    monkeypatch.setattr(modpack.install_vanilla, "install_version", _fake_vanilla_install)

    def broken_curse(project, file, key):
        raise RuntimeError("CurseForge 不可用")

    monkeypatch.setattr(modpack, "_curse_file", broken_curse)
    code = cli.cmd_import_modpack(_cli_modpack_args(archive, layout, instance_name="留存实例"), config)
    assert code == 1
    root = layout.version_dir("留存实例")
    assert root.is_dir()
    metadata = json.loads((root / "gelauncher-modpack.json").read_text(encoding="utf-8"))
    assert metadata["unresolved"]


def test_ui_import_modpack_busy_guard_does_not_begin_task(tmp_path):
    ui_app = pytest.importorskip("gelauncher.ui.app")

    class FakeSelf:
        def __init__(self):
            self.layout = GameLayout(tmp_path / ".minecraft")
            self.busy = True
            self.begin_called = False

        def begin_task(self, instance):
            self.begin_called = True
            raise AssertionError("busy 时不应该调用 begin_task")

    fake = FakeSelf()
    archive = tmp_path / "never.mrpack"
    info = SimpleNamespace(name="x")
    result = ui_app.LauncherApp.import_modpack(fake, archive, info, "新实例", "1.20.1")
    assert result is not None
    assert "还没结束" in result
    assert fake.begin_called is False


def test_curse_batch_queries_chunks_concurrently(monkeypatch):
    entries = [
        modpack.ModpackFile(path="", project_id=i, file_id=1000 + i)
        for i in range(1, 42)
    ]
    barrier = threading.Barrier(2, timeout=5)

    def fake_curse_json(path, api_key, *, method="GET", payload=None):
        assert path == "/mods/files"
        barrier.wait()
        ids = payload["fileIds"]
        return {
            "data": [
                {"id": fid, "fileName": f"m{fid}.jar", "fileLength": 1}
                for fid in ids
            ]
        }

    monkeypatch.setattr(modpack, "_curse_json", fake_curse_json)
    results = modpack._resolve_curse_batch(entries, "", max_workers=2)
    assert len(results) == 41
    assert all(path.startswith("mods/") for path, _urls, _sha1, _size in results.values())


def test_install_curse_single_fallback_concurrent_keeps_order(tmp_path, monkeypatch):
    manifest = {
        "manifestType": "minecraftModpack",
        "name": "concurrent",
        "minecraft": {"version": "1.20.1", "modLoaders": []},
        "files": [
            {"projectID": 1, "fileID": 11},
            {"projectID": 2, "fileID": 22},
            {"projectID": 3, "fileID": 33},
        ],
    }
    archive = _zip(
        tmp_path / "concurrent.zip",
        {"manifest.json": json.dumps(manifest).encode()},
    )
    layout = GameLayout(tmp_path / ".minecraft")
    monkeypatch.setattr(modpack, "_install_loader", lambda *a, **k: False)
    monkeypatch.setattr(modpack.install_vanilla, "install_version", _fake_vanilla_install)
    barrier = threading.Barrier(3, timeout=5)

    def fake_curse_file(project, file, key):
        barrier.wait()
        if project == 1:
            time_module.sleep(0.05)
        return (f"m{project}.jar", [f"https://cdn/{project}.jar"])

    monkeypatch.setattr(modpack, "_curse_file", fake_curse_file)
    fetcher = RecordingFetcher()
    info = modpack.detect(archive)
    report = modpack.install_modpack(
        layout,
        archive,
        instance_name="concurrent",
        info=info,
        fetcher=fetcher,
    )
    assert report.ok
    assert [job.label for job in fetcher.jobs] == [
        "mods/m1.jar",
        "mods/m2.jar",
        "mods/m3.jar",
    ]


def test_curse_single_fallback_propagates_cancel(tmp_path, monkeypatch):
    manifest = {
        "manifestType": "minecraftModpack",
        "name": "cancel-fallback",
        "minecraft": {"version": "1.20.1", "modLoaders": []},
        "files": [
            {"projectID": 1, "fileID": 11},
            {"projectID": 2, "fileID": 22},
        ],
    }
    archive = _zip(
        tmp_path / "cancel-fallback.zip",
        {"manifest.json": json.dumps(manifest).encode()},
    )
    layout = GameLayout(tmp_path / ".minecraft")
    monkeypatch.setattr(modpack, "_install_loader", lambda *a, **k: False)
    monkeypatch.setattr(modpack.install_vanilla, "install_version", _fake_vanilla_install)
    token = CancelToken()

    def fake_curse_file(project, file, key):
        token.cancel()
        return (f"m{project}.jar", [f"https://cdn/{project}.jar"])

    monkeypatch.setattr(modpack, "_curse_file", fake_curse_file)
    info = modpack.detect(archive)
    with pytest.raises(Cancelled):
        modpack.install_modpack(
            layout,
            archive,
            instance_name="cancel-fallback",
            info=info,
            fetcher=RecordingFetcher(),
            cancel=token,
        )
