"""加载器支持的游戏版本查询：磁盘缓存兜底、多源 stale 策略、内存 single-flight。"""

from __future__ import annotations

import json
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from gelauncher.core import install_loader, net
from gelauncher.core.install_loader import (
    LoaderInstallError,
    LoaderSupportCache,
    LoaderSupportResult,
    LoaderUnsupportedError,
)
from gelauncher.core.net import (
    BMCLAPI,
    OFFICIAL,
    DownloadError,
    Fetcher,
    Source,
)


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):  # noqa: N802
        server: "Server" = self.server  # type: ignore[assignment]
        path = self.path.split("?")[0]
        server.requests.append(path)
        data = server.routes.get(path)
        if data is None:
            self.send_response(404)
            self.end_headers()
            return
        self.send_response(200)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


class Server(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self):
        super().__init__(("127.0.0.1", 0), Handler)
        self.routes: dict[str, bytes] = {}
        self.requests: list[str] = []


@pytest.fixture
def server():
    srv = Server()
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    net.reset_health_cache()
    try:
        yield srv
    finally:
        srv.shutdown()
        srv.server_close()
        net.reset_health_cache()


def _base(server: Server) -> str:
    return f"http://127.0.0.1:{server.server_address[1]}"


def _source(server: Server, name: str = "bmclapi") -> Source:
    base = _base(server)
    return Source(
        name=name,
        host_map=(
            ("meta.fabricmc.net", f"{base}/fabric-meta"),
            ("maven.fabricmc.net", f"{base}/maven"),
            ("maven.minecraftforge.net", f"{base}/maven"),
            ("files.minecraftforge.net", f"{base}/files"),
            ("bmclapi2.bangbang93.com", f"{base}/bmcl"),
        ),
    )


def _fetcher(server: Server, tmp_path, name: str = "bmclapi") -> Fetcher:
    return Fetcher(
        sources=(_source(server, name),),
        retries=1,
        timeout=2,
        race=False,
        cache_dir=tmp_path / "cache",
    )


# --------------------------------------------------------------------------- #
# Fetcher.get_bytes_with_meta
# --------------------------------------------------------------------------- #


def test_get_bytes_with_meta_fresh_cache_hit(server, tmp_path):
    url = f"{_base(server)}/meta.json"
    server.routes["/meta.json"] = b"OLD"
    fetcher = Fetcher(
        sources=(OFFICIAL,),
        retries=1,
        timeout=2,
        race=False,
        cache_dir=tmp_path / "cache",
    )
    data, stale = fetcher.get_bytes_with_meta(url, ttl=3600)
    assert data == b"OLD" and stale is False

    # 源内容变了也不能穿透新鲜缓存
    server.routes["/meta.json"] = b"NEW"
    data2, stale2 = fetcher.get_bytes_with_meta(url, ttl=3600)
    assert data2 == b"OLD" and stale2 is False
    assert server.requests.count("/meta.json") == 1


def test_get_bytes_with_meta_allow_stale_after_ttl(server, tmp_path):
    url = f"{_base(server)}/meta.json"
    server.routes["/meta.json"] = b"OLD"
    fetcher = Fetcher(
        sources=(OFFICIAL,),
        retries=1,
        timeout=2,
        race=False,
        cache_dir=tmp_path / "cache",
    )
    assert fetcher.get_bytes_with_meta(url, ttl=3600) == (b"OLD", False)
    path = fetcher._cache_path(url)
    assert path is not None
    old = time.time() - 10000
    os.utime(path, (old, old))
    server.routes.pop("/meta.json")  # 断网 / 404

    data, stale = fetcher.get_bytes_with_meta(url, ttl=60, allow_stale=True)
    assert data == b"OLD" and stale is True

    with pytest.raises(DownloadError):
        fetcher.get_bytes_with_meta(url, ttl=60, allow_stale=False)

    # get_bytes 保持向后兼容
    with pytest.raises(DownloadError):
        fetcher.get_bytes(url, ttl=60)
    assert (
        fetcher.get_bytes(url, ttl=60, allow_stale=True) == b"OLD"
    )


