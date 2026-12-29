"""启动器自动更新核心（纯标准库，不依赖 tkinter）。

策略：
- 国内 CNB 镜像为主，GitHub Releases 兜底；
- 只接受正式版，自动跳过 draft / prerelease / 预发布 tag；
- 下载后强制校验 SHA-256 与 MZ 文件头，任何失败都清理 .part；
- Nuitka 单文件 / 单 exe 形态支持无脚本自更新，可选 UAC 提权。
"""

from __future__ import annotations

import base64
import ctypes
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterable

from .. import __version__

CNB_REPO = "studentbuilding-studio/GeLauncher"
GITHUB_REPO = "StudentBuilding-Studio/GeLauncher"
CNB_LATEST_URL = f"https://cnb.cool/{CNB_REPO}/-/releases/latest"
CNB_RELEASES_PAGE = f"https://cnb.cool/{CNB_REPO}/-/releases"
GITHUB_LATEST_URL = f"https://api.github.com/repos/{GITHUB_REPO}/releases/latest"
GITHUB_RELEASES_PAGE = f"https://github.com/{GITHUB_REPO}/releases"
MAX_UPDATE_BYTES = 256 * 1024 * 1024

CHUNK_SIZE = 64 * 1024
DETACHED_PROCESS = 0x00000008
CREATE_NEW_PROCESS_GROUP = 0x00000200
SYNCHRONIZE = 0x00100000

_SHA256_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_VERSIONED_EXE_RE = re.compile(r"^gelauncher-\d+(?:\.\d+)+\.exe$", re.IGNORECASE)
_NUITKA_CACHE_RE = re.compile(r"^\d+\.\d+\.\d+.*$")


class UpdateError(RuntimeError):
    """更新过程中的可展示错误。"""


class UpdateCancelledError(UpdateError):
    """用户取消了更新（或拒绝了 UAC 授权）。"""


@dataclass(frozen=True)
class UpdateInfo:
    version: str
    tag: str
    title: str
    notes: str
    published_at: str
    asset_name: str
    download_url: str
    sha256: str
    size: int
    source: str
    release_url: str


# ------------------------------------------------------------------ 版本比较


def normalize_version(raw: str) -> str:
    return str(raw or "").strip().lstrip("vV")


def is_prerelease_tag(raw: str) -> bool:
    text = normalize_version(raw).lower()
    return bool(
        re.search(
            r"(?:[-_.]|\d)(?:alpha|beta|preview|pre|rc|dev)(?:[-_.]?\d+)*$",
            text,
        )
    )


def parse_version(raw: str) -> tuple[int, ...]:
    text = normalize_version(raw)
    match = re.match(r"^(\d+(?:\.\d+)*)", text)
    if not match:
        raise ValueError(f"无法解析版本号：{raw!r}")
    return tuple(int(part) for part in match.group(1).split("."))


def is_newer(remote: str, current: str) -> bool:
    if is_prerelease_tag(remote):
        return False
    try:
        remote_parts = parse_version(remote)
        current_parts = parse_version(current)
    except ValueError:
        return False
    width = max(len(remote_parts), len(current_parts))
    remote_parts = remote_parts + (0,) * (width - len(remote_parts))
    current_parts = current_parts + (0,) * (width - len(current_parts))
    return remote_parts > current_parts


# ------------------------------------------------------------------ 校验与资产


def parse_sha256sums(text: str) -> dict[str, str]:
    result: dict[str, str] = {}
    for raw_line in (text or "").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        match = re.match(r"^([0-9a-fA-F]{64})\s+\*?(.+?)\s*$", line)
        if not match:
            continue
        digest = match.group(1).lower()
        name = match.group(2).strip()
        if not name:
            continue
        result[name.lower()] = digest
        base = name.replace("\\", "/").rsplit("/", 1)[-1]
        if base:
            result[base.lower()] = digest
    return result


