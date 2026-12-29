"""下载器：重试、多源切换、sha1 校验、先写 .part 再改名。

设计约束（方案 §7「下载完整性」+ 实测到的镜像抽风）：
- 源不能按"整站可用/不可用"判断，必须**按文件**降级：同一个文件先试官方，
  失败再试镜像；
- 下完必须校验 sha1，校验不过就当失败重下，绝不把半个文件留在正式路径上；
- 所有下载都先写 ``<name>.part``，成功后再 ``os.replace``；
- 镜像的 TLS 链偶尔是坏的（实测 bmclapi 会 CERTIFICATE_VERIFY_FAILED），
  对**镜像**允许降级成"不校验证书 + sha1 兜底"，官方源永远校验证书。
"""

from __future__ import annotations

import concurrent.futures
import gzip
import hashlib
import http.client
import io
import os
import shutil
import socket
import ssl
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Iterable, Sequence

USER_AGENT = "gelauncher/0.1 (+https://example.invalid)"
#: 单个文件下载硬上限，防止恶意镜像/损坏 manifest 写满磁盘
MAX_DOWNLOAD_BYTES = 4 * 1024 * 1024 * 1024

CHUNK = 64 * 1024


from .cancel import Cancelled


class DownloadError(RuntimeError):
    """所有源都试过了还是下不下来。"""


class _Cancelled(Exception):
    """并行赛跑里被别的源抢先了，主动放弃。"""


@dataclass(frozen=True)
class Source:
    """一个下载源：名字 + 把官方 URL 改写成这个源 URL 的规则。"""

    name: str
    host_map: tuple[tuple[str, str], ...] = ()
    allow_insecure_tls: bool = False

    def rewrite(self, url: str) -> str:
        for original, replacement in self.host_map:
            prefix = "https://" + original
            if url.startswith(prefix):
                return replacement.rstrip("/") + url[len(prefix) :]
        return url


#: 官方源：什么都不改
OFFICIAL = Source(name="official")
#: BMCLAPI：路径基本同构，libraries / assets 走它自己的前缀
BMCLAPI = Source(
    name="bmclapi",
    host_map=(
        ("piston-meta.mojang.com", "https://bmclapi2.bangbang93.com"),
        ("launchermeta.mojang.com", "https://bmclapi2.bangbang93.com"),
        ("launcher.mojang.com", "https://bmclapi2.bangbang93.com"),
        ("piston-data.mojang.com", "https://bmclapi2.bangbang93.com"),
        ("libraries.minecraft.net", "https://bmclapi2.bangbang93.com/maven"),
        ("resources.download.minecraft.net", "https://bmclapi2.bangbang93.com/assets"),
        # Fabric 的 meta 在镜像上是另一个前缀（实测可用）
        ("meta.fabricmc.net", "https://bmclapi2.bangbang93.com/fabric-meta"),
        # 两个加载器的 Maven 仓库：镜像里有同一套坐标（实测 fabric-loader 1.14MB/s）
        ("maven.fabricmc.net", "https://bmclapi2.bangbang93.com/maven"),
        ("maven.minecraftforge.net", "https://bmclapi2.bangbang93.com/maven"),
        # NeoForge：镜像保留了官方的 /releases 段（实测 /maven/org/... 会卡住，
        # /maven/releases/org/... 才是 200），所以这里只换 host、不动路径
        ("maven.neoforged.net", "https://bmclapi2.bangbang93.com/maven"),
        # Modrinth CDN（整合包/资源下载）
        ("cdn.modrinth.com", "https://mod.mcimirror.top"),
    ),
    allow_insecure_tls=True,
)

DEFAULT_SOURCES: tuple[Source, ...] = (OFFICIAL, BMCLAPI)
MIRROR_FIRST_SOURCES: tuple[Source, ...] = (BMCLAPI, OFFICIAL)

#: 设置界面里的"下载源"三选项
SOURCE_MODES = ("auto", "official", "mirror")
SOURCE_MODE_LABELS = {
    "auto": "自动（官方优先，慢/不通时自动换镜像，小请求并行赛跑）",
    "official": "仅官方（Mojang）",
    "mirror": "仅镜像（BMCLAPI）",
}


def sources_for(mode: str) -> tuple[Source, ...]:
    mode = (mode or "auto").strip().lower()
    if mode == "official":
        return (OFFICIAL,)
    if mode == "mirror":
        return (BMCLAPI,)
    return DEFAULT_SOURCES


def for_bulk_assets(fetcher: "Fetcher") -> "Fetcher":
    """下载几千个资源小文件时用的下载器：镜像优先、关掉赛跑。

    资源文件每个只有几 KB，赛跑意味着每个文件都多一条连接；
    BMCLAPI 在这种高频并发下会握手超时。镜像优先 + keep-alive 才能跑满。
    用户显式选了"仅官方"时保持原样。
    """
    from dataclasses import replace as _replace

    if len(fetcher.sources) <= 1:
        return _replace(fetcher, race=False)
    # 约定：镜像排在官方后面；资源文件优先走镜像
    return _replace(fetcher, sources=tuple(reversed(fetcher.sources)), race=False)