def test_meta_cache_dir_isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("GELAUNCHER_CONFIG_DIR", str(tmp_path / "cfg"))
    from gelauncher.config import meta_cache_dir

    assert meta_cache_dir() == tmp_path / "cfg" / "cache" / "meta"


# --------------------------------------------------------------------------- #
# supported_mc_versions / check_loader_support
# --------------------------------------------------------------------------- #


def test_fabric_intermediary_supported_and_unsupported(server, tmp_path):
    server.routes["/fabric-meta/v2/versions/intermediary"] = json.dumps(
        [{"version": "1.21.4"}, {"version": "1.20.1"}]
    ).encode()
    fetcher = _fetcher(server, tmp_path)

    versions, stale = install_loader.supported_mc_versions(fetcher, "fabric")
    assert versions == frozenset({"1.21.4", "1.20.1"})
    assert stale is False

    assert (
        install_loader.check_loader_support(fetcher, "fabric", "1.21.4").status
        == "supported"
    )
    unsupported = install_loader.check_loader_support(fetcher, "fabric", "1.12.2")
    assert unsupported.status == "unsupported"
    assert unsupported.stale is False


def test_unknown_when_offline_without_cache(server, tmp_path):
    fetcher = _fetcher(server, tmp_path)
    result = install_loader.check_loader_support(
        fetcher, "fabric", "1.21.4", ttl=60, allow_stale=True
    )
    assert result.status == "unknown"
    assert result.error


def test_offline_uses_expired_disk_cache_with_stale_flag(server, tmp_path):
    server.routes["/fabric-meta/v2/versions/intermediary"] = json.dumps(
        [{"version": "1.21.4"}, {"version": "1.20.1"}]
    ).encode()
    fetcher = _fetcher(server, tmp_path)
    assert (
        install_loader.check_loader_support(
            fetcher, "fabric", "1.21.4", ttl=3600
        ).status
        == "supported"
    )
    path = fetcher._cache_path(install_loader.FABRIC_INTERMEDIARY_URL)
    assert path is not None
    old = time.time() - 10000
    os.utime(path, (old, old))
    server.routes.pop("/fabric-meta/v2/versions/intermediary")

    supported = install_loader.check_loader_support(
        fetcher, "fabric", "1.21.4", ttl=60, allow_stale=True
    )
    assert supported.status == "supported"
    assert supported.stale is True

    unsupported = install_loader.check_loader_support(
        fetcher, "fabric", "1.12.2", ttl=60, allow_stale=True
    )
    assert unsupported.status == "unsupported"
    assert unsupported.stale is True


def test_forge_mirror_mc_list(server, tmp_path):
    server.routes["/bmcl/forge/minecraft"] = json.dumps(
        ["1.21.8", "1.20.1"]
    ).encode()
    fetcher = _fetcher(server, tmp_path, name="bmclapi")
    versions, stale = install_loader.supported_mc_versions(fetcher, "forge")
    assert versions == frozenset({"1.21.8", "1.20.1"})
    assert stale is False
    assert (
        install_loader.check_loader_support(fetcher, "forge", "1.21.8").status
        == "supported"
    )
    assert (
        install_loader.check_loader_support(fetcher, "forge", "1.12.2").status
        == "unsupported"
    )


def test_forge_official_promotions(server, tmp_path):
    server.routes[
        "/files/net/minecraftforge/forge/promotions_slim.json"
    ] = json.dumps(
        {
            "promos": {
                "1.21.8-recommended": "58.1.26",
                "1.20.1-latest": "47.4.0",
            }
        }
    ).encode()
    fetcher = _fetcher(server, tmp_path, name="official")
    versions, stale = install_loader.supported_mc_versions(fetcher, "forge")
    assert versions == frozenset({"1.21.8", "1.20.1"})
    assert stale is False


