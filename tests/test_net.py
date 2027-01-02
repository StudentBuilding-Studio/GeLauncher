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
    monkeypatch.delenv("no_proxy", raising=False)
    monkeypatch.setattr(net, "_windows_proxy_override", lambda: "")
    net.set_proxy_mode("auto")
    proxy = net._proxy_for("https", "example.com")
    assert proxy is not None and proxy[:2] == ("127.0.0.1", 7890)

    monkeypatch.setenv("NO_PROXY", "example.com")
    assert net._proxy_for("https", "example.com") is None
    assert net._proxy_for("https", "localhost") is None
    net.set_proxy_mode("auto")


def test_sync_proxy_cache_clears_health_and_dead_on_change(monkeypatch):
    def settings():
        return {"https": ("proxy.example", 443, "Basic secret")}

    monkeypatch.setattr(net, "_proxy_settings", settings)
    monkeypatch.setattr(net, "_LAST_PROXY_FINGERPRINT", (("https", "old.example", 443),))
    monkeypatch.setattr(net, "_HEALTH", {("official", "host"): (True, time.time())})
    monkeypatch.setattr(net, "_DEAD", {("official", "host"): ("boom", time.time())})

    monkeypatch.setattr(net, "_env_proxy_configured", lambda: False)
    net.set_proxy_mode("auto")
    assert net._proxy_fingerprint() == (
        "auto",
        False,
        (("https", "proxy.example", 443),),
    )
    assert net._health_get(("official", "host")) is None
    assert ("official", "host") not in net._DEAD
    assert net._LAST_PROXY_FINGERPRINT == (
        "auto",
        False,
        (("https", "proxy.example", 443),),
    )
    net.reset_health_cache()


def test_windows_proxy_override_matching(monkeypatch):
    for key in (
        "HTTPS_PROXY",
        "https_proxy",
        "HTTP_PROXY",
        "http_proxy",
        "ALL_PROXY",
        "all_proxy",
        "NO_PROXY",
        "no_proxy",
    ):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(
        net,
        "_windows_proxy_override",
        lambda: "*.bangbang93.com;127.*;<local>;example.com;.corp.local",
    )
    assert net._no_proxy("bangbang93.com")
    assert net._no_proxy("BMCLAPI2.bangbang93.com.")
    assert not net._no_proxy("notbangbang93.com")
    assert net._no_proxy("127.0.0.1")
    assert net._no_proxy("127.10.20.30")
    assert net._no_proxy("intranet")
    assert not net._no_proxy("intranet.corp")
    assert net._no_proxy("example.com")
    assert net._no_proxy("a.example.com")
    assert not net._no_proxy("badexample.com")
    assert net._no_proxy("x.corp.local")
    assert not net._no_proxy("other.org")


def test_download_proxy_auto_direct_system(monkeypatch):
    for key in (
        "HTTP_PROXY",
        "http_proxy",
        "ALL_PROXY",
        "all_proxy",
        "NO_PROXY",
        "no_proxy",
    ):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:7890")
    monkeypatch.setattr(net, "_windows_proxy_override", lambda: "")

    net.set_proxy_mode("auto")
    try:
        domestic = net._proxy_for("https", "bmclapi2.bangbang93.com")
        assert domestic is None
        overseas = net._proxy_for("https", "piston-meta.mojang.com")
        assert overseas is not None and overseas[:2] == ("127.0.0.1", 7890)
        assert net._is_domestic_host("mod.mcimirror.top")
        assert net._is_domestic_host("cnb.cool")

        net.set_proxy_mode("direct")
        assert net.get_proxy_mode() == "direct"
        assert net._proxy_for("https", "piston-meta.mojang.com") is None
        # 下载强制直连不影响游戏 JVM 代理参数
        args, _warnings = net.jvm_proxy_arguments(check_loopback=False)
        assert "-Dhttps.proxyHost=127.0.0.1" in args
        assert "-Dhttps.proxyPort=7890" in args

        net.set_proxy_mode("system")
        assert net.get_proxy_mode() == "system"
        proxied = net._proxy_for("https", "bmclapi2.bangbang93.com")
        assert proxied is not None and proxied[:2] == ("127.0.0.1", 7890)
        monkeypatch.setenv("NO_PROXY", "bangbang93.com")
        assert net._proxy_for("https", "bmclapi2.bangbang93.com") is None
        assert net._proxy_for("https", "piston-meta.mojang.com") is not None

        net.set_proxy_mode("not-a-mode")
        assert net.get_proxy_mode() == "auto"
    finally:
        net.set_proxy_mode("auto")