def _asset_name(asset: dict[str, Any]) -> str:
    name = asset.get("name")
    if isinstance(name, str) and name.strip():
        return name.strip()
    path = asset.get("path")
    if isinstance(path, str) and path.strip():
        return path.replace("\\", "/").rsplit("/", 1)[-1]
    return ""


def pick_exe_asset(assets: list[dict], version: str) -> dict | None:
    normalized = normalize_version(version).lower()
    target = f"gelauncher-{normalized}.exe"
    named = [(_asset_name(asset), asset) for asset in assets or [] if isinstance(asset, dict)]

    for name, asset in named:
        if name.lower() == target:
            return asset
    for name, asset in named:
        lower = name.lower()
        if lower.startswith("gelauncher") and lower.endswith(".exe") and lower != "gelauncher.exe":
            return asset
    for name, asset in named:
        if name.lower() == "gelauncher.exe":
            return asset
    return None


# ------------------------------------------------------------------ 网络与多源


def _build_opener() -> urllib.request.OpenerDirector:
    proxies: dict[str, str] = {}
    try:
        from .net import _proxy_settings

        for scheme, (host, port, auth) in _proxy_settings().items():
            if auth:
                try:
                    token = auth.split(" ", 1)[1] if " " in auth else auth
                    user_pass = base64.b64decode(token).decode("utf-8", "replace")
                    user, _, password = user_pass.partition(":")
                    url = (
                        f"http://{urllib.parse.quote(user)}:{urllib.parse.quote(password)}"
                        f"@{host}:{port}"
                    )
                except Exception:  # noqa: BLE001
                    url = f"http://{host}:{port}"
            else:
                url = f"http://{host}:{port}"
            proxies[scheme] = url
    except Exception:  # noqa: BLE001
        proxies = {}
    if proxies:
        return urllib.request.build_opener(urllib.request.ProxyHandler(proxies))
    return urllib.request.build_opener()


def _request(url: str, headers: dict[str, str] | None = None) -> urllib.request.Request:
    merged = {"User-Agent": f"gelauncher/{__version__}"}
    if headers:
        merged.update(headers)
    return urllib.request.Request(url, headers=merged, method="GET")


def _read_response(opener: Any, request: urllib.request.Request, timeout: float) -> bytes:
    response = opener.open(request, timeout=timeout)
    try:
        status = getattr(response, "status", None)
        if not isinstance(status, int):
            getcode = getattr(response, "getcode", None)
            status = getcode() if callable(getcode) else 200
        if isinstance(status, int) and status >= 400:
            raise UpdateError(f"服务器返回 HTTP {status}")
        return response.read()
    finally:
        close = getattr(response, "close", None)
        if callable(close):
            try:
                close()
            except Exception:  # noqa: BLE001
                pass


def _cnb_asset_url(asset: dict[str, Any]) -> str:
    direct = asset.get("browser_download_url")
    if isinstance(direct, str) and direct.strip():
        return direct.strip()
    path = asset.get("path")
    if isinstance(path, str) and path.strip():
        path = path.strip()
        if not path.startswith("/"):
            path = "/" + path
        return "https://cnb.cool" + path
    return ""


def _github_asset_url(asset: dict[str, Any]) -> str:
    direct = asset.get("browser_download_url")
    if isinstance(direct, str) and direct.strip():
        return direct.strip()
    return ""


def _find_sums_asset(assets: Iterable[dict]) -> dict | None:
    for asset in assets:
        if isinstance(asset, dict) and _asset_name(asset).lower() == "sha256sums.txt":
            return asset
    return None


def _sha_from_sums(
    assets: list[dict],
    asset_name: str,
    *,
    url_getter: Callable[[dict], str],
    opener: Any,
    timeout: float,
    source_label: str,
) -> str:
    sums_asset = _find_sums_asset(assets)
    if sums_asset is None:
        return ""
    sums_url = url_getter(sums_asset)
    if not sums_url:
        return ""
    try:
        raw = _read_response(opener, _request(sums_url), timeout)
        text = raw.decode("utf-8", errors="replace")
    except Exception as exc:  # noqa: BLE001
        raise UpdateError(f"{source_label} 下载 SHA256SUMS.txt 失败：{exc}") from exc
    sums = parse_sha256sums(text)
    key = asset_name.lower()
    base = key.replace("\\", "/").rsplit("/", 1)[-1]
    return sums.get(key) or sums.get(base) or ""