def test_forge_official_falls_back_to_maven_metadata(server, tmp_path):
    server.routes["/maven/net/minecraftforge/forge/maven-metadata.xml"] = (
        b"<metadata><versioning><versions>"
        b"<version>1.21.8-58.0.0</version>"
        b"<version>1.20.1-47.4.0</version>"
        b"<version>1.12.2-14.23.5.2860</version>"
        b"</versions></versioning></metadata>"
    )
    fetcher = _fetcher(server, tmp_path, name="official")
    versions, stale = install_loader.supported_mc_versions(fetcher, "forge")
    assert versions == frozenset({"1.21.8", "1.20.1", "1.12.2"})
    assert stale is False


def test_forge_multi_source_does_not_use_stale_source1_when_source2_fresh(server, tmp_path):
    server.routes["/bmcl/forge/minecraft"] = json.dumps(["1.21.8"]).encode()
    # 用 auto 模式（非仅官方 / 仅镜像）才会走"镜像列表 → promotions → maven"顺序
    fetcher = _fetcher(server, tmp_path, name="auto")
    versions, stale = install_loader.supported_mc_versions(
        fetcher, "forge", ttl=3600
    )
    assert versions == frozenset({"1.21.8"})
    assert stale is False

    # 源 1 挂掉（磁盘上还留着旧缓存），源 2 在线且有新数据
    server.routes.pop("/bmcl/forge/minecraft")
    server.routes[
        "/files/net/minecraftforge/forge/promotions_slim.json"
    ] = json.dumps(
        {
            "promos": {
                "1.21.8-recommended": "58.1.26",
                "1.20.1-recommended": "47.4.0",
            }
        }
    ).encode()

    versions2, stale2 = install_loader.supported_mc_versions(
        fetcher, "forge", ttl=0, allow_stale=True
    )
    assert versions2 == frozenset({"1.21.8", "1.20.1"})
    assert stale2 is False


def _patch_neoforge_urls(monkeypatch, base: str) -> None:
    monkeypatch.setattr(
        install_loader, "NEOFORGE_VERSIONS_API", f"{base}/api/neoforge"
    )
    monkeypatch.setattr(
        install_loader, "NEOFORGE_LEGACY_FORGE_API", f"{base}/api/legacy-forge"
    )
    monkeypatch.setattr(
        install_loader,
        "NEOFORGE_MAVEN_METADATA_URL",
        f"{base}/maven/neoforge-metadata.xml",
    )


def test_neoforge_official_api_with_legacy_1201(server, tmp_path, monkeypatch):
    base = _base(server)
    _patch_neoforge_urls(monkeypatch, base)
    server.routes["/api/neoforge"] = json.dumps(
        {"versions": ["20.2.86", "21.1.0", "26.1.0.5"]}
    ).encode()
    server.routes["/api/legacy-forge"] = json.dumps(
        {"versions": ["1.20.1-47.1.0", "47.4.0"]}
    ).encode()
    fetcher = Fetcher(
        sources=(Source(name="official", host_map=()),),
        retries=1,
        timeout=2,
        race=False,
        cache_dir=tmp_path / "cache",
    )
    versions, stale = install_loader.supported_mc_versions(fetcher, "neoforge")
    assert {"1.20.2", "1.21.1", "26.1", "1.20.1"} <= set(versions)
    assert stale is False
    for mc in ("1.20.1", "1.20.2", "1.21.1", "26.1"):
        assert (
            install_loader.check_loader_support(fetcher, "neoforge", mc).status
            == "supported"
        )
    assert (
        install_loader.check_loader_support(fetcher, "neoforge", "1.19.4").status
        == "unsupported"
    )