def test_set_proxy_mode_clears_health_and_dead_cache(monkeypatch):
    monkeypatch.setattr(net, "_HEALTH", {("official", "host"): (True, time.time())})
    monkeypatch.setattr(net, "_DEAD", {("official", "host"): ("boom", time.time())})
    net.set_proxy_mode("auto")
    try:
        net.set_proxy_mode("direct")
        assert net.get_proxy_mode() == "direct"
        assert net._HEALTH == {}
        assert net._DEAD == {}
    finally:
        net.set_proxy_mode("auto")


def test_proxy_bypass_entries_from_windows_override(monkeypatch):
    for key in (
        "HTTPS_PROXY",
        "https_proxy",
        "HTTP_PROXY",
        "http_proxy",
        "ALL_PROXY",
        "all_proxy",
    ):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(
        net,
        "_windows_proxy_override",
        lambda: "*.example.com;.corp.local;<local>;bad host;localhost;[::1]",
    )
    entries = net._proxy_bypass_entries()
    assert "*.example.com" in entries
    assert "*.corp.local" in entries
    assert "<local>" not in entries
    assert "bad host" not in entries
    assert entries.count("localhost") == 1
    for required in ("localhost", "127.*", "[::1]"):
        assert required in entries


def test_proxy_bypass_entries_from_no_proxy(monkeypatch):
    monkeypatch.setenv("HTTP_PROXY", "http://proxy.example:8080")
    monkeypatch.setenv("NO_PROXY", ".local.domain, localhost, bad host")
    entries = net._proxy_bypass_entries()
    assert "*.local.domain" in entries
    assert "bad host" not in entries
    assert entries.count("localhost") == 1
    assert "127.*" in entries and "[::1]" in entries


def test_jvm_proxy_arguments_http_https(monkeypatch):
    monkeypatch.setattr(
        net,
        "_proxy_settings",
        lambda: {
            "http": ("proxy.example", 8080, ""),
            "https": ("proxy.example", 8443, ""),
        },
    )
    monkeypatch.setattr(
        net, "_proxy_bypass_entries", lambda: ["localhost", "127.*", "[::1]", "*.corp"]
    )
    args, warnings = net.jvm_proxy_arguments(check_loopback=False)
    assert args == [
        "-Dhttp.proxyHost=proxy.example",
        "-Dhttp.proxyPort=8080",
        "-Dhttps.proxyHost=proxy.example",
        "-Dhttps.proxyPort=8443",
        "-Dhttp.nonProxyHosts=localhost|127.*|[::1]|*.corp",
    ]
    assert warnings == []


def test_jvm_proxy_arguments_skips_auth_without_leaking(monkeypatch):
    monkeypatch.setattr(
        net,
        "_proxy_settings",
        lambda: {
            "http": ("proxy.example", 8080, "Basic dXNlcjpzZWNyZXQ="),
            "https": ("proxy.example", 8443, ""),
        },
    )
    monkeypatch.setattr(net, "_proxy_bypass_entries", lambda: ["localhost"])
    args, warnings = net.jvm_proxy_arguments(check_loopback=False)
    assert not any("http.proxyHost" in item for item in args)
    assert "-Dhttps.proxyHost=proxy.example" in args
    joined = " ".join(args + warnings)
    assert "Basic" not in joined
    assert "dXNlcjpzZWNyZXQ=" not in joined
    assert any("认证" in warning for warning in warnings)


def test_jvm_proxy_arguments_skips_dead_loopback_once(monkeypatch):
    calls = []

    def fail_connect(address, timeout=None):
        calls.append(address)
        raise OSError("connection refused")

    monkeypatch.setattr(net, "_proxy_settings", lambda: {
        "http": ("127.0.0.1", 7890, ""),
        "https": ("127.0.0.1", 7890, ""),
    })
    monkeypatch.setattr(net.socket, "create_connection", fail_connect)
    args, warnings = net.jvm_proxy_arguments()
    assert args == []
    assert calls == [("127.0.0.1", 7890)]
    assert warnings == ["本地代理 127.0.0.1:7890 未响应，已改用直连"]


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


class RangeHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def _record(self, method):
        server: "RangeServer" = self.server  # type: ignore[assignment]
        with server.lock:
            server.requests.append(
                (method, self.path.split("?")[0], self.headers.get("Range"))
            )
            if method == "HEAD":
                server.head_count += 1

    def do_HEAD(self):  # noqa: N802
        self._record("HEAD")
        server: "RangeServer" = self.server  # type: ignore[assignment]
        path = self.path.split("?")[0]
        data = server.routes.get(path)
        if data is None:
            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        self.send_response(200)
        self.send_header("Content-Length", str(len(data)))
        if not server.no_range and path not in server.no_range_paths:
            self.send_header("Accept-Ranges", "bytes")
        self.end_headers()

    def do_GET(self):  # noqa: N802
        self._record("GET")
        server: "RangeServer" = self.server  # type: ignore[assignment]
        path = self.path.split("?")[0]
        data = server.routes.get(path)
        if data is None:
            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        with server.lock:
            server.active_gets += 1
            server.max_active_gets = max(server.max_active_gets, server.active_gets)
        try:
            range_header = self.headers.get("Range")
            first_delay = 0.0
            if range_header and server.first_range_delays:
                with server.lock:
                    first_delay = server.first_range_delays.pop(
                        range_header, 0.0
                    )
            if server.delay:
                time.sleep(server.delay)
            if first_delay:
                time.sleep(first_delay)
            supports_range = (
                range_header
                and not server.no_range
                and path not in server.no_range_paths
                and not server.force_200
            )
            if supports_range:
                raw = range_header.replace("bytes=", "", 1)
                start_text, end_text = raw.split("-", 1)
                start = int(start_text)
                end = int(end_text)
                if start < 0 or end >= len(data) or start > end:
                    self.send_response(416)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                chunk = data[start : end + 1]
                self.send_response(206)
                self.send_header(
                    "Content-Range", f"bytes {start}-{end}/{len(data)}"
                )
                self.send_header("Content-Length", str(len(chunk)))
                self.end_headers()
                self.wfile.write(chunk)
            else:
                self.send_response(200)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
        finally:
            with server.lock:
                server.active_gets -= 1


class RangeServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self):
        super().__init__(("127.0.0.1", 0), RangeHandler)
        self.routes: dict[str, bytes] = {}
        self.no_range = False
        self.no_range_paths: set[str] = set()
        self.force_200 = False
        self.delay = 0.0
        self.requests: list[tuple[str, str, str | None]] = []
        self.head_count = 0
        self.active_gets = 0
        self.max_active_gets = 0
        self.lock = threading.Lock()
        self.first_range_delays: dict[str, float] = {}


@pytest.fixture
def range_server():
    srv = RangeServer()
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    net.reset_health_cache()
    try:
        yield srv
    finally:
        srv.shutdown()
        srv.server_close()
        net.reset_health_cache()


def _range_source(server: RangeServer) -> Source:
    return Source(
        name="range",
        host_map=(
            ("range.example", f"http://127.0.0.1:{server.server_address[1]}"),
        ),
    )