def _release_asset_sha256(
    asset: dict[str, Any],
    asset_name: str,
    assets: list[dict],
    *,
    source: str,
    opener: Any,
    timeout: float,
) -> str:
    sha = ""
    if source == "cnb":
        if str(asset.get("hash_algo") or "").lower() == "sha256":
            candidate = str(asset.get("hash_value") or "").strip()
            if _SHA256_RE.fullmatch(candidate):
                sha = candidate.lower()
        url_getter = _cnb_asset_url
        label = "CNB"
    else:
        digest = str(asset.get("digest") or "").strip()
        if digest.lower().startswith("sha256:"):
            candidate = digest.split(":", 1)[1].strip()
            if _SHA256_RE.fullmatch(candidate):
                sha = candidate.lower()
        url_getter = _github_asset_url
        label = "GitHub"
    if sha:
        return sha
    return _sha_from_sums(
        assets,
        asset_name,
        url_getter=url_getter,
        opener=opener,
        timeout=timeout,
        source_label=label,
    )


def _fetch_json(opener: Any, url: str, headers: dict[str, str], timeout: float, label: str) -> dict:
    try:
        raw = _read_response(opener, _request(url, headers), timeout)
        payload = json.loads(raw.decode("utf-8"))
    except UpdateError:
        raise
    except Exception as exc:  # noqa: BLE001
        raise UpdateError(f"{label} 检查更新失败：{exc}") from exc
    if not isinstance(payload, dict):
        raise UpdateError(f"{label} 返回的发布信息格式不正确")
    return payload


def fetch_from_cnb(*, timeout: float = 10.0, opener: Any = None) -> UpdateInfo | None:
    opener = opener or _build_opener()
    payload = _fetch_json(
        opener,
        CNB_LATEST_URL,
        {"Accept": "application/json", "User-Agent": f"gelauncher/{__version__}"},
        timeout,
        "CNB",
    )
    tag = str(payload.get("tag_name") or payload.get("tag") or "").strip()
    if payload.get("draft") or payload.get("prerelease") or not tag or is_prerelease_tag(tag):
        return None
    version = normalize_version(tag)
    assets = payload.get("assets")
    if not isinstance(assets, list):
        assets = []
    asset = pick_exe_asset(assets, version)
    if asset is None:
        return None
    asset_name = _asset_name(asset)
    download_url = _cnb_asset_url(asset)
    if not download_url:
        raise UpdateError("CNB 发布资源缺少可用的下载地址")
    sha256 = _release_asset_sha256(
        asset,
        asset_name,
        assets,
        source="cnb",
        opener=opener,
        timeout=timeout,
    )
    try:
        size = int(asset.get("size") or 0)
    except (TypeError, ValueError):
        size = 0
    return UpdateInfo(
        version=version,
        tag=tag,
        title=str(payload.get("name") or payload.get("title") or tag),
        notes=str(payload.get("body") or payload.get("notes") or ""),
        published_at=str(payload.get("published_at") or payload.get("created_at") or ""),
        asset_name=asset_name,
        download_url=download_url,
        sha256=sha256,
        size=size,
        source="cnb",
        release_url=f"https://cnb.cool/{CNB_REPO}/-/releases/tag/{tag}",
    )