def test_neoforge_official_xml_fallback(server, tmp_path, monkeypatch):
    base = _base(server)
    _patch_neoforge_urls(monkeypatch, base)
    # 主 API 404，maven-metadata 兜底；legacy 也 404 时保底并入 1.20.1
    server.routes["/maven/neoforge-metadata.xml"] = (
        b"<metadata><versioning><versions>"
        b"<version>20.2.86</version>"
        b"<version>21.1.0</version>"
        b"</versions></versioning></metadata>"
    )
    fetcher = Fetcher(
        sources=(Source(name="official", host_map=()),),
        retries=1,
        timeout=2,
        race=False,
        cache_dir=tmp_path / "cache",
    )
    versions, stale = install_loader.supported_mc_versions(fetcher, "neoforge")
    assert {"1.20.2", "1.21.1", "1.20.1"} <= set(versions)
    assert stale is False


def test_neoforge_mirror_falls_back_to_bmcl_single_list(server, tmp_path, monkeypatch):
    base = _base(server)
    _patch_neoforge_urls(monkeypatch, base)
    monkeypatch.setattr(install_loader, "BMCLAPI_ROOT", base)
    server.routes["/neoforge/list/1.21.1"] = b"[]"
    fetcher = Fetcher(
        sources=(Source(name="bmclapi"),),
        retries=1,
        timeout=2,
        race=False,
        cache_dir=tmp_path / "cache",
    )
    result = install_loader.check_loader_support(
        fetcher, "neoforge", "1.21.1", ttl=0
    )
    assert result.status == "unsupported"
    assert result.stale is False

    server.routes["/neoforge/list/1.21.1"] = json.dumps(
        [{"version": "21.1.0"}]
    ).encode()
    result2 = install_loader.check_loader_support(
        fetcher, "neoforge", "1.21.1", ttl=0
    )
    assert result2.status == "supported"
    assert result2.stale is False


def test_neoforge_auto_falls_back_to_bmcl_when_official_unreachable(
    server, tmp_path, monkeypatch
):
    base = _base(server)
    _patch_neoforge_urls(monkeypatch, base)
    monkeypatch.setattr(install_loader, "BMCLAPI_ROOT", base)
    server.routes["/neoforge/list/1.21.1"] = json.dumps(
        [{"version": "21.1.0"}]
    ).encode()
    fetcher = Fetcher(
        sources=(OFFICIAL, BMCLAPI),
        retries=1,
        timeout=2,
        race=False,
        cache_dir=tmp_path / "cache",
    )
    result = install_loader.check_loader_support(
        fetcher, "neoforge", "1.21.1", ttl=0
    )
    assert result.status == "supported"


# --------------------------------------------------------------------------- #
# LoaderSupportCache
# --------------------------------------------------------------------------- #


class FakeFetcher:
    def __init__(self, payload: bytes, *, delay: float = 0.0):
        self.payload = payload
        self.delay = delay
        self.sources = (OFFICIAL,)
        self.timeout = 2.0
        self.retries = 1
        self.calls: list[tuple[str, float, bool]] = []
        self._lock = threading.Lock()

    def get_bytes_with_meta(
        self, url: str, *, label: str = "", ttl: float = 0.0, allow_stale: bool = False
    ) -> tuple[bytes, bool]:
        with self._lock:
            self.calls.append((url, ttl, allow_stale))
        if self.delay:
            time.sleep(self.delay)
        return self.payload, False

    def get_bytes(self, url: str, *, label: str = "", ttl: float = 0.0) -> bytes:
        return self.get_bytes_with_meta(url, label=label, ttl=ttl)[0]