def _range_payload(size: int = 5 * 1024 * 1024) -> bytes:
    pattern = b"0123456789abcdef"
    return pattern * (size // len(pattern))


def test_split_download_uses_range_requests_and_progress(range_server, tmp_path):
    data = _range_payload()
    digest = hashlib.sha1(data).hexdigest()
    range_server.routes["/big.bin"] = data
    range_server.delay = 0.05
    source = _range_source(range_server)
    fetcher = Fetcher(
        sources=(source,), retries=2, timeout=10, threads=8, race=False
    )
    progress_calls = []
    fetcher.progress = lambda written, total, label: progress_calls.append(
        (written, total, label)
    )
    destination = tmp_path / "big.bin"
    job = net.DownloadJob(
        urls=["https://range.example/big.bin"],
        destination=destination,
        sha1=digest,
        size=len(data),
        label="big.bin",
    )
    report = fetcher.download(job)
    assert report.ok, report.failures
    assert destination.read_bytes() == data
    assert not list(tmp_path.glob("*.part"))
    assert range_server.head_count >= 1
    range_gets = [
        item
        for item in range_server.requests
        if item[0] == "GET" and item[2] and item[2].startswith("bytes=")
    ]
    assert len(range_gets) >= 2
    assert range_server.max_active_gets >= 2
    assert progress_calls
    assert progress_calls[-1][0] == len(data)
    assert progress_calls[-1][1] == len(data)
    assert progress_calls[-1][2] == "big.bin"


def test_split_falls_back_when_head_has_no_accept_ranges(range_server, tmp_path):
    data = _range_payload()
    range_server.routes["/norange.bin"] = data
    range_server.no_range = True
    source = _range_source(range_server)
    fetcher = Fetcher(
        sources=(source,), retries=1, timeout=10, threads=8, race=False
    )
    destination = tmp_path / "norange.bin"
    report = fetcher.download(
        net.DownloadJob(
            urls=["https://range.example/norange.bin"],
            destination=destination,
            sha1=hashlib.sha1(data).hexdigest(),
            size=len(data),
        )
    )
    assert report.ok, report.failures
    assert destination.read_bytes() == data
    assert range_server.head_count == 1
    assert not any(item[2] for item in range_server.requests if item[0] == "GET")


def test_split_falls_back_when_get_returns_200(range_server, tmp_path):
    data = _range_payload()
    range_server.routes["/force200.bin"] = data
    range_server.force_200 = True
    source = _range_source(range_server)
    fetcher = Fetcher(
        sources=(source,), retries=1, timeout=10, threads=8, race=False
    )
    destination = tmp_path / "force200.bin"
    report = fetcher.download(
        net.DownloadJob(
            urls=["https://range.example/force200.bin"],
            destination=destination,
            sha1=hashlib.sha1(data).hexdigest(),
            size=len(data),
        )
    )
    assert report.ok, report.failures
    assert destination.read_bytes() == data
    get_requests = [item for item in range_server.requests if item[0] == "GET"]
    assert any(item[2] and item[2].startswith("bytes=") for item in get_requests)
    assert get_requests[-1][2] is None


def test_split_disabled_sends_no_head_or_range(range_server, tmp_path):
    data = _range_payload()
    range_server.routes["/single.bin"] = data
    source = _range_source(range_server)
    fetcher = Fetcher(
        sources=(source,),
        retries=1,
        timeout=10,
        threads=8,
        race=False,
        split_download=False,
    )
    destination = tmp_path / "single.bin"
    report = fetcher.download(
        net.DownloadJob(
            urls=["https://range.example/single.bin"],
            destination=destination,
            sha1=hashlib.sha1(data).hexdigest(),
            size=len(data),
        )
    )
    assert report.ok, report.failures
    assert destination.read_bytes() == data
    assert range_server.head_count == 0
    gets = [item for item in range_server.requests if item[0] == "GET"]
    assert len(gets) == 1
    assert gets[0][2] is None


def test_download_all_sorts_by_size_and_disables_nested_race(tmp_path):
    calls = []

    class BulkFetcher(Fetcher):
        def download(
            self,
            job,
            should_stop=None,
            *,
            _allow_race=True,
            _extra_budget=None,
            _max_split_parts=None,
        ):
            calls.append(
                (job.label, _allow_race, _extra_budget is not None, _max_split_parts)
            )
            job.destination.parent.mkdir(parents=True, exist_ok=True)
            job.destination.write_bytes(b"ok")
            return net.DownloadReport(downloaded=1)

    fetcher = BulkFetcher(sources=(OFFICIAL,), threads=1)
    jobs = [
        net.DownloadJob(
            urls=["https://example.invalid/a"],
            destination=tmp_path / "a.bin",
            size=10,
            label="a",
        ),
        net.DownloadJob(
            urls=["https://example.invalid/b"],
            destination=tmp_path / "b.bin",
            size=None,
            label="b",
        ),
        net.DownloadJob(
            urls=["https://example.invalid/c"],
            destination=tmp_path / "c.bin",
            size=100,
            label="c",
        ),
        net.DownloadJob(
            urls=["https://example.invalid/d"],
            destination=tmp_path / "d.bin",
            size=50,
            label="d",
        ),
    ]
    report = fetcher.download_all(jobs)
    assert report.ok
    assert [item[0] for item in calls] == ["c", "d", "a", "b"]
    assert all(item[1] is False for item in calls)
    assert all(item[2] is True for item in calls)
    assert all(item[3] == 2 for item in calls)


def test_download_all_multiple_large_files_with_budget_no_deadlock(
    range_server, tmp_path
):
    data = _range_payload(2 * 1024 * 1024)
    digest = hashlib.sha1(data).hexdigest()
    range_server.routes["/one.bin"] = data
    range_server.routes["/two.bin"] = data
    source = _range_source(range_server)
    fetcher = Fetcher(
        sources=(source,),
        retries=1,
        timeout=10,
        threads=2,
        race=True,
        split_threshold=512 * 1024,
    )
    jobs = [
        net.DownloadJob(
            urls=["https://range.example/one.bin"],
            destination=tmp_path / "one.bin",
            sha1=digest,
            size=len(data),
            label="one",
        ),
        net.DownloadJob(
            urls=["https://range.example/two.bin"],
            destination=tmp_path / "two.bin",
            sha1=digest,
            size=len(data),
            label="two",
        ),
    ]
    report = fetcher.download_all(jobs)
    assert report.ok, report.failures
    assert (tmp_path / "one.bin").read_bytes() == data
    assert (tmp_path / "two.bin").read_bytes() == data


def test_split_dynamic_chunks_more_requests_than_workers(range_server, tmp_path):
    data = _range_payload(9 * 1024 * 1024)
    digest = hashlib.sha1(data).hexdigest()
    range_server.routes["/dynamic.bin"] = data
    source = _range_source(range_server)
    fetcher = Fetcher(
        sources=(source,), retries=1, timeout=10, threads=2, race=False
    )
    destination = tmp_path / "dynamic.bin"
    report = fetcher.download(
        net.DownloadJob(
            urls=["https://range.example/dynamic.bin"],
            destination=destination,
            sha1=digest,
            size=len(data),
            label="dynamic.bin",
        )
    )
    assert report.ok, report.failures
    assert destination.read_bytes() == data
    assert hashlib.sha1(destination.read_bytes()).hexdigest() == digest
    range_gets = [
        item
        for item in range_server.requests
        if item[0] == "GET" and item[2] and item[2].startswith("bytes=")
    ]
    assert len(range_gets) > 2
    assert len(range_gets) == 5


def test_split_hedges_tail_slow_chunk(range_server, tmp_path, monkeypatch):
    data = _range_payload(6 * 1024 * 1024)
    digest = hashlib.sha1(data).hexdigest()
    range_server.routes["/hedge.bin"] = data
    slow_range = f"bytes=0-{net.SPLIT_CHUNK_BYTES - 1}"
    range_server.first_range_delays[slow_range] = 0.6
    monkeypatch.setattr(net, "SPLIT_HEDGE_DELAY", 0.05)
    source = _range_source(range_server)
    fetcher = Fetcher(
        sources=(source,), retries=1, timeout=10, threads=2, race=False
    )
    destination = tmp_path / "hedge.bin"
    start = time.monotonic()
    report = fetcher.download(
        net.DownloadJob(
            urls=["https://range.example/hedge.bin"],
            destination=destination,
            sha1=digest,
            size=len(data),
            label="hedge.bin",
        )
    )
    elapsed = time.monotonic() - start
    assert report.ok, report.failures
    assert elapsed < 0.45, f"对冲应显著快于慢请求 0.6s，实际 {elapsed:.2f}s"
    assert destination.read_bytes() == data
    slow_gets = [
        item
        for item in range_server.requests
        if item[0] == "GET" and item[2] == slow_range
    ]
    assert len(slow_gets) == 2


def test_download_racing_falls_back_to_retry_on_transient_reset(
    tmp_path, monkeypatch
):
    data = b"payload-after-reset"
    calls: list[str] = []
    lock = threading.Lock()

    def flaky_stream(self, url, part, job, source, should_stop=None, **kwargs):
        with lock:
            index = len(calls)
            calls.append(url)
        if index < 2:
            raise ConnectionResetError("10054")
        part.write_bytes(data)
        return len(data)

    monkeypatch.setattr(Fetcher, "_stream_to", flaky_stream)
    net.reset_health_cache()
    source_a = Source(
        name="official", host_map=(("example.invalid", "https://a.example"),)
    )
    source_b = Source(
        name="bmclapi", host_map=(("example.invalid", "https://b.example"),)
    )
    fetcher = Fetcher(
        sources=(source_a, source_b), retries=2, timeout=5, race=True
    )
    destination = tmp_path / "resilient.bin"
    report = fetcher.download(
        net.DownloadJob(
            urls=["https://example.invalid/file.bin"],
            destination=destination,
            sha1=hashlib.sha1(data).hexdigest(),
            size=len(data),
            label="file.bin",
        )
    )
    net.reset_health_cache()
    assert report.ok
    assert destination.read_bytes() == data
    assert len(calls) >= 3


def test_racing_hard_404_fails_fast_without_sequential_retry(
    range_server, tmp_path
):
    base = f"http://127.0.0.1:{range_server.server_address[1]}"
    source_a = Source(
        name="official", host_map=(("race.example", base + "/a"),)
    )
    source_b = Source(
        name="bmclapi", host_map=(("race.example", base + "/b"),)
    )
    fetcher = Fetcher(sources=(source_a, source_b), retries=3, timeout=5)
    destination = tmp_path / "missing.bin"
    start = time.monotonic()
    report = fetcher.download(
        net.DownloadJob(
            urls=["https://race.example/missing.bin"],
            destination=destination,
        )
    )
    elapsed = time.monotonic() - start
    assert not report.ok
    assert elapsed < 0.5
    gets = [item for item in range_server.requests if item[0] == "GET"]
    assert len(gets) == 2
    assert not destination.exists()