def fetch_from_github(*, timeout: float = 10.0, opener: Any = None) -> UpdateInfo | None:
    opener = opener or _build_opener()
    payload = _fetch_json(
        opener,
        GITHUB_LATEST_URL,
        {"Accept": "application/vnd.github+json", "User-Agent": f"gelauncher/{__version__}"},
        timeout,
        "GitHub",
    )
    tag = str(payload.get("tag_name") or "").strip()
    if payload.get("draft") or payload.get("prerelease") or not tag or is_prerelease_tag(tag):
        return None
    version = normalize_version(tag)
    assets = payload.get("assets")
    if not isinstance(assets, list):
        assets = []
    asset = pick_exe_asset(assets, version)
    if asset is None:
        return None
    asset_name = _asset_name(asset)
    download_url = _github_asset_url(asset)
    if not download_url:
        raise UpdateError("GitHub 发布资源缺少可用的下载地址")
    sha256 = _release_asset_sha256(
        asset,
        asset_name,
        assets,
        source="github",
        opener=opener,
        timeout=timeout,
    )
    try:
        size = int(asset.get("size") or 0)
    except (TypeError, ValueError):
        size = 0
    return UpdateInfo(
        version=version,
        tag=tag,
        title=str(payload.get("name") or payload.get("title") or tag),
        notes=str(payload.get("body") or ""),
        published_at=str(payload.get("published_at") or ""),
        asset_name=asset_name,
        download_url=download_url,
        sha256=sha256,
        size=size,
        source="github",
        release_url=str(payload.get("html_url") or GITHUB_RELEASES_PAGE),
    )


def check_for_update(
    current_version: str,
    *,
    prefer_official: bool = False,
    providers: Iterable[Any] | None = None,
    timeout: float = 10.0,
    opener: Any = None,
) -> tuple[UpdateInfo | None, list[str]]:
    if providers is None:
        if prefer_official:
            order: list[Any] = [fetch_from_github, fetch_from_cnb]
        else:
            order = [fetch_from_cnb, fetch_from_github]
    else:
        order = []
        for provider in providers:
            if isinstance(provider, str):
                key = provider.strip().lower()
                if key in ("cnb", "mirror"):
                    order.append(fetch_from_cnb)
                elif key in ("github", "official"):
                    order.append(fetch_from_github)
            elif callable(provider):
                order.append(provider)

    errors: list[str] = []
    for provider in order:
        try:
            info = provider(timeout=timeout, opener=opener)
        except Exception as exc:  # noqa: BLE001
            message = str(exc) or exc.__class__.__name__
            errors.append(message)
            continue
        if info is None:
            continue
        if is_newer(info.version, current_version):
            return info, errors
        return None, errors
    if errors:
        raise UpdateError("; ".join(errors))
    return None, errors


# ------------------------------------------------------------------ 下载与校验


def _is_cancel_requested(cancel: Any) -> bool:
    if cancel is None:
        return False
    requested = False
    for attr in ("check", "cancelled"):
        fn = getattr(cancel, attr, None)
        if not callable(fn):
            continue
        try:
            result = fn()
        except UpdateCancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise UpdateCancelledError("更新已取消") from exc
        if result:
            requested = True
    return requested


def _cleanup_part(part: Path) -> None:
    try:
        part.unlink()
    except OSError:
        pass