@dataclass
class DownloadJob:
    """一个待下载文件。``urls`` 已经按源的优先级排好序。"""

    urls: Sequence[str]
    destination: Path
    sha1: str | None = None
    size: int | None = None
    label: str = ""
    sha512: str | None = None

    def describe(self) -> str:
        return self.label or self.destination.name


@dataclass
class DownloadReport:
    downloaded: int = 0
    skipped: int = 0
    bytes_written: int = 0
    failures: list[tuple[str, str]] = field(default_factory=list)

    def merge(self, other: "DownloadReport") -> None:
        self.downloaded += other.downloaded
        self.skipped += other.skipped
        self.bytes_written += other.bytes_written
        self.failures.extend(other.failures)

    @property
    def ok(self) -> bool:
        return not self.failures


def sha1_of(path: Path) -> str:
    digest = hashlib.sha1()
    with Path(path).open("rb") as handle:
        for block in iter(lambda: handle.read(CHUNK * 8), b""):
            digest.update(block)
    return digest.hexdigest()


def sha512_of(path: Path) -> str:
    digest = hashlib.sha512()
    with Path(path).open("rb") as handle:
        for block in iter(lambda: handle.read(CHUNK * 8), b""):
            digest.update(block)
    return digest.hexdigest()


def verify(
    path: Path,
    sha1: str | None,
    size: int | None = None,
    sha512: str | None = None,
) -> bool:
    path = Path(path)
    if not path.is_file():
        return False
    if size is not None and path.stat().st_size != size:
        return False
    if sha512 is not None and sha512_of(path).lower() != sha512.lower():
        return False
    if sha1 is not None and sha1_of(path).lower() != sha1.lower():
        return False
    return True


def _ssl_context(insecure: bool) -> ssl.SSLContext:
    if insecure:
        context = ssl.create_default_context()
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE
        return context
    return ssl.create_default_context()


_SSL_SECURE = _ssl_context(False)
_SSL_INSECURE = _ssl_context(True)

#: 每个线程一套 keep-alive 连接（和 HMCL 的 HTTP 客户端一样复用 TLS）
_CONN_LOCAL = threading.local()


class _KeepAliveResponse:
    """把 http.client 的响应包一层，让调用方可以照旧 ``with _open(...) as r``。"""

    def __init__(self, connection: http.client.HTTPConnection, response: http.client.HTTPResponse):
        self._connection = connection
        self._response = response
        self.status = response.status
        self.headers = response.headers

    def read(self, amount: int | None = None):
        try:
            return self._response.read(amount)
        except (http.client.HTTPException, OSError):
            _drop_connection(self._connection)
            raise

    def abort(self) -> None:
        """强制打断阻塞中的读取并丢弃连接（取消或赛跑落败时调用）。"""
        sock = getattr(self._connection, "sock", None)
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass
        _drop_connection(self._connection)

    def close(self) -> None:
        try:
            # 没读完的 body 不排空的话，这条连接不能复用
            if not self._response.isclosed():
                self._response.read()
        except (http.client.HTTPException, OSError):
            _drop_connection(self._connection)

    def __enter__(self) -> "_KeepAliveResponse":
        return self

    def __exit__(self, exc_type, _exc_val, _exc_tb) -> None:
        if exc_type is not None:
            self.abort()
            return
        self.close()


def _connections() -> dict[tuple, http.client.HTTPConnection]:
    pool = getattr(_CONN_LOCAL, "pool", None)
    if pool is None:
        pool = {}
        _CONN_LOCAL.pool = pool
    return pool


def _drop_connection(connection: http.client.HTTPConnection) -> None:
    pool = _connections()
    for key, value in list(pool.items()):
        if value is connection:
            pool.pop(key, None)
            break
    try:
        connection.close()
    except Exception:  # noqa: BLE001
        pass


def _parse_proxy(value: str) -> tuple[str, int, str] | None:
    value = (value or "").strip()
    if not value:
        return None
    if "://" not in value:
        value = "http://" + value
    parts = urllib.parse.urlsplit(value)
    if parts.scheme.lower() not in ("http", "https") or not parts.hostname:
        return None
    port = parts.port or (443 if parts.scheme.lower() == "https" else 80)
    auth = ""
    if parts.username:
        import base64

        token = f"{urllib.parse.unquote(parts.username)}:{urllib.parse.unquote(parts.password or '')}"
        auth = "Basic " + base64.b64encode(token.encode()).decode()
    return parts.hostname, port, auth


def _no_proxy(host: str) -> bool:
    host = (host or "").lower()
    if host in ("localhost", "127.0.0.1", "::1"):
        return True
    raw = os.environ.get("NO_PROXY") or os.environ.get("no_proxy") or ""
    for item in raw.split(","):
        item = item.strip().lower().lstrip(".")
        if not item:
            continue
        if item == "*":
            return True
        if host == item or host.endswith("." + item):
            return True
    return False


