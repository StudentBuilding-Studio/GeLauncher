"""下载器：并行赛跑 + 源健康度缓存 + 下载源模式。"""

from __future__ import annotations

import email.message
import hashlib
import threading
import time
import urllib.error
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from pathlib import Path

from gelauncher.core import net
from gelauncher.core.net import BMCLAPI, OFFICIAL, Fetcher, Source, sources_for


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):  # noqa: N802
        server: "Server" = self.server  # type: ignore[assignment]
        path = self.path.split("?")[0]
        delay = server.delays.get(path, 0)
        if delay:
            time.sleep(delay)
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
        self.delays: dict[str, float] = {}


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


def _source(port: int, name: str, prefix: str) -> Source:
    base = f"http://127.0.0.1:{port}{prefix}"
    return Source(
        name=name,
        host_map=(
            ("piston-meta.mojang.com", base),
            ("meta.fabricmc.net", base),
        ),
    )


def test_racing_uses_the_fastest_source(server):
    server.routes["/slow/x.json"] = b"SLOW"
    server.routes["/fast/x.json"] = b"FAST"
    server.delays["/slow/x.json"] = 6.0
    slow = _source(server.server_address[1], "official", "/slow")
    fast = _source(server.server_address[1], "bmclapi", "/fast")

    fetcher = Fetcher(sources=(slow, fast), retries=1, timeout=20)
    start = time.time()
    data = fetcher.get_bytes("https://piston-meta.mojang.com/x.json")
    elapsed = time.time() - start
    assert data == b"FAST"
    assert elapsed < 3, f"应该靠镜像先回来，实际 {elapsed:.1f}s"


def test_health_cache_prefers_source_that_worked(server):
    server.routes["/a/x.json"] = b"A"
    server.routes["/b/x.json"] = b"B"
    a = _source(server.server_address[1], "official", "/a")
    b = _source(server.server_address[1], "bmclapi", "/b")

    fetcher = Fetcher(sources=(a, b), retries=1, timeout=5, race=False)
    # 关掉赛跑，验证顺序逻辑：配置里第一个源先用
    assert fetcher.get_bytes("https://piston-meta.mojang.com/x.json") == b"A"
    ordered = fetcher._ordered_sources("https://piston-meta.mojang.com/x.json")
    assert ordered[0].name == "official"

    fetcher2 = Fetcher(sources=(a, b), retries=1, timeout=5, race=False)
    fetcher2._note_failure(a, "https://piston-meta.mojang.com/x.json", OSError("boom"))
    ordered2 = fetcher2._ordered_sources("https://piston-meta.mojang.com/x.json")
    assert ordered2[0].name == "bmclapi", "失败的源要排到后面"


def test_sources_for_modes():
    assert sources_for("official") == (OFFICIAL,)
    assert sources_for("mirror") == (BMCLAPI,)
    assert sources_for("auto") == (OFFICIAL, BMCLAPI)
    # 乱值回落到 auto
    assert sources_for("nonsense") == (OFFICIAL, BMCLAPI)


def test_download_source_normalized(tmp_path):
    from gelauncher.config import Config

    config = Config.load(tmp_path / "missing.json")
    config.download_source = "weird"
    config._normalize()
    assert config.download_source == "auto"

    config.download_source = "mirror"
    config._normalize()
    assert config.download_source == "mirror"

def test_download_all_stops_when_cancelled(server):
    from gelauncher.core.cancel import Cancelled

    server.routes["/a.bin"] = b"x" * 1024
    source = _source(server.server_address[1], "official", "/")
    fetcher = Fetcher(sources=(source,), retries=1, timeout=5)
    job = net.DownloadJob(
        urls=[f"http://127.0.0.1:{server.server_address[1]}/a.bin"],
        destination=Path("unused"),
    )
    with pytest.raises(Cancelled):
        fetcher.download_all([job], should_stop=lambda: True)

def test_proxy_for_honors_env_and_no_proxy(monkeypatch):
    from gelauncher.core import net

    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:7890")
    monkeypatch.delenv("NO_PROXY", raising=False)
    proxy = net._proxy_for("https", "example.com")
    assert proxy is not None and proxy[:2] == ("127.0.0.1", 7890)

    monkeypatch.setenv("NO_PROXY", "example.com")
    assert net._proxy_for("https", "example.com") is None
    assert net._proxy_for("https", "localhost") is None


def test_bmclapi_rewrites_modrinth_cdn():
    assert (
        BMCLAPI.rewrite("https://cdn.modrinth.com/data/abc/mod.jar")
        == "https://mod.mcimirror.top/data/abc/mod.jar"
    )


def test_verify_sha512_pass_and_fail(tmp_path):
    path = tmp_path / "file.bin"
    data = b"verify-sha512-content"
    path.write_bytes(data)
    digest = hashlib.sha512(data).hexdigest()

    assert net.verify(path, None, len(data), digest) is True
    assert net.verify(path, None, None, digest.upper()) is True
    assert net.verify(path, None, None, "0" * 128) is False
    assert net.verify(path, None, len(data) + 1, digest) is False


def _http_error(code: int, retry_after: str | None) -> urllib.error.HTTPError:
    headers = email.message.Message()
    if retry_after is not None:
        headers["Retry-After"] = retry_after
    return urllib.error.HTTPError(
        "https://example.invalid/resource",
        code,
        "status",
        headers,
        None,
    )


def test_retry_delay_honors_429_retry_after_and_clamps():
    assert net._retry_delay(_http_error(429, "5"), 0) == 5.0
    assert net._retry_delay(_http_error(429, "0.1"), 2) == 0.5
    assert net._retry_delay(_http_error(429, "999"), 0) == 15.0
    # 没有 / 非法 Retry-After 时回落到指数退避，同样收到 15 秒上限
    assert net._retry_delay(_http_error(429, None), 0) == 2.0
    assert net._retry_delay(_http_error(429, "not-a-number"), 10) == 15.0
    # 非 429 维持原来的退避曲线
    assert net._retry_delay(_http_error(500, "5"), 0) == 0.5


def test_download_immediately_cancelled_when_should_stop_true(tmp_path):
    from gelauncher.core.cancel import Cancelled

    fetched: list[str] = []

    def fail_open(url, *args, **kwargs):
        fetched.append(url)
        raise AssertionError("should_stop=True 时不应该发请求")

    original_open = net._open
    net._open = fail_open
    try:
        fetcher = Fetcher(sources=(OFFICIAL,), retries=1, timeout=1)
        job = net.DownloadJob(
            urls=["https://example.invalid/should-not-download.bin"],
            destination=tmp_path / "should-not-download.bin",
        )
        with pytest.raises(Cancelled):
            fetcher.download(job, should_stop=lambda: True)
    finally:
        net._open = original_open
    assert fetched == []
    assert not (tmp_path / "should-not-download.bin").exists()


def test_download_all_deduplicates_same_destination(tmp_path):
    target = tmp_path / "shared.bin"
    calls: list[str] = []

    class CountingFetcher(Fetcher):
        def download(self, job, should_stop=None):
            calls.append(job.label)
            job.destination.parent.mkdir(parents=True, exist_ok=True)
            job.destination.write_bytes(b"ok")
            return net.DownloadReport(downloaded=1, bytes_written=2)

    fetcher = CountingFetcher(sources=(OFFICIAL,), threads=4)
    jobs = [
        net.DownloadJob(urls=["https://example.invalid/a"], destination=target, label="a"),
        net.DownloadJob(urls=["https://example.invalid/b"], destination=target, label="b"),
    ]
    report = fetcher.download_all(jobs)
    assert report.ok
    assert calls == ["a"]