def download_update(
    info: UpdateInfo,
    dest_dir: Path,
    *,
    progress: Callable[[int, int, str], None] | None = None,
    cancel: Any = None,
    timeout: float = 20.0,
    opener: Any = None,
) -> Path:
    sha = str(info.sha256 or "").strip()
    if not _SHA256_RE.fullmatch(sha):
        raise UpdateError("发布清单缺少有效的 SHA-256 校验值，已中止更新")
    dest_dir = Path(dest_dir)
    dest_dir.mkdir(parents=True, exist_ok=True)
    part = dest_dir / f"GeLauncher-{info.version}.exe.part"
    final = dest_dir / f"GeLauncher-{info.version}.exe"
    opener = opener or _build_opener()

    def report(done: int, total: int, stage: str) -> None:
        if progress is not None:
            progress(done, total, stage)

    try:
        if _is_cancel_requested(cancel):
            raise UpdateCancelledError("更新已取消")
        response = opener.open(_request(info.download_url), timeout=timeout)
        try:
            status = getattr(response, "status", None)
            if not isinstance(status, int):
                getcode = getattr(response, "getcode", None)
                status = getcode() if callable(getcode) else 200
            if isinstance(status, int) and status >= 400:
                raise UpdateError(f"下载失败：服务器返回 HTTP {status}")
            total = int(info.size or 0)
            if total <= 0:
                headers = getattr(response, "headers", None)
                getter = getattr(headers, "get", None)
                if callable(getter):
                    try:
                        total = int(getter("Content-Length") or 0)
                    except (TypeError, ValueError):
                        total = 0
            downloaded = 0
            hasher = hashlib.sha256()
            with part.open("wb") as handle:
                while True:
                    if _is_cancel_requested(cancel):
                        raise UpdateCancelledError("更新已取消")
                    chunk = response.read(CHUNK_SIZE)
                    if not chunk:
                        break
                    downloaded += len(chunk)
                    if downloaded > MAX_UPDATE_BYTES:
                        raise UpdateError("更新文件超过大小上限，已中止更新")
                    handle.write(chunk)
                    hasher.update(chunk)
                    report(downloaded, total, "download")
            downloaded_total = downloaded
            if downloaded_total < 2:
                raise UpdateError("下载的文件不完整，已中止更新")
            with part.open("rb") as handle:
                header = handle.read(2)
            if header != b"MZ":
                raise UpdateError("下载的文件不是有效的 Windows 可执行文件（缺少 MZ 文件头）")
            if info.size > 0 and downloaded_total != int(info.size):
                raise UpdateError(
                    f"下载文件大小不一致（期望 {info.size} 字节，实际 {downloaded_total} 字节）"
                )
            if hasher.hexdigest().lower() != sha.lower():
                raise UpdateError("SHA-256 校验失败，已中止更新")
            os.replace(part, final)
            report(downloaded_total, total, "done")
            return final
        finally:
            close = getattr(response, "close", None)
            if callable(close):
                try:
                    close()
                except Exception:  # noqa: BLE001
                    pass
    except (UpdateError, UpdateCancelledError):
        _cleanup_part(part)
        raise
    except Exception as exc:  # noqa: BLE001
        _cleanup_part(part)
        raise UpdateError(f"下载更新失败：{exc}") from exc


# ------------------------------------------------------------------ 运行形态 / 目录


def _nuitka_compiled_info():
    """查找 Nuitka 编译期注入的 __compiled__ 对象。"""
    for mod_name in (__name__, "gelauncher", "__main__"):
        mod = sys.modules.get(mod_name)
        if mod is not None and hasattr(mod, "__compiled__"):
            return getattr(mod, "__compiled__")
    return globals().get("__compiled__")


def current_executable() -> tuple[Path | None, str]:
    onefile = os.environ.get("NUITKA_ONEFILE_BINARY", "").strip()
    if onefile:
        path = Path(onefile)
        if path.is_file():
            return path.resolve(), "nuitka-onefile"

    compiled = _nuitka_compiled_info()
    if compiled is not None:
        candidate: Path | None = None
        argv0 = str(sys.argv[0] or "").strip() if sys.argv else ""
        if argv0:
            raw_path = Path(argv0)
            if raw_path.is_file():
                candidate = raw_path.resolve()
            else:
                cdir = getattr(compiled, "containing_dir", None)
                if cdir:
                    alt = Path(str(cdir)) / raw_path.name
                    if alt.is_file():
                        candidate = alt.resolve()
        if candidate is None:
            exe = Path(sys.executable)
            if exe.is_file():
                candidate = exe.resolve()
        if candidate is not None and candidate.suffix.lower() == ".exe":
            is_onefile = bool(getattr(compiled, "onefile", False))
            if not is_onefile:
                try:
                    sys_exe = Path(sys.executable).resolve()
                    if sys_exe.parent != candidate.parent:
                        is_onefile = True
                except OSError:
                    pass
            if is_onefile:
                return candidate, "nuitka-onefile"
            if (candidate.parent / "_internal").is_dir() or any(
                candidate.parent.glob("python3*.dll")
            ):
                return candidate, "frozen-dir"
            return candidate, "nuitka-onefile"

    if getattr(sys, "frozen", False):
        exe = Path(sys.executable).resolve()
        if (exe.parent / "_internal").is_dir():
            return exe, "frozen-dir"
        return exe, "frozen-exe"
    return None, "source"