def _proxy_settings() -> dict[str, tuple[str, int, str]]:
    result: dict[str, tuple[str, int, str]] = {}
    for key, scheme in (
        ("HTTPS_PROXY", "https"),
        ("https_proxy", "https"),
        ("HTTP_PROXY", "http"),
        ("http_proxy", "http"),
        ("ALL_PROXY", "all"),
        ("all_proxy", "all"),
    ):
        if scheme in result:
            continue
        parsed = _parse_proxy(os.environ.get(key, ""))
        if parsed:
            result[scheme] = parsed
    if result:
        return result
    if sys.platform == "win32":
        try:
            import winreg

            with winreg.OpenKey(
                winreg.HKEY_CURRENT_USER,
                r"Software\Microsoft\Windows\CurrentVersion\Internet Settings",
            ) as key:
                enabled = winreg.QueryValueEx(key, "ProxyEnable")[0]
                if enabled:
                    server = str(winreg.QueryValueEx(key, "ProxyServer")[0])
                    for chunk in server.split(";"):
                        if "=" in chunk:
                            name, value = chunk.split("=", 1)
                            parsed = _parse_proxy(value)
                            if parsed:
                                result[name.strip().lower()] = parsed
                        else:
                            parsed = _parse_proxy(chunk)
                            if parsed:
                                result["all"] = parsed
        except OSError:
            pass
    return result


def _proxy_for(scheme: str, host: str) -> tuple[str, int, str] | None:
    if sys.platform != "win32" and not (
        os.environ.get("HTTPS_PROXY") or os.environ.get("HTTP_PROXY") or os.environ.get("ALL_PROXY")
    ):
        return None
    if _no_proxy(host):
        return None
    settings = _proxy_settings()
    return settings.get(scheme) or settings.get("all")


def _connection(
    scheme: str,
    host: str,
    port: int,
    timeout: float,
    insecure: bool,
    proxy: tuple[str, int, str] | None = None,
) -> http.client.HTTPConnection:
    key = (scheme, host, port, insecure, proxy)
    pool = _connections()
    connection = pool.get(key)
    if connection is not None and connection.sock is None:
        # 服务端已经关了（Connection: close），重新建一条
        pool.pop(key, None)
        connection = None
    if connection is None:
        if proxy is not None:
            proxy_host, proxy_port, auth = proxy
            if scheme == "https":
                connection = http.client.HTTPSConnection(
                    proxy_host,
                    proxy_port,
                    timeout=timeout,
                    context=_SSL_INSECURE if insecure else _SSL_SECURE,
                )
                headers = {"Proxy-Authorization": auth} if auth else None
                connection.set_tunnel(host, port, headers=headers)
            else:
                connection = http.client.HTTPConnection(
                    proxy_host, proxy_port, timeout=timeout
                )
        elif scheme == "https":
            connection = http.client.HTTPSConnection(
                host, port, timeout=timeout, context=_SSL_INSECURE if insecure else _SSL_SECURE
            )
        else:
            connection = http.client.HTTPConnection(host, port, timeout=timeout)
        pool[key] = connection
    else:
        connection.timeout = timeout
    return connection


def open_request(
    url: str,
    *,
    method: str = "GET",
    body: bytes | None = None,
    headers: dict[str, str] | None = None,
    timeout: float = 20.0,
    insecure: bool = False,
    accept_gzip: bool = False,
):
    """发一个 HTTP 请求，尽量复用已有连接（每个线程、每台主机一条）。

    处理重定向与 >=400 状态（抛 ``HTTPError``），供上层复用代理和连接池。
    """
    current = url
    request_method = method.upper()
    request_body = body
    base_headers: dict[str, str] = {"User-Agent": USER_AGENT, "Accept": "*/*"}
    if accept_gzip:
        base_headers["Accept-Encoding"] = "gzip"
    if headers:
        base_headers.update(headers)
    connection: http.client.HTTPConnection | None = None
    for _ in range(6):
        parts = urllib.parse.urlsplit(current)
        scheme = parts.scheme.lower()
        host = parts.hostname or ""
        port = parts.port or (443 if scheme == "https" else 80)
        proxy = _proxy_for(scheme, host)
        connection = _connection(scheme, host, port, timeout, insecure, proxy)
        path = parts.path or "/"
        if parts.query:
            path += "?" + parts.query
        request_headers = dict(base_headers)
        if proxy is not None:
            if proxy[2]:
                request_headers["Proxy-Authorization"] = proxy[2]
            if scheme != "https":
                # 普通 HTTP 代理要求请求行是绝对地址
                path = f"http://{host}:{port}{path}"
        reused = connection.sock is not None
        try:
            connection.request(request_method, path, body=request_body, headers=request_headers)
            response = connection.getresponse()
        except (
            http.client.RemoteDisconnected,
            http.client.BadStatusLine,
            ConnectionResetError,
            BrokenPipeError,
        ):
            _drop_connection(connection)
            if reused and request_method in ("GET", "HEAD"):
                connection = _connection(scheme, host, port, timeout, insecure, proxy)
                try:
                    connection.request(
                        request_method, path, body=request_body, headers=request_headers
                    )
                    response = connection.getresponse()
                except Exception:
                    _drop_connection(connection)
                    raise
            else:
                raise
        except Exception:
            _drop_connection(connection)
            raise

        if response.status in (301, 302, 303, 307, 308):
            location = response.getheader("Location")
            try:
                response.read()
            except (http.client.HTTPException, OSError):
                _drop_connection(connection)
            if not location:
                return _KeepAliveResponse(connection, response)
            current = urllib.parse.urljoin(current, location)
            if response.status == 303 or (
                response.status in (301, 302) and request_method not in ("GET", "HEAD")
            ):
                request_method = "GET"
                request_body = None
                base_headers.pop("Content-Type", None)
                base_headers.pop("Content-Length", None)
            continue

        if response.status >= 400:
            try:
                error_body = response.read()
            except (http.client.HTTPException, OSError):
                error_body = b""
                _drop_connection(connection)
            raise urllib.error.HTTPError(
                current, response.status, response.reason, response.headers, io.BytesIO(error_body)
            )

        return _KeepAliveResponse(connection, response)

    if connection is not None:
        _drop_connection(connection)
    raise DownloadError(f"重定向次数过多：{url}")


