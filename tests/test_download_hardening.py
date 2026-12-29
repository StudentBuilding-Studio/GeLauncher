"""下载与原版列表可靠性加固：404 快速失败、URL 去重、gzip、TTL、stale 缓存。"""

from __future__ import annotations

import gzip
import json
import os
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from gelauncher.core import install_vanilla, net
from gelauncher.core.net import Fetcher, Source


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):  # noqa: N802
        server: "Server" = self.server  # type: ignore[assignment]
        path = self.path.split("?")[0]
        server.requests.append(path)
        server.accept_encodings.append(self.headers.get("Accept-Encoding", ""))
        data = server.routes.get(path)
        if data is None:
            self.send_response(404)
            self.end_headers()
            return
        if path in server.gzip_paths:
            data = gzip.compress(data)
            self.send_response(200)
            self.send_header("Content-Encoding", "gzip")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
        else:
            self.send_response(200)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
        self.wfile.write(data)


class Server(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self):
        super().__init__(("127.0.0.1", 0), Handler)
        self.routes: dict[str, bytes] = {}
        self.gzip_paths: set[str] = set()
        self.requests: list[str] = []
        self.accept_encodings: list[str] = []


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


def _source(
    server: Server,
    name: str = "official",
    host: str = "piston-meta.mojang.com",
    prefix: str = "",
) -> Source:
    return Source(
        name=name,
        host_map=((host, f"{_base(server)}{prefix}"),),
    )


def test_404_fails_fast_without_retry_or_sleep(server, tmp_path):
    url_base = "https://piston-meta.mojang.com"
    source = _source(server)
    fetcher = Fetcher(sources=(source,), retries=3, timeout=5, race=False)

    start = time.monotonic()
    with pytest.raises(net.DownloadError):
        fetcher.get_bytes(f"{url_base}/missing-meta.json")
    elapsed = time.monotonic() - start
    assert elapsed < 0.5
    assert server.requests == ["/missing-meta.json"]

    job = net.DownloadJob(
        urls=[f"{url_base}/missing-file.bin"],
        destination=tmp_path / "missing-file.bin",
    )
    start = time.monotonic()
    report = fetcher.download(job)
    elapsed = time.monotonic() - start
    assert not report.ok
    assert elapsed < 0.5
    assert server.requests == ["/missing-meta.json", "/missing-file.bin"]


def test_download_deduplicates_rewritten_urls(server, tmp_path):
    server.routes["/same.bin"] = b"SAME-BYTES"
    official = _source(server, name="official", host="example.invalid")
    mirror = _source(server, name="bmclapi", host="example.invalid")
    fetcher = Fetcher(sources=(official, mirror), retries=1, timeout=5)
    destination = tmp_path / "same.bin"
    report = fetcher.download(
        net.DownloadJob(
            urls=["https://example.invalid/same.bin"],
            destination=destination,
        )
    )
    assert report.ok
    assert destination.read_bytes() == b"SAME-BYTES"
    assert server.requests == ["/same.bin"]


def test_get_bytes_decompresses_gzip_metadata(server):
    payload = json.dumps({"hello": "gzip"}).encode("utf-8")
    server.routes["/meta.json"] = payload
    server.gzip_paths.add("/meta.json")
    fetcher = Fetcher(
        sources=(_source(server),), retries=1, timeout=5, race=False
    )
    data = fetcher.get_bytes("https://piston-meta.mojang.com/meta.json")
    assert data == payload
    assert "gzip" in server.accept_encodings[0].lower()


def test_dead_source_recovers_after_ttl(server):
    server.routes["/recover.json"] = b"OK"
    source = _source(server)
    url = "https://piston-meta.mojang.com/recover.json"
    host = Fetcher._host_of(url)
    key = (source.name, host)

    net._dead_set(key, "temporary failure")
    assert net._dead_get(key) == "temporary failure"
    with net._DEAD_LOCK:
        net._DEAD[key] = ("temporary failure", time.time() - net.DEAD_TTL - 1)
    assert net._dead_get(key) is None

    fetcher = Fetcher(sources=(source,), retries=1, timeout=5, race=True)
    assert fetcher.get_bytes(url) == b"OK"
    assert server.requests == ["/recover.json"]


def _manifest(version_id: str) -> bytes:
    return json.dumps(
        {
            "latest": {"release": version_id, "snapshot": version_id},
            "versions": [
                {
                    "id": version_id,
                    "type": "release",
                    "url": f"https://piston-meta.mojang.com/v/{version_id}.json",
                    "sha1": "0" * 40,
                    "releaseTime": "2026-01-01T00:00:00+00:00",
                }
            ],
        }
    ).encode("utf-8")


def test_fetch_manifest_fresh_cache_and_stale_fallback(server, tmp_path):
    path = "/mc/game/version_manifest_v2.json"
    server.routes[path] = _manifest("1.0.0")
    fetcher = Fetcher(
        sources=(_source(server),),
        retries=1,
        timeout=5,
        cache_dir=tmp_path / "cache",
    )
    first = install_vanilla.fetch_manifest(fetcher, ttl=600, allow_stale=True)
    assert first["versions"][0]["id"] == "1.0.0"
    assert server.requests.count(path) == 1

    server.routes[path] = _manifest("2.0.0")
    cached = install_vanilla.fetch_manifest(fetcher, ttl=600, allow_stale=True)
    assert cached["versions"][0]["id"] == "1.0.0"
    assert server.requests.count(path) == 1

    cache_path = fetcher._cache_path(install_vanilla.MANIFEST_URL)
    assert cache_path is not None and cache_path.is_file()
    old = time.time() - 10000
    os.utime(cache_path, (old, old))
    server.routes.pop(path)
    stale = install_vanilla.fetch_manifest(fetcher, ttl=60, allow_stale=True)
    assert stale["versions"][0]["id"] == "1.0.0"
    assert server.requests.count(path) == 2


def test_remote_versions_fresh_cache_and_stale_fallback(server, tmp_path):
    path = "/mc/game/version_manifest_v2.json"
    server.routes[path] = _manifest("1.0.0")
    fetcher = Fetcher(
        sources=(_source(server),),
        retries=1,
        timeout=5,
        cache_dir=tmp_path / "cache",
    )
    versions = install_vanilla.remote_versions(fetcher, ttl=600, allow_stale=True)
    assert [item.id for item in versions] == ["1.0.0"]
    assert server.requests.count(path) == 1

    server.routes[path] = _manifest("2.0.0")
    fresh = install_vanilla.remote_versions(fetcher, ttl=600, allow_stale=True)
    assert [item.id for item in fresh] == ["1.0.0"]
    assert server.requests.count(path) == 1

    cache_path = fetcher._cache_path(install_vanilla.MANIFEST_URL)
    assert cache_path is not None
    old = time.time() - 10000
    os.utime(cache_path, (old, old))
    server.routes.pop(path)
    stale = install_vanilla.remote_versions(fetcher, ttl=60, allow_stale=True)
    assert [item.id for item in stale] == ["1.0.0"]
    assert server.requests.count(path) == 2