def can_self_update() -> tuple[bool, Path | None, str]:
    path, mode = current_executable()
    if (
        mode in ("nuitka-onefile", "frozen-exe")
        and path is not None
        and path.is_file()
        and path.suffix.lower() == ".exe"
    ):
        return True, path, mode
    return False, path, mode


def is_dir_writable(directory: Path) -> bool:
    directory = Path(directory)
    if not directory.is_dir():
        return False
    probe = directory / f".gelauncher-write-test-{os.getpid()}-{time.monotonic_ns()}.tmp"
    try:
        probe.write_bytes(b"probe")
        return True
    except OSError:
        return False
    finally:
        try:
            probe.unlink()
        except OSError:
            pass


def resolve_install_target(target_exe: Path, new_version: str) -> Path:
    target_exe = Path(target_exe)
    if _VERSIONED_EXE_RE.match(target_exe.name):
        return target_exe.with_name(f"GeLauncher-{normalize_version(new_version)}.exe")
    return target_exe


# ------------------------------------------------------------------ 提权与替换


def launch_update_helper(
    new_exe: Path,
    target_exe: Path,
    *,
    old_pid: int,
    new_version: str,
    old_version: str = "",
    elevate: bool = False,
) -> None:
    args = [
        "--apply-update",
        "--pid",
        str(old_pid),
        "--target",
        str(target_exe),
        "--new-version",
        str(new_version),
        "--old-version",
        str(old_version),
    ]
    if elevate:
        args.append("--elevated")

    if not elevate:
        subprocess.Popen(
            [str(new_exe), *args],
            creationflags=DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP,
            close_fds=True,
        )
        return

    if sys.platform != "win32":
        raise UpdateError("仅 Windows 支持请求管理员权限更新")
    shell32 = ctypes.windll.shell32
    shell32.ShellExecuteW.argtypes = [
        ctypes.c_void_p,
        ctypes.c_wchar_p,
        ctypes.c_wchar_p,
        ctypes.c_wchar_p,
        ctypes.c_wchar_p,
        ctypes.c_int,
    ]
    shell32.ShellExecuteW.restype = ctypes.c_ssize_t
    rc = shell32.ShellExecuteW(
        None,
        "runas",
        str(new_exe),
        subprocess.list2cmdline(args),
        str(new_exe.parent),
        1,
    )
    if rc is None:
        rc = 0
    rc = int(rc)
    if rc == 1223:
        raise UpdateCancelledError("已取消管理员授权")
    if rc <= 32:
        if rc == 5:
            raise UpdateCancelledError("已取消管理员授权")
        raise UpdateError(f"无法请求管理员权限（错误码 {rc}）")


def wait_for_process_exit(pid: int, *, timeout: float = 15.0) -> bool:
    if pid <= 0:
        return True
    if sys.platform != "win32":
        deadline = time.monotonic() + max(0.0, timeout)
        while time.monotonic() < deadline:
            try:
                os.kill(pid, 0)
            except OSError:
                return True
            time.sleep(0.1)
        return False
    try:
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.windll.kernel32
        kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        kernel32.WaitForSingleObject.restype = wintypes.DWORD
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.CloseHandle.restype = wintypes.BOOL
        handle = kernel32.OpenProcess(SYNCHRONIZE, False, pid)
        if not handle:
            return True
        try:
            result = kernel32.WaitForSingleObject(handle, int(max(0.0, timeout) * 1000))
            return result == 0  # WAIT_OBJECT_0
        finally:
            kernel32.CloseHandle(handle)
    except Exception:  # noqa: BLE001
        return True