def _open(url: str, timeout: float, insecure: bool, *, accept_gzip: bool = False):
    """GET 一个 URL，尽量复用已有连接（每个线程、每台主机一条）。"""
    if accept_gzip:
        return open_request(
            url, timeout=timeout, insecure=insecure, accept_gzip=True
        )
    return open_request(url, timeout=timeout, insecure=insecure)


def _is_cert_error(exc: BaseException) -> bool:
    reason = getattr(exc, "reason", exc)
    text = str(reason).lower()
    return isinstance(reason, ssl.SSLError) or "certificate" in text


ProgressCallback = Callable[[int, int, str], None]


def _retry_delay(exc: BaseException, attempt: int) -> float:
    """计算重试前要等待的秒数；HTTP 429 优先尊重 Retry-After。"""
    if isinstance(exc, urllib.error.HTTPError) and exc.code == 429:
        raw = exc.headers.get("Retry-After") if exc.headers is not None else None
        delay: float | None = None
        if raw is not None:
            try:
                parsed = float(str(raw).strip())
            except (TypeError, ValueError):
                parsed = None
            if parsed is not None and parsed > 0:
                delay = min(max(parsed, 0.5), 15.0)
        if delay is None:
            delay = min(2.0 * (2**attempt), 15.0)
        return delay
    return min(2**attempt * 0.5, 4)


def _is_transport_error(exc: BaseException) -> bool:
    """连接层失败（超时 / TLS / 断连）——说明这条源在这台主机上压根不通。

    注意排除 HTTPError：404/500 是"这个文件没有/服务端报错"，
    换一条 URL 可能有救，但源本身还是可以用的。
    """
    if isinstance(exc, urllib.error.HTTPError):
        return False
    if isinstance(exc, (TimeoutError, ConnectionError, OSError, urllib.error.URLError)):
        return True
    return _is_cert_error(exc)


def _is_non_retryable_http(exc: BaseException) -> bool:
    """4xx 里的确定性客户端错误：重试同一个 URL 没有意义。"""
    return isinstance(exc, urllib.error.HTTPError) and exc.code in (
        400,
        401,
        403,
        404,
        410,
    )


# --------------------------------------------------------------------------- #
# 源健康度（进程级缓存，带 TTL）
# ---------------------------------------------------------------------------

_HEALTH_LOCK = threading.Lock()
#: (source.name, host) -> (ok, 时间戳)
_HEALTH: dict[tuple[str, str], tuple[bool, float]] = {}
HEALTH_OK_TTL = 600.0     # 10 分钟内认为"这个源在这台主机上是好的"
HEALTH_BAD_TTL = 180.0    # 3 分钟内不再优先用

_DEAD_LOCK = threading.Lock()
#: (source.name, host) → (错误信息, 时间戳)；进程级，跨 Fetcher 共享
_DEAD: dict[tuple[str, str], tuple[str, float]] = {}
DEAD_TTL = 180.0


def _dead_get(key: tuple[str, str]) -> str | None:
    with _DEAD_LOCK:
        entry = _DEAD.get(key)
        if entry is None:
            return None
        reason, stamp = entry
        if time.time() - stamp > DEAD_TTL:
            _DEAD.pop(key, None)
            return None
        return reason


def _dead_set(key: tuple[str, str], reason: str) -> None:
    with _DEAD_LOCK:
        _DEAD[key] = (reason, time.time())


def _dead_all() -> dict[tuple[str, str], str]:
    with _DEAD_LOCK:
        now = time.time()
        expired = [key for key, (_reason, stamp) in _DEAD.items() if now - stamp > DEAD_TTL]
        for key in expired:
            _DEAD.pop(key, None)
        return {key: reason for key, (reason, _stamp) in _DEAD.items()}


def _health_get(key: tuple[str, str]) -> bool | None:
    with _HEALTH_LOCK:
        entry = _HEALTH.get(key)
        if entry is None:
            return None
        ok, stamp = entry
        ttl = HEALTH_OK_TTL if ok else HEALTH_BAD_TTL
        if time.time() - stamp > ttl:
            _HEALTH.pop(key, None)
            return None
        return ok