def test_support_cache_peek_singleflight_force_refresh_invalidate():
    cache = LoaderSupportCache(ttl=3600)
    fetcher = FakeFetcher(b'[{"version":"1.21.4"}]', delay=0.15)
    assert cache.peek("auto", "fabric", "1.21.4") is None

    start = threading.Event()

    def task() -> LoaderSupportResult:
        start.wait()
        return cache.check("auto", fetcher, "fabric", "1.21.4")

    with ThreadPoolExecutor(max_workers=5) as pool:
        futures = [pool.submit(task) for _ in range(5)]
        start.set()
        results = [future.result(timeout=5) for future in futures]

    assert len(fetcher.calls) == 1, "并发同 key 只能发一次网络请求"
    assert all(result.status == "supported" for result in results)
    assert all(result.stale is False for result in results)

    hit = cache.peek("auto", "fabric", "1.21.4")
    assert hit is not None and hit.status == "supported"

    # 未过期直接走内存，不再请求
    again = cache.check("auto", fetcher, "fabric", "1.21.4")
    assert again.status == "supported"
    assert len(fetcher.calls) == 1

    # force_refresh 强制拉取（ttl=0 走网络）
    refreshed = cache.check(
        "auto", fetcher, "fabric", "1.21.4", force_refresh=True
    )
    assert refreshed.status == "supported"
    assert len(fetcher.calls) == 2
    assert fetcher.calls[-1][1] == 0.0

    # 另一个 source_mode 的缓存不受影响
    other = FakeFetcher(b'[{"version":"1.21.4"}]')
    assert cache.check("official", other, "fabric", "1.21.4").status == "supported"
    cache.invalidate("auto")
    assert cache.peek("auto", "fabric", "1.21.4") is None
    assert cache.peek("official", "fabric", "1.21.4") is not None
    cache.invalidate()
    assert cache.peek("official", "fabric", "1.21.4") is None


def test_support_cache_mirror_neoforge_single_version_peek():
    cache = LoaderSupportCache(ttl=3600)
    fetcher = FakeFetcher(b'[{"version":"21.1.0"}]')
    result = cache.check("mirror", fetcher, "neoforge", "1.21.1")
    assert result.status == "supported"
    peeked = cache.peek("mirror", "neoforge", "1.21.1")
    assert peeked is not None and peeked.status == "supported"


# --------------------------------------------------------------------------- #
# 明确不支持 vs 网络错误
# --------------------------------------------------------------------------- #


class SimpleFetcher:
    def __init__(self, handler, sources=(OFFICIAL,)):
        self.handler = handler
        self.sources = sources
        self.requested: list[str] = []

    def get_bytes(self, url: str, *, label: str = "", ttl: float = 0.0) -> bytes:
        self.requested.append(url)
        return self.handler(url)


def test_fabric_loader_versions_raises_unsupported_when_empty():
    fetcher = SimpleFetcher(lambda url: b"[]")
    with pytest.raises(LoaderUnsupportedError):
        install_loader.fabric_loader_versions(fetcher, "1.99")


def test_forge_versions_raises_unsupported_when_all_sources_empty():
    def handle(url: str) -> bytes:
        if "promotions_slim.json" in url:
            return b'{"promos": {}}'
        return b"<metadata><versioning><versions></versions></versioning></metadata>"

    fetcher = SimpleFetcher(handle, sources=(OFFICIAL,))
    with pytest.raises(LoaderUnsupportedError):
        install_loader.forge_versions(fetcher, "1.99")


def test_neoforge_versions_raises_unsupported_and_uses_fixed_api_url():
    def handle(url: str) -> bytes:
        return b'{"versions": ["21.1.0", "20.2.86"]}'

    fetcher = SimpleFetcher(handle, sources=(OFFICIAL,))
    with pytest.raises(LoaderUnsupportedError):
        install_loader.neoforge_versions(fetcher, "1.99")
    assert fetcher.requested == [install_loader.NEOFORGE_VERSIONS_API]
    assert "/releases/api/" not in fetcher.requested[0]


def test_neoforge_versions_network_errors_stay_loader_install_error():
    def handle(url: str) -> bytes:
        raise DownloadError("offline")

    fetcher = SimpleFetcher(handle, sources=(OFFICIAL,))
    with pytest.raises(LoaderInstallError) as excinfo:
        install_loader.neoforge_versions(fetcher, "1.21.1")
    assert not isinstance(excinfo.value, LoaderUnsupportedError)