def _replace_with_retry(source: Path, destination: Path, timeout: float = 5.0) -> None:
    deadline = time.monotonic() + max(0.0, timeout)
    while True:
        try:
            os.replace(source, destination)
            return
        except OSError:
            if time.monotonic() >= deadline:
                raise
            time.sleep(0.1)


def apply_update(
    target_exe: Path,
    *,
    source_exe: Path,
    old_pid: int,
    new_version: str,
    old_version: str = "",
    elevated: bool = False,
    relaunch: bool = True,
) -> Path:
    target_exe = Path(target_exe)
    source_exe = Path(source_exe)
    wait_for_process_exit(old_pid, timeout=15.0)

    install_target = resolve_install_target(target_exe, new_version)
    backup = target_exe.with_name(target_exe.name + ".old")
    new_path = install_target.with_name(install_target.name + ".new")
    backup_made = False
    try:
        if target_exe.exists():
            _replace_with_retry(target_exe, backup, timeout=5.0)
            backup_made = True
        shutil.copyfile(source_exe, new_path)
        _replace_with_retry(new_path, install_target, timeout=5.0)
    except Exception as exc:  # noqa: BLE001
        try:
            if new_path.exists():
                new_path.unlink()
        except OSError:
            pass
        if backup_made and backup.exists():
            try:
                _replace_with_retry(backup, target_exe, timeout=5.0)
            except OSError:
                pass
        if isinstance(exc, UpdateError):
            raise
        raise UpdateError(f"应用更新失败：{exc}") from exc

    if backup_made:
        try:
            backup.unlink()
        except OSError:
            pass

    if relaunch:
        if elevated and sys.platform == "win32":
            subprocess.Popen(["explorer.exe", str(install_target)])
        else:
            subprocess.Popen(
                [str(install_target)],
                creationflags=DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP,
                close_fds=True,
            )
    return install_target


def cleanup_after_update(
    current_exe: Path | None,
    updates_root: Path,
    current_version: str,
    *,
    local_appdata: Path | None = None,
) -> list[Path]:
    removed: list[Path] = []
    updates_root = Path(updates_root)

    def _remove_file(path: Path) -> None:
        try:
            path.unlink()
            removed.append(path)
        except OSError:
            pass

    current_resolved: Path | None = None
    if current_exe is not None:
        try:
            current_resolved = Path(current_exe).resolve()
        except OSError:
            current_resolved = Path(current_exe)

    if current_exe is not None:
        directory = Path(current_exe).parent
        if directory.is_dir():
            try:
                entries = list(directory.iterdir())
            except OSError:
                entries = []
            for entry in entries:
                lower = entry.name.lower()
                if lower.startswith("gelauncher") and lower.endswith((".old", ".new")):
                    if entry.is_file():
                        _remove_file(entry)

    if updates_root.is_dir():
        try:
            entries = list(updates_root.iterdir())
        except OSError:
            entries = []
        for entry in entries:
            if not entry.is_file():
                continue
            try:
                if current_resolved is not None and entry.resolve() == current_resolved:
                    continue
            except OSError:
                pass
            lower = entry.name.lower()
            if (lower.startswith("gelauncher-") and lower.endswith(".exe")) or lower.endswith(".part"):
                _remove_file(entry)

    if local_appdata is not None:
        base = Path(local_appdata)
    else:
        raw = os.environ.get("LOCALAPPDATA", "").strip()
        base = Path(raw) if raw else None
    if base is not None:
        cache_root = base / "GeLauncher"
        if cache_root.is_dir():
            try:
                children = list(cache_root.iterdir())
            except OSError:
                children = []
            for child in children:
                if not child.is_dir():
                    continue
                if not _NUITKA_CACHE_RE.match(child.name):
                    continue
                if child.name == current_version:
                    continue
                try:
                    shutil.rmtree(child)
                    removed.append(child)
                except OSError:
                    pass
    return removed