def _health_ok_at(key: tuple[str, str]) -> float | None:
    """如果这个源最近成功过，返回成功时间戳（用于排序）。"""
    with _HEALTH_LOCK:
        entry = _HEALTH.get(key)
        if entry is None:
            return None
        ok, stamp = entry
        if not ok or time.time() - stamp > HEALTH_OK_TTL:
            return None
        return stamp


def _health_set(key: tuple[str, str], ok: bool) -> None:
    with _HEALTH_LOCK:
        _HEALTH[key] = (ok, time.time())


def reset_health_cache() -> None:
    """测试用：清掉进程级健康度 / 死亡记录缓存。"""
    with _HEALTH_LOCK:
        _HEALTH.clear()
    with _DEAD_LOCK:
        _DEAD.clear()


@dataclass
class Fetcher:
    """按源下载文件。

    "自动"模式的核心是两件事：

    1. **小型请求直接并行赛跑**（``get_bytes``）：官方和镜像同时发，谁先回来用谁。
       实测 ``meta.fabricmc.net`` 官方经常要等满 15~20 秒才超时，赛跑能把这一步压到 1 秒。
    2. **按主机记住健康度**：某个源在某台主机上成功/失败会存进进程级缓存（带 TTL），
       后面的文件直接按"最近成功"排序，失败的源暂时排到最后，不用每个文件都重新试错。
       缓存是模块级的，所以连续装好几个东西也不会重复踩坑。
    """

    sources: Sequence[Source] = DEFAULT_SOURCES
    timeout: float = 30.0
    retries: int = 3
    threads: int = 8
    progress: ProgressCallback | None = None
    probe_timeout: float = 5.0
    #: 小请求是否多源并行赛跑（关掉就退回顺序重试，测试里可能用得到）
    race: bool = True
    #: 元数据磁盘缓存目录（None 表示不缓存）
    cache_dir: Path | None = None

    _good_source: str | None = field(default=None, repr=False)
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    # ------------------------------------------------------------------ 排序

    @staticmethod
    def _host_of(url: str) -> str:
        return url.split("//", 1)[-1].split("/", 1)[0].lower()

    def _probe(self, source: Source, url: str) -> bool:
        """只做 TCP + TLS 握手，判断这台主机到底通不通（结果进全局缓存）。"""
        key = (source.name, self._host_of(url))
        known = _health_get(key)
        if known is not None:
            return known
        parsed = urllib.parse.urlsplit(source.rewrite(url))
        host = parsed.hostname or ""
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
        ok = False
        sock = None
        try:
            sock = socket.create_connection((host, port), timeout=self.probe_timeout)
            if parsed.scheme == "https":
                context = _ssl_context(insecure=True)
                wrapped = context.wrap_socket(sock, server_hostname=host)
                sock = None
                wrapped.close()
            ok = True
        except ssl.SSLError as exc:
            # 证书链坏了但主机是通的（实测 bmclapi 偶尔如此），仍算可达
            ok = _is_cert_error(exc) or isinstance(exc, ssl.SSLError)
        except OSError:
            ok = False
        finally:
            if sock is not None:
                try:
                    sock.close()
                except OSError:
                    pass
        _health_set(key, ok)
        return ok

    def _ordered_sources(self, url: str) -> list[Source]:
        """排序规则：健康的按配置顺序，没试过的其次，最近失败的最后。

        不在健康源之间按"谁最后成功"排序——并行赛跑时两个源都会成功，
        那样排序会随机抖动；真正慢/不通的源会因为失败被挪到后面。
        """
        host = self._host_of(url)
        scored: list[tuple[int, int, Source]] = []
        skipped: list[Source] = []
        for index, source in enumerate(self.sources):
            host_key = (source.name, host)
            if _dead_get(host_key):
                skipped.append(source)
                continue
            # 赛跑模式不做可达性探测：探测本身要等 5 秒（官方 maven 就是死在这里），
            # 而赛跑已经保证慢源不会拖后腿；只有顺序模式才值得先探一下。
            if not self.race and not self._probe(source, url):
                skipped.append(source)
                continue
            ok_at = _health_ok_at(host_key)
            tried = _health_get(host_key)
            if ok_at is not None:
                rank = 0          # 最近成功过
            elif tried is None:
                rank = 1          # 还没试过
            else:
                rank = 2          # 试过但失败了（不在 _dead 里，属于非传输层失败）
            scored.append((rank, index, source))
        scored.sort(key=lambda item: (item[0], item[1]))
        alive = [item[2] for item in scored]
        return alive or skipped

    def _note_success(self, source: Source, url: str) -> None:
        _health_set((source.name, self._host_of(url)), True)
        with self._lock:
            self._good_source = source.name

    def _note_failure(self, source: Source, url: str, exc: BaseException) -> None:
        if not _is_transport_error(exc):
            return
        host = self._host_of(url)
        _health_set((source.name, host), False)
        _dead_set((source.name, host), f"{type(exc).__name__}: {exc}")

    def dead_sources(self) -> dict[tuple[str, str], str]:
        names = {source.name for source in self.sources}
        return {key: reason for key, reason in _dead_all().items() if key[0] in names}

    # ------------------------------------------------------------------ 小文件

    def _get_once(self, source: Source, url: str, errors: list[str]) -> bytes | None:
        candidate = source.rewrite(url)
        for attempt in range(self.retries):
            try:
                with _open(candidate, self.timeout, False, accept_gzip=True) as response:
                    data = response.read()
                    encoding = str(response.headers.get("Content-Encoding", "") or "").lower()
                    if "gzip" in encoding:
                        try:
                            data = gzip.decompress(data)
                        except Exception:  # noqa: BLE001 - 数据本身没压缩就保留原样
                            pass
                self._note_success(source, url)
                return data
            except Exception as exc:  # noqa: BLE001 - 要按错误类型分类处理
                self._note_failure(source, url, exc)
                if _is_cert_error(exc) and source.allow_insecure_tls:
                    try:
                        with _open(candidate, self.timeout, True, accept_gzip=True) as response:
                            data = response.read()
                            encoding = str(
                                response.headers.get("Content-Encoding", "") or ""
                            ).lower()
                            if "gzip" in encoding:
                                try:
                                    data = gzip.decompress(data)
                                except Exception:  # noqa: BLE001
                                    pass
                        self._note_success(source, url)
                        return data
                    except Exception as inner:  # noqa: BLE001
                        self._note_failure(source, url, inner)
                        exc = inner
                if _is_non_retryable_http(exc):
                    errors.append(f"{source.name} {candidate} → {exc}")
                    break
                if attempt == self.retries - 1:
                    errors.append(f"{source.name} {candidate} → {exc}")
                else:
                    time.sleep(_retry_delay(exc, attempt))
        return None

    def get_bytes(self, url: str, *, label: str = "", ttl: float = 0.0, allow_stale: bool = False) -> bytes:
        """取一个小文件（向后兼容接口，等价于 ``get_bytes_with_meta(...)[0]``）。"""
        return self.get_bytes_with_meta(
            url, label=label, ttl=ttl, allow_stale=allow_stale
        )[0]

    def get_bytes_with_meta(
        self,
        url: str,
        *,
        label: str = "",
        ttl: float = 0.0,
        allow_stale: bool = False,
    ) -> tuple[bytes, bool]:
        """取一个小文件，返回 ``(data, from_stale_cache)``。

        ``ttl`` > 0 且设置了 ``cache_dir`` 时走磁盘缓存（HMCL 的 cache repository 做法）：
        元数据类请求基本是读本地，重复安装/查版本几乎不花时间。
        联网失败且 ``allow_stale=True`` 时，允许退回磁盘上的过期缓存（第二个返回值 True）。
        """
        if ttl > 0:
            cached = self._cache_read(url, ttl)
            if cached is not None:
                return cached, False

        try:
            sources = self._ordered_sources(url)
            if self.race and len(sources) > 1:
                data = self._get_bytes_racing(url, sources, label)
            else:
                errors: list[str] = []
                data = None
                for source in sources:
                    data = self._get_once(source, url, errors)
                    if data is not None:
                        break
                if data is None:
                    raise DownloadError(f"下载失败 {label or url}：{' | '.join(errors)}")
        except DownloadError:
            if allow_stale:
                stale = self._cache_read_stale(url)
                if stale is not None:
                    return stale, True
            raise
        self._cache_write(url, data)
        return data, False

    # ------------------------------------------------------------------ 缓存

    def _cache_path(self, url: str) -> Path | None:
        if self.cache_dir is None:
            return None
        key = hashlib.sha1(url.encode("utf-8")).hexdigest()
        return Path(self.cache_dir) / f"{key}.meta"

    def _cache_read(self, url: str, ttl: float) -> bytes | None:
        if ttl <= 0:
            return None
        path = self._cache_path(url)
        if path is None or not path.is_file():
            return None
        try:
            if time.time() - path.stat().st_mtime > ttl:
                return None
            return path.read_bytes()
        except OSError:
            return None

    def _cache_read_stale(self, url: str) -> bytes | None:
        """无视 ttl 读取磁盘缓存（离线兜底用）。"""
        path = self._cache_path(url)
        if path is None:
            return None
        try:
            if not path.is_file():
                return None
            return path.read_bytes()
        except OSError:
            return None

    def _cache_write(self, url: str, data: bytes) -> None:
        path = self._cache_path(url)
        if path is None:
            return
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
        except OSError:
            pass

    def _get_bytes_racing(self, url: str, sources: Sequence[Source], label: str) -> bytes:
        """多个源同时请求，谁先回来用谁。慢的那几个直接丢后台晾着。"""
        errors: list[str] = []
        pool = concurrent.futures.ThreadPoolExecutor(max_workers=len(sources))
        futures = {
            pool.submit(self._get_once, source, url, errors): source for source in sources
        }
        try:
            for future in concurrent.futures.as_completed(futures):
                try:
                    data = future.result()
                except Exception as exc:  # noqa: BLE001
                    errors.append(str(exc))
                    continue
                if data is not None:
                    for other in futures:
                        other.cancel()
                    return data
        finally:
            pool.shutdown(wait=False)
        raise DownloadError(f"下载失败 {label or url}：{' | '.join(errors)}")

    # ------------------------------------------------------------------ 单文件

    def download(
        self,
        job: DownloadJob,
        should_stop: Callable[[], bool] | None = None,
    ) -> DownloadReport:
        report = DownloadReport()
        destination = Path(job.destination)
        if should_stop is not None and should_stop():
            raise Cancelled("任务已取消")
        if verify(destination, job.sha1, job.size, job.sha512):
            report.skipped = 1
            report.bytes_written = destination.stat().st_size
            return report

        destination.parent.mkdir(parents=True, exist_ok=True)

        # 和 HMCL 一样：候选 URL 并发抢，谁先下完用谁。
        # 之前是"先官方、超时再镜像"，光等官方超时就能把 8 个小库拖成三分钟。
        candidates: list[tuple[str, Source]] = []
        seen_urls: set[str] = set()
        for job_url in job.urls:
            for source in self._ordered_sources(job_url):
                rewritten = source.rewrite(job_url)
                if rewritten in seen_urls:
                    continue
                seen_urls.add(rewritten)
                candidates.append((job_url, source))
        if self.race and len(candidates) > 1:
            raced = self._download_racing(job, destination, candidates, should_stop)
            if raced is not None:
                return raced

        part = destination.with_name(f"{destination.name}.{threading.get_ident()}.part")
        errors: list[str] = []

        if should_stop is not None and should_stop():
            raise Cancelled("任务已取消")
        for job_url, source in candidates:
            url = source.rewrite(job_url)
            for attempt in range(self.retries):
                if should_stop is not None and should_stop():
                    raise Cancelled("任务已取消")
                try:
                    written = self._stream_to(url, part, job, source, should_stop)
                    if not verify(part, job.sha1, job.size, job.sha512):
                        raise DownloadError(f"校验失败（sha1 不匹配）：{job.describe()}")
                    os.replace(part, destination)
                    report.downloaded = 1
                    report.bytes_written = written
                    self._note_success(source, job_url)
                    return report
                except _Cancelled:
                    part.unlink(missing_ok=True)
                    raise Cancelled("任务已取消")
                except Exception as exc:  # noqa: BLE001
                    part.unlink(missing_ok=True)
                    self._note_failure(source, job_url, exc)
                    if _is_non_retryable_http(exc):
                        errors.append(f"{source.name} {url} → {exc}")
                        if should_stop is not None and should_stop():
                            raise Cancelled("任务已取消")
                        break
                    if attempt == self.retries - 1:
                        errors.append(f"{source.name} {url} → {exc}")
                        if should_stop is not None and should_stop():
                            raise Cancelled("任务已取消")
                    else:
                        if should_stop is not None and should_stop():
                            raise Cancelled("任务已取消")
                        time.sleep(_retry_delay(exc, attempt))

        report.failures.append((job.describe(), " | ".join(errors) or "未知错误"))
        return report

    def _download_racing(
        self,
        job: DownloadJob,
        destination: Path,
        candidates: Sequence[tuple[str, Source]],
        should_stop: Callable[[], bool] | None = None,
    ) -> DownloadReport | None:
        """多个候选 URL 同时下载同一个文件，第一个校验通过的采用。

        每个候选写自己的 ``.part``，只有校验通过后才去抢 ``os.replace``；
        抢输的（或失败的）自己清理临时文件。一旦有 winner 就通过内部
        ``race_done`` 通知其他慢候选尽早退出。
        """
        errors: list[str] = []
        lock = threading.Lock()
        winners: list[tuple[Source, str, int]] = []
        race_done = threading.Event()
        active_responses: list[_KeepAliveResponse] = []
        if should_stop is not None and should_stop():
            raise Cancelled("任务已取消")

        def internal_stop() -> bool:
            return race_done.is_set() or (should_stop is not None and should_stop())

        def abort_others(keep: _KeepAliveResponse | None = None) -> None:
            with lock:
                targets = [r for r in active_responses if r is not keep]
            for resp in targets:
                if hasattr(resp, "abort"):
                    resp.abort()

        def track_response(resp) -> None:
            with lock:
                active_responses.append(resp)
            if internal_stop() and hasattr(resp, "abort"):
                resp.abort()

        def attempt(index: int, candidate: tuple[str, Source]) -> bool:
            job_url, source = candidate
            url = source.rewrite(job_url)
            tag = abs(hash((source.name, url)))
            part = destination.with_name(f"{destination.name}.{index}.{tag}.part")
            part.unlink(missing_ok=True)
            try:
                written = self._stream_to(
                    url, part, job, source, internal_stop, on_response=track_response
                )
                if not verify(part, job.sha1, job.size, job.sha512):
                    raise DownloadError("校验失败（sha1 不匹配）")
                with lock:
                    if winners:
                        part.unlink(missing_ok=True)
                        return False
                    try:
                        os.replace(part, destination)
                    except OSError:
                        part.unlink(missing_ok=True)
                        raise
                    winners.append((source, job_url, written))
                race_done.set()
                abort_others()
                return True
            except _Cancelled:
                part.unlink(missing_ok=True)
                if should_stop is not None and should_stop():
                    raise Cancelled("任务已取消")
                return False
            except Exception as exc:  # noqa: BLE001
                part.unlink(missing_ok=True)
                with lock:
                    errors.append(f"{source.name} {url} → {exc}")
                self._note_failure(source, job_url, exc)
                return False

        pool = concurrent.futures.ThreadPoolExecutor(max_workers=len(candidates))
        futures = [
            pool.submit(attempt, index, candidate)
            for index, candidate in enumerate(candidates)
        ]
        try:
            for future in concurrent.futures.as_completed(futures):
                if should_stop is not None and should_stop():
                    race_done.set()
                    abort_others()
                    raise Cancelled("任务已取消")
                try:
                    won = future.result()
                except Cancelled:
                    race_done.set()
                    abort_others()
                    raise
                except Exception as exc:  # noqa: BLE001
                    if should_stop is not None and should_stop():
                        race_done.set()
                        abort_others()
                        raise Cancelled("任务已取消")
                    with lock:
                        errors.append(str(exc))
                    continue
                if won:
                    source, job_url, written = winners[0]
                    self._note_success(source, job_url)
                    report = DownloadReport()
                    report.downloaded = 1
                    report.bytes_written = written
                    return report
        finally:
            race_done.set()
            abort_others()
            concurrent.futures.wait(futures, timeout=1.0)
            pool.shutdown(wait=False)

        if should_stop is not None and should_stop():
            raise Cancelled("任务已取消")
        if winners:
            source, job_url, written = winners[0]
            self._note_success(source, job_url)
            report = DownloadReport()
            report.downloaded = 1
            report.bytes_written = written
            return report
        if errors:
            report = DownloadReport()
            report.failures.append((job.describe(), " | ".join(errors)))
            return report
        return None

    def _stream_to(
        self,
        url: str,
        part: Path,
        job: DownloadJob,
        source: Source,
        should_stop: Callable[[], bool] | None = None,
        on_response: Callable[[object], None] | None = None,
    ) -> int:
        written = 0
        insecure = False
        while True:
            try:
                with _open(url, self.timeout, insecure) as response:
                    if on_response is not None:
                        on_response(response)
                    raw_length = response.headers.get("Content-Length")
                    try:
                        parsed_length = int(raw_length) if raw_length is not None else 0
                    except (TypeError, ValueError):
                        parsed_length = 0
                    total = job.size or parsed_length
                    if total and total > MAX_DOWNLOAD_BYTES:
                        raise DownloadError(
                            f"文件过大（{total} 字节），超过下载上限：{job.describe()}"
                        )
                    with part.open("wb") as sink:
                        while True:
                            if should_stop is not None and should_stop():
                                raise _Cancelled("别的源先完成了")
                            chunk = response.read(CHUNK)
                            if not chunk:
                                break
                            written += len(chunk)
                            if written > MAX_DOWNLOAD_BYTES:
                                raise DownloadError(
                                    f"下载超过上限 {MAX_DOWNLOAD_BYTES // 1048576} MB：{job.describe()}"
                                )
                            sink.write(chunk)
                            if self.progress is not None:
                                self.progress(written, total, job.describe())
                    return written
            except Exception as exc:  # noqa: BLE001
                if not insecure and source.allow_insecure_tls and _is_cert_error(exc):
                    # 镜像证书链坏了：降级重试，靠 sha1 兜底
                    insecure = True
                    written = 0
                    part.unlink(missing_ok=True)
                    continue
                raise

    # ------------------------------------------------------------------ 批量

    def download_all(
        self,
        jobs: Iterable[DownloadJob],
        on_done: Callable[[DownloadJob, DownloadReport], None] | None = None,
        should_stop: Callable[[], bool] | None = None,
    ) -> DownloadReport:
        total = DownloadReport()
        job_list: list[DownloadJob] = []
        seen_dests: set[str] = set()
        for job in jobs:
            key = os.path.normcase(str(Path(job.destination).resolve()))
            if key in seen_dests:
                continue
            seen_dests.add(key)
            job_list.append(job)
        if not job_list:
            return total

        def worker(job: DownloadJob) -> DownloadReport:
            if should_stop is not None and should_stop():
                raise Cancelled("任务已取消")
            try:
                return self.download(job, should_stop=should_stop)
            except Cancelled:
                raise
            except Exception as exc:  # noqa: BLE001 - 单个失败不能拖垮整批
                failed = DownloadReport()
                failed.failures.append((job.describe(), str(exc)))
                return failed

        pool = concurrent.futures.ThreadPoolExecutor(max_workers=max(1, self.threads))
        futures = {pool.submit(worker, job): job for job in job_list}
        try:
            for future in concurrent.futures.as_completed(futures):
                if should_stop is not None and should_stop():
                    for pending in futures:
                        pending.cancel()
                    raise Cancelled("任务已取消")
                job = futures[future]
                try:
                    report = future.result()
                except Cancelled:
                    for pending in futures:
                        pending.cancel()
                    raise
                total.merge(report)
                if on_done is not None:
                    on_done(job, report)
        finally:
            pool.shutdown(wait=False)
        return total


def copy_file(src: Path, dest: Path) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(src, dest)
