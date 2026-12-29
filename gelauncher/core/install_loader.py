"""装加载器：Fabric 走 meta profile JSON，Forge 走官方 installer。

这里和方案原文有一处重要偏离（2026-10-31 实测）：
- 方案原本打算"Fabric/Forge 都调官方 installer"；
- 但实测 ``maven.fabricmc.net`` 从本机 **TLS 握手每次都失败**，而 BMCLAPI 不镜像
  ``fabric-installer`` 这个 jar（404），所以 Fabric 的 installer 根本下不下来；
- 而 BMCLAPI 提供了完整的 ``/fabric-meta/.../profile/json`` 和 fabric 的 Maven 镜像，
  这正是 HMCL 的做法：拿 profile JSON 自己写 ``versions/<id>/<id>.json`` + 下 8 个库。
  Fabric 的 profile JSON 就是"标准版本 JSON + inheritsFrom"，和 installer 产物等价。

Forge 仍然调官方 installer：installer 本身能从 BMCLAPI 下到（6.3MB/1.4s），
并且它支持 ``--mirror``，可以把库下载指到镜像。
"""

from __future__ import annotations

import json
import inspect
import re
import subprocess
import time
import threading
import concurrent.futures
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Callable, Sequence

from . import libraries
from .java import (
    JavaError,
    JavaRuntime,
    choose_java,
    find_java,
    installed_javas,
    java_major_compatible,
    probe_java_cached,
)
from .layout import GameLayout
from .models import VersionJson, VersionJsonError
from .forge_processors import ProcessorError
from .net import DEFAULT_SOURCES, DownloadJob, DownloadReport, Fetcher, OFFICIAL, Source
from .rules import Environment, allow

FABRIC_META = "https://meta.fabricmc.net/v2"
FABRIC_MAVEN = "https://maven.fabricmc.net"
FORGE_MAVEN = "https://maven.minecraftforge.net"
FORGE_PROMOTIONS = "https://files.minecraftforge.net/net/minecraftforge/forge/promotions_slim.json"
BMCLAPI_MAVEN = "https://bmclapi2.bangbang93.com/maven/"

INSTALLER_TIMEOUT = 10 * 60
#: 通过 sha1 校验、允许 java -jar 的 installer
_VERIFIED_INSTALLERS: set[str] = set()
#: installer 多久没有任何输出就判定卡死（卡在下载时通常一行都不再打印）
INSTALLER_IDLE_TIMEOUT = 180

ProgressHook = Callable[[str, str], None]


class LoaderInstallError(RuntimeError):
    """加载器安装失败。message 里会带上 installer 输出的最后几十行。"""


class LoaderUnsupportedError(LoaderInstallError):
    """该加载器明确不支持指定的 MC 版本。"""


@dataclass
class LoaderReport:
    version_id: str
    loader: str
    installer_path: Path | None = None
    installer_output: list[str] = field(default_factory=list)
    downloads: DownloadReport = field(default_factory=DownloadReport)


def _notify(hook: ProgressHook | None, stage: str, message: str) -> None:
    if hook is not None:
        hook(stage, message)


def _resolve_loader_java(
    layout: GameLayout,
    instance: str,
    java: JavaRuntime | None = None,
    candidate_paths: Sequence[str | Path] | None = None,
) -> JavaRuntime:
    """给加载器安装挑一个合适的 Java（老版本要求 Java 8 时不能无脑选 21）。"""
    if java is not None:
        return java
    version = None
    try:
        version = layout.load_json(instance)
        required_major = version.java_version
    except Exception:  # noqa: BLE001 - 读不到版本要求就交给 Java 选择器
        required_major = None
    if required_major is None:
        try:
            actual = layout.actual_version(instance)
        except Exception:  # noqa: BLE001
            actual = getattr(version, "client_version", None) or instance
        required_major = _infer_mc_java_major(actual)

    available: list[JavaRuntime] = []
    if candidate_paths is not None:
        paths = list(candidate_paths)
        for path in paths:
            runtime = probe_java_cached(path)
            if runtime is not None:
                available.append(runtime)
    else:
        try:
            available = list(installed_javas())
        except Exception:  # noqa: BLE001 - 扫本机失败时按没有候选处理
            available = []
        paths = [runtime.path for runtime in available]

    best, _satisfied = choose_java(required_major, paths)
    if best is not None and java_major_compatible(required_major, best.major):
        return best
    compatible = [
        runtime
        for runtime in available
        if java_major_compatible(required_major, runtime.major)
    ]
    if compatible:
        if required_major is None:
            return compatible[0]
        return min(compatible, key=lambda runtime: runtime.major)
    try:
        fallback = find_java(required_major)
    except JavaError as exc:
        raise LoaderInstallError(
            f"安装加载器需要 Java{f' {required_major}' if required_major else ''}：未找到可用的 Java"
        ) from exc
    if required_major is not None and not java_major_compatible(
        required_major, fallback.major
    ):
        raise LoaderInstallError(
            f"安装加载器需要 Java {required_major}：本机只有 Java {fallback.major}"
        )
    return fallback


def _infer_mc_java_major(mc_version: str) -> int | None:
    """没有 javaVersion 字段时按 MC 版本号推断 Java 大版本。"""
    text = str(mc_version or "").strip()
    match = re.match(r"^1\.(\d+)(?:\.(\d+))?", text)
    if not match:
        return None
    minor = int(match.group(1))
    patch = int(match.group(2) or 0)
    if minor <= 16:
        return 8
    if minor == 17:
        return 16
    if 18 <= minor <= 20 and not (minor == 20 and patch >= 5):
        return 17
    if minor >= 20:
        return 21
    return None


def _ensure_cache(fetcher: Fetcher, layout: GameLayout) -> Fetcher:
    """元数据走磁盘缓存（HMCL 的 cache repository 思路），重复安装基本不花时间。"""
    if fetcher.cache_dir is not None:
        return fetcher
    return replace(fetcher, cache_dir=layout.root / "launcher" / "cache" / "meta")


def _prefer_mirror(fetcher: Fetcher) -> Fetcher:
    """加载器相关的下载多给几次重试。

    不在这里硬把镜像排前面：Fetcher 自己会做 5 秒可达性探测，
    通不过的"源×主机"会被拉黑，然后自动落到镜像上。
    这样既能快，又不会在镜像比官方慢的时候（实测 assets 上慢 30 倍）吃亏。
    """
    return replace(fetcher, retries=max(fetcher.retries, 3))


# --------------------------------------------------------------------------- #
# 版本查询
# --------------------------------------------------------------------------- #


def fabric_loader_versions(
    fetcher: Fetcher, mc_version: str, *, include_all: bool = False
) -> list[str]:
    """某个 MC 版本可用的 fabric-loader 版本，最新在前。"""
    url = f"{FABRIC_META}/versions/loader/{mc_version}"
    raw = fetcher.get_bytes(url, label=f"fabric loader 列表（{mc_version}）", ttl=600)
    try:
        data = json.loads(raw.decode("utf-8"))
    except json.JSONDecodeError as exc:
        raise LoaderInstallError(f"Fabric meta 返回的不是 JSON：{exc}") from exc
    stable = []
    everything = []
    for entry in data:
        loader = entry.get("loader") or {}
        version = loader.get("version")
        if not version:
            continue
        everything.append(version)
        if loader.get("stable", False):
            stable.append(version)
    versions = everything if include_all else (stable or everything)
    if not versions:
        raise LoaderUnsupportedError(
            f"Fabric 不支持 MC {mc_version}（该版本可能太老或太新）"
        )
    return versions


def latest_fabric_loader(fetcher: Fetcher, mc_version: str) -> str:
    return fabric_loader_versions(fetcher, mc_version)[0]


def latest_fabric_installer(fetcher: Fetcher) -> tuple[str, str]:
    """返回 (installer 版本, 下载地址)。只在显式要求用 installer 时才需要。"""
    raw = fetcher.get_bytes(f"{FABRIC_META}/versions/installer", label="fabric installer 列表", ttl=600)
    data = json.loads(raw.decode("utf-8"))
    if not data:
        raise LoaderInstallError("Fabric meta 没有返回任何 installer 版本")
    entry = data[0]
    version = entry["version"]
    url = entry.get("url") or (
        f"{FABRIC_MAVEN}/net/fabricmc/fabric-installer/{version}/"
        f"fabric-installer-{version}.jar"
    )
    return version, url


def forge_promotions(fetcher: Fetcher) -> dict[str, str]:
    raw = fetcher.get_bytes(FORGE_PROMOTIONS, label="Forge promotions", ttl=600)
    return json.loads(raw.decode("utf-8")).get("promos", {})


def _version_sort_key(text: str) -> list:
    # 数字段比字母段"大"，避免 int 和 str 直接比较抛 TypeError
    return [
        (1, int(part)) if part.isdigit() else (0, part.lower())
        for part in text.replace("-", ".").split(".")
        if part
    ]


def forge_versions_from_mirror(fetcher: Fetcher, mc_version: str) -> list[str]:
    """BMCLAPI 的 ``/forge/minecraft/<mc>`` 接口（实测 200，比 files.minecraftforge.net 可靠）。"""
    raw = fetcher.get_bytes(
        f"https://bmclapi2.bangbang93.com/forge/minecraft/{mc_version}",
        label=f"Forge 版本列表（{mc_version}）", ttl=600,
    )
    data = json.loads(raw.decode("utf-8"))
    versions: list[str] = []
    for entry in data:
        if not isinstance(entry, dict):
            continue
        value = entry.get("version")
        if not value:
            continue
        text = str(value)
        branch = entry.get("branch")
        if branch:
            branch_text = str(branch).strip()
            if branch_text and not text.endswith(f"-{branch_text}"):
                text = f"{text}-{branch_text}"
        versions.append(text)
    return versions


def forge_versions_from_maven(fetcher: Fetcher, mc_version: str) -> list[str]:
    """最后兜底：从 maven-metadata.xml 里筛 ``<mc>-<ver>``。"""
    raw = fetcher.get_bytes(
        f"{FORGE_MAVEN}/net/minecraftforge/forge/maven-metadata.xml",
        label="Forge maven-metadata", ttl=600,
    )
    text = raw.decode("utf-8", "replace")
    import re

    prefix = mc_version + "-"
    versions = []
    for match in re.finditer(r"<version>([^<]+)</version>", text):
        value = match.group(1)
        if value.startswith(prefix):
            # 老版本（如 1.7.10）本身坐标就是 1.7.10-10.13.4.1614-1.7.10，
            # 去前缀后保留尾部 -1.7.10，安装时再补回前缀正好还原坐标。
            versions.append(value[len(prefix) :])
    return versions


def forge_versions(fetcher: Fetcher, mc_version: str) -> list[str]:
    """列出某个 MC 版本的全部可用 Forge 版本（多源按优先级回退，最新在前）。"""
    sources = getattr(fetcher, "sources", None) or ()
    only_official = (
        len(sources) == 1 and getattr(sources[0], "name", "") == "official"
    )
    only_mirror = len(sources) == 1 and getattr(sources[0], "name", "") == "bmclapi"
    if only_official:
        loaders = (
            lambda: forge_versions_from_maven(fetcher, mc_version),
            lambda: _promo_versions(fetcher, mc_version, "recommended"),
        )
    elif only_mirror:
        loaders = (
            lambda: forge_versions_from_mirror(fetcher, mc_version),
            lambda: forge_versions_from_maven(fetcher, mc_version),
        )
    else:
        loaders = (
            lambda: forge_versions_from_mirror(fetcher, mc_version),
            lambda: forge_versions_from_maven(fetcher, mc_version),
            lambda: _promo_versions(fetcher, mc_version, "recommended"),
        )
    errors: list[str] = []
    had_empty = False
    for loader in loaders:
        try:
            versions = loader()
        except Exception as exc:  # noqa: BLE001 - 每个源都可能挂，换下一个
            errors.append(f"{type(exc).__name__}: {exc}")
            continue
        cleaned = [str(v) for v in versions if v]
        if not cleaned:
            had_empty = True
            continue
        return sorted(set(cleaned), key=_version_sort_key, reverse=True)
    if had_empty and not errors:
        raise LoaderUnsupportedError(f"Forge 不支持 MC {mc_version}")
    raise LoaderInstallError(
        f"拿不到 {mc_version} 的 Forge 版本（{'; '.join(errors)}）"
    )


def forge_version_for(fetcher: Fetcher, mc_version: str, prefer: str = "recommended") -> str:
    """挑一个 Forge 版本。

    顺序很重要（都是实测出来的）：
    1. BMCLAPI 的版本列表——最快最稳；
    2. 官方 promotions_slim.json——最"权威"，但 files.minecraftforge.net 经常超时；
    3. maven-metadata.xml——最后兜底。
    """
    sources = getattr(fetcher, "sources", None) or ()
    only_official = (
        len(sources) == 1 and getattr(sources[0], "name", "") == "official"
    )
    only_mirror = len(sources) == 1 and getattr(sources[0], "name", "") == "bmclapi"
    loaders = []
    if not only_official:
        loaders.append(lambda: forge_versions_from_mirror(fetcher, mc_version))
    if not only_mirror:
        loaders.append(lambda: _promo_versions(fetcher, mc_version, prefer))
    loaders.append(lambda: forge_versions_from_maven(fetcher, mc_version))
    errors: list[str] = []
    for loader in loaders:
        try:
            versions = loader()
        except Exception as exc:  # noqa: BLE001 - 每个源都可能挂，记录下来换下一个
            errors.append(f"{type(exc).__name__}: {exc}")
            continue
        clean = [v for v in versions if "beta" not in v.lower() and "pre" not in v.lower()]
        candidates = clean or versions
        if candidates:
            return max(candidates, key=_version_sort_key)
    raise LoaderInstallError(
        f"拿不到 {mc_version} 的 Forge 版本（{'; '.join(errors)}）\n"
        "可以手动指定：--forge-version 1.21.8-58.0.0"
    )


def _promo_versions(fetcher: Fetcher, mc_version: str, prefer: str) -> list[str]:
    promos = forge_promotions(fetcher)
    order = ["recommended", "latest"] if prefer == "recommended" else ["latest", "recommended"]
    result = []
    for kind in order:
        value = promos.get(f"{mc_version}-{kind}")
        if value:
            result.append(value)
    result.extend(v for k, v in promos.items() if k.startswith(f"{mc_version}-"))
    return result


def fabric_version_id(mc_version: str, loader_version: str) -> str:
    return f"fabric-loader-{loader_version}-{mc_version}"


def forge_version_id(mc_version: str, forge_version: str) -> str:
    forge = (
        forge_version.split("-", 1)[1]
        if forge_version.startswith(mc_version + "-")
        else forge_version
    )
    return f"{mc_version}-forge-{forge}"


# --------------------------------------------------------------------------- #
# Fabric：profile JSON 方式
# --------------------------------------------------------------------------- #


def fetch_fabric_profile(fetcher: Fetcher, mc_version: str, loader_version: str) -> dict:
    url = f"{FABRIC_META}/versions/loader/{mc_version}/{loader_version}/profile/json"
    raw = fetcher.get_bytes(url, label=f"fabric profile（{mc_version}/{loader_version}）", ttl=3600)
    try:
        return json.loads(raw.decode("utf-8"))
    except json.JSONDecodeError as exc:
        raise LoaderInstallError(f"Fabric profile 不是合法 JSON：{exc}") from exc


def install_fabric(
    layout: GameLayout,
    mc_version: str,
    *,
    loader_version: str | None = None,
    fetcher: Fetcher | None = None,
    java: JavaRuntime | None = None,
    progress: ProgressHook | None = None,
    env: Environment | None = None,
    use_installer: bool = False,
) -> LoaderReport:
    """装 Fabric。

    默认走 profile JSON（不需要 Java、不依赖那台上不去的 maven）；
    ``use_installer=True`` 时才真的去跑 fabric-installer。
    """
    fetcher = _prefer_mirror(fetcher or Fetcher(sources=DEFAULT_SOURCES))
    fetcher = _ensure_cache(fetcher, layout)
    require_vanilla(layout, mc_version)
    env = env or Environment()

    _notify(progress, "resolve", f"查 Fabric loader 版本（MC {mc_version}）…")
    loader_version = loader_version or latest_fabric_loader(fetcher, mc_version)

    if use_installer:
        return _install_fabric_via_installer(
            layout,
            mc_version,
            loader_version,
            fetcher=fetcher,
            java=java,
            progress=progress,
        )

    _notify(progress, "profile", f"取 Fabric profile（loader {loader_version}）…")
    profile = fetch_fabric_profile(fetcher, mc_version, loader_version)
    version_id = str(profile.get("id") or fabric_version_id(mc_version, loader_version))
    profile["id"] = version_id
    profile.setdefault("inheritsFrom", mc_version)

    try:
        version = VersionJson.from_dict(profile, f"fabric-profile({version_id})")
    except VersionJsonError as exc:
        raise LoaderInstallError(f"Fabric profile 解析失败：{exc}") from exc

    version_dir = layout.version_dir(version_id)
    version_dir.mkdir(parents=True, exist_ok=True)
    json_path = layout.version_json_path(version_id)
    json_path.write_text(
        json.dumps(profile, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    jobs = _library_jobs(layout, version, env)
    _notify(progress, "libraries", f"下载 {len(jobs)} 个 Fabric 库…")
    done = 0

    def on_done(job: DownloadJob, _report: DownloadReport) -> None:
        nonlocal done
        done += 1
        _notify(progress, "libraries", f"{done}/{len(jobs)} {job.destination.name}")

    report = fetcher.download_all(jobs, on_done=on_done)
    if not report.ok:
        raise LoaderInstallError(
            "Fabric 库下载失败：\n"
            + "\n".join(f"  - {name}：{reason}" for name, reason in report.failures[:10])
        )

    verify_installed(layout, version_id, mc_version)
    _notify(progress, "done", f"装好了：{version_id}")
    return LoaderReport(version_id=version_id, loader="fabric", downloads=report)


# --------------------------------------------------------------------------- #
# Fabric：装进现有版本（和 HMCL 一样，不新建版本目录）
# --------------------------------------------------------------------------- #
# 把加载器装进现有版本（Fabric / Forge / NeoForge 共用）
#
# 做法和 HMCL 的 patch 一样：不改版本名，直接把加载器的 mainClass / libraries /
# arguments 合并进 versions/<id>/<id>.json，原文件先备份，随时可以还原。
# --------------------------------------------------------------------------- #

BACKUP_SUFFIX = ".vanilla-backup"
FABRIC_BACKUP_SUFFIX = BACKUP_SUFFIX  # 兼容旧名字

BMCLAPI_ROOT = "https://bmclapi2.bangbang93.com"
NEOFORGE_API_ROOT = "https://maven.neoforged.net"
NEOFORGE_MAVEN = "https://maven.neoforged.net/releases"
NEOFORGED_CDN = "https://neoforged.forgecdn.net/"
MAVEN_CENTRAL_MIRROR = "https://mirrors.cloud.tencent.com/nexus/repository/maven-public"

LOADER_SUPPORT_TTL = 12 * 3600
FABRIC_INTERMEDIARY_URL = f"{FABRIC_META}/versions/intermediary"
FORGE_MC_LIST_URL = f"{BMCLAPI_ROOT}/forge/minecraft"
NEOFORGE_VERSIONS_API = (
    f"{NEOFORGE_API_ROOT}/api/maven/versions/releases/net/neoforged/neoforge"
)
NEOFORGE_LEGACY_FORGE_API = (
    f"{NEOFORGE_API_ROOT}/api/maven/versions/releases/net/neoforged/forge"
)
NEOFORGE_MAVEN_METADATA_URL = (
    f"{NEOFORGE_MAVEN}/net/neoforged/neoforge/maven-metadata.xml"
)

LOADER_LABELS = {"fabric": "Fabric", "forge": "Forge", "neoforge": "NeoForge"}
LOADER_ORDER: tuple[str, ...] = ("fabric", "forge", "neoforge")
#: 互斥分组：同一组内的加载器不能同时装在同一个实例上（未来可共存组件放不同组即可）
LOADER_CONFLICT_GROUPS: dict[str, str] = {
    "fabric": "modloader",
    "forge": "modloader",
    "neoforge": "modloader",
}


def loaders_conflict(left: str, right: str) -> bool:
    """判断两种加载器是否互斥。"""
    if left == right:
        return False
    group_l = LOADER_CONFLICT_GROUPS.get(left)
    group_r = LOADER_CONFLICT_GROUPS.get(right)
    return bool(group_l and group_r and group_l == group_r)


def loader_of(layout: GameLayout, version_id: str) -> str | None:
    """这个版本现在装的是哪个加载器（没有就 None）。"""
    try:
        version = layout.load_json(version_id)
    except VersionJsonError:
        return None
    main = (version.main_class or "").lower()
    names = " ".join(lib.name.lower() for lib in version.libraries)
    if "knot" in main or "fabric" in main:
        return "fabric"
    if "net.neoforged" in names or "neoforge" in main:
        return "neoforge"
    if "net.minecraftforge" in names or "forge" in main:
        return "forge"
    return None


def _extract_loader_version(version: VersionJson, kind: str) -> str | None:
    """从版本 JSON 的 libraries 坐标里反推加载器版本号（兼容老实例与整合包）。"""
    mc = (version.client_version or version.inherits_from or "").strip()
    for lib in version.libraries:
        name = str(lib.name or "")
        parts = name.split(":")
        if len(parts) < 3:
            continue
        group, artifact, ver = parts[0].lower(), parts[1].lower(), parts[2].split("@", 1)[0]
        if kind == "fabric" and group == "net.fabricmc" and artifact == "fabric-loader":
            return ver
        if kind == "neoforge" and group == "net.neoforged" and artifact == "neoforge":
            return ver
        if kind == "forge" and group == "net.minecraftforge" and artifact in ("forge", "minecraftforge", "fmlloader"):
            if mc and ver.startswith(mc + "-"):
                return ver[len(mc) + 1 :]
            if "-" in ver:
                head, tail = ver.split("-", 1)
                if head.startswith("1."):
                    return tail
            return ver
    return None


def loader_version_of(
    layout: GameLayout, version_id: str, kind: str | None = None
) -> str | None:
    """读取实例已安装加载器的具体版本号；读不到返回 None。"""
    kind = kind or loader_of(layout, version_id)
    if not kind:
        return None
    json_path = layout.version_json_path(version_id)
    raw: dict = {}
    try:
        raw = json.loads(json_path.read_text(encoding="utf-8-sig"))
        meta = raw.get("_geLoader")
        if isinstance(meta, dict) and meta.get("type") == kind and meta.get("version"):
            return str(meta["version"])
    except (OSError, json.JSONDecodeError):
        pass
    # NeoForge / 新版 Forge 会把精确版本号写在 arguments.game 里
    game_args = [
        item
        for item in ((raw.get("arguments") or {}).get("game") or [])
        if isinstance(item, str)
    ]
    flag = "--fml.neoForgeVersion" if kind == "neoforge" else ("--fml.forgeVersion" if kind == "forge" else None)
    if flag and flag in game_args:
        idx = game_args.index(flag)
        if idx + 1 < len(game_args) and game_args[idx + 1]:
            return game_args[idx + 1]
    try:
        version = layout.load_json(version_id)
    except VersionJsonError:
        return None
    return _extract_loader_version(version, kind)


def installed_loaders(layout: GameLayout, version_id: str) -> dict[str, str]:
    """返回实例已安装的加载器映射：{kind: version_or_empty}。"""
    kind = loader_of(layout, version_id)
    if not kind:
        return {}
    return {kind: loader_version_of(layout, version_id, kind) or ""}


def fabric_attached(layout: GameLayout, version_id: str) -> bool:
    return loader_of(layout, version_id) == "fabric"


def _raise_if_cancelled(cancel) -> None:
    if cancel is not None:
        cancel.raise_if_cancelled()


def _require_no_other_loader(layout: GameLayout, mc_version: str, loader: str) -> None:
    current = loader_of(layout, mc_version)
    if current and current != loader:
        raise LoaderInstallError(
            f"{mc_version} 现在装的是 {LOADER_LABELS.get(current, current)}，"
            f"先卸载它再装 {LOADER_LABELS.get(loader, loader)}。"
        )


def _maven_key(name: str) -> str:
    """group:artifact[:classifier]，用来做合并去重（不含版本号）。"""
    body = name.split("@", 1)[0]
    parts = body.split(":")
    if len(parts) >= 4:
        return f"{parts[0]}:{parts[1]}:{parts[3]}"
    return f"{body.split(':')[0]}:{body.split(':')[1]}" if ":" in body else body


def _fabric_library_entry(entry: dict, *, default_base: str = FABRIC_MAVEN) -> dict:
    """给只有 name+url 的库（Fabric meta / 老版 Forge）补上 downloads.artifact。"""
    from .libraries import LibraryError, MavenCoordinate

    name = str(entry.get("name") or "")
    result = dict(entry)
    if result.get("natives"):
        # 纯 native 库没有主 jar，不能硬塞一个不存在的 artifact
        return result
    try:
        coordinate = MavenCoordinate.parse(name)
    except LibraryError:
        return result
    base = str(entry.get("url") or default_base).rstrip("/") + "/"
    path = coordinate.path
    result.setdefault("downloads", {})
    result["downloads"] = {"artifact": {"path": path, "url": base + path}}
    return result


def _merge_loader_json(
    layout: GameLayout, mc_version: str, patch: dict, *, loader: str
) -> dict:
    """把加载器的版本 JSON 合并进原版 JSON（原文件备份一次）。"""
    json_path = layout.version_json_path(mc_version)
    original_text = json_path.read_text(encoding="utf-8-sig")
    raw = json.loads(original_text)
    backup = json_path.with_name(json_path.name + BACKUP_SUFFIX)
    if not backup.is_file():
        # 只在第一次装的时候备份，重复安装不会把"已装加载器"的状态备份进去
        backup.write_text(original_text, encoding="utf-8")

    default_base = (
        FABRIC_MAVEN if loader == "fabric" else "https://libraries.minecraft.net"
    )
    merged: list[dict] = [dict(item) for item in (raw.get("libraries") or [])]
    exact_index = {
        str(item.get("name", "")): position for position, item in enumerate(merged)
    }
    index = {
        _maven_key(str(item.get("name", ""))): position
        for position, item in enumerate(merged)
    }
    for entry in patch.get("libraries") or []:
        if entry.get("clientreq") is False:
            continue
        item = dict(entry)
        raw_name = str(item.get("name") or "")
        # 老版 Forge 会把原版库按原名重复列一遍且不带 downloads/sha1/classifiers；
        # 原版里已有完整定义时保留原版条目，避免丢 sha1 或破坏按系统分发的 rules。
        if (
            raw_name in exact_index
            and not item.get("downloads")
            and merged[exact_index[raw_name]].get("downloads")
        ):
            continue
        if not item.get("downloads"):
            item = _fabric_library_entry(item, default_base=default_base)
        key = _maven_key(raw_name)
        if key in index:
            merged[index[key]] = item
        else:
            index[key] = len(merged)
            merged.append(item)
        if raw_name:
            exact_index[raw_name] = index[key]
    raw["libraries"] = merged

    if patch.get("mainClass"):
        raw["mainClass"] = patch["mainClass"]
    if patch.get("minecraftArguments"):
        # 1.12.2 及更早用 minecraftArguments（里面带 --tweakClass），必须一起合并
        raw["minecraftArguments"] = patch["minecraftArguments"]
    if patch.get("jar"):
        raw["jar"] = patch["jar"]

    base_args = raw.get("arguments") or {}
    patch_args = patch.get("arguments") or {}
    merged_args = {}
    for section in ("jvm", "game"):
        values = list(base_args.get(section) or [])
        # 这里不能去重：JVM 参数是有配对关系的（--add-opens <值>、-cp <值>），
        # 去掉一个同名 token 会让后面的值变成"主类"，实测 NeoForge 26.3 就是这么崩的。
        values.extend(patch_args.get(section) or [])
        if values:
            merged_args[section] = values
    if merged_args:
        raw["arguments"] = merged_args

    raw.pop("inheritsFrom", None)
    raw.setdefault("id", mc_version)
    raw["_geLoader"] = {"type": loader}
    json_path.write_text(json.dumps(raw, ensure_ascii=False, indent=2), encoding="utf-8")
    return raw


def attach_fabric(
    layout: GameLayout,
    instance: str,
    *,
    loader_version: str | None = None,
    fetcher: Fetcher | None = None,
    progress: ProgressHook | None = None,
    env: Environment | None = None,
    cancel=None,
) -> LoaderReport:
    """把 Fabric 合并进现有实例（实例名不变，启动它即启动 Fabric）。"""
    fetcher = _ensure_cache(_prefer_mirror(fetcher or Fetcher(sources=DEFAULT_SOURCES)), layout)
    require_vanilla(layout, instance)
    _require_no_other_loader(layout, instance, "fabric")
    _raise_if_cancelled(cancel)
    env = env or Environment()
    actual = layout.actual_version(instance)

    _notify(progress, "resolve", f"查 Fabric loader 版本（MC {actual}）…")
    loader_version = loader_version or latest_fabric_loader(fetcher, actual)

    _notify(progress, "profile", f"取 Fabric profile（loader {loader_version}）…")
    profile = fetch_fabric_profile(fetcher, actual, loader_version)

    json_path = layout.version_json_path(instance)
    backup = json_path.with_name(json_path.name + BACKUP_SUFFIX)
    original_json_bytes = json_path.read_bytes() if json_path.is_file() else None
    had_backup = backup.is_file()
    try:
        raw = _merge_loader_json(layout, instance, profile, loader="fabric")

        # ---- 下载 Fabric 的库 ----
        merged_version = VersionJson.from_dict(raw, f"merged({instance})")
        jobs = _library_jobs(layout, merged_version, env)
        _notify(progress, "libraries", f"下载 {len(jobs)} 个库…")
        done = 0

        def on_done(job: DownloadJob, _report: DownloadReport) -> None:
            nonlocal done
            done += 1
            _notify(progress, "libraries", f"{done}/{len(jobs)} {job.destination.name}")

        report = fetcher.download_all(
            jobs, on_done=on_done, should_stop=(cancel.cancelled if cancel else None)
        )
        if not report.ok:
            raise LoaderInstallError(
                "库下载失败：\n" + "\n".join(f"  - {n}：{r}" for n, r in report.failures[:10])
            )

        if not fabric_attached(layout, instance):
            raise LoaderInstallError("写入后 mainClass 里没有 fabric，合并好像失败了")
    except Exception:
        try:
            if original_json_bytes is not None:
                json_path.write_bytes(original_json_bytes)
            if not had_backup:
                backup.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    _notify(progress, "done", f"{instance} 已装上 Fabric {loader_version}")
    return LoaderReport(version_id=instance, loader="fabric", downloads=report)


def detach_loader(layout: GameLayout, mc_version: str) -> bool:
    """卸载加载器：把版本 JSON 还原成备份。"""
    json_path = layout.version_json_path(mc_version)
    backup = json_path.with_name(json_path.name + BACKUP_SUFFIX)
    if not backup.is_file():
        return False
    json_path.write_text(backup.read_text(encoding="utf-8"), encoding="utf-8")
    backup.unlink(missing_ok=True)
    return True


def detach_fabric(layout: GameLayout, mc_version: str) -> bool:
    return detach_loader(layout, mc_version)


# --------------------------------------------------------------------------- #
# NeoForge：版本列表走 BMCLAPI 的专用接口（和 HMCL 一样）
# --------------------------------------------------------------------------- #


def _neoforge_mc_version(version: str) -> str | None:
    """从 NeoForge 版本号反推对应的 MC 版本（移植 HMCL 的解析规则）。"""
    try:
        first = version.index(".")
        second = version.index(".", first + 1)
        major = int(version[:first])
        if major == 0:  # 快照版
            return version[first + 1 : second]
        if major >= 26:
            third = version.find(".", second + 1)
            if third < 0:
                return None
            ver = version[:second] if int(version[second + 1 : third]) == 0 else version[:third]
            plus = version.find("+")
            return ver if plus < 0 else f"{ver}-{version[plus + 1:]}"
        ver = version[:first] if int(version[first + 1 : second]) == 0 else version[:second]
        return "1." + ver
    except ValueError:
        return None


def neoforge_versions(fetcher: Fetcher, mc_version: str) -> list[str]:
    """列 NeoForge 版本：先 BMCLAPI 专用接口，失败再用官方 maven API。"""
    fetcher_sources = getattr(fetcher, "sources", None) or ()
    only_official = (
        len(fetcher_sources) == 1
        and getattr(fetcher_sources[0], "name", "") == "official"
    )
    only_mirror = (
        len(fetcher_sources) == 1
        and getattr(fetcher_sources[0], "name", "") == "bmclapi"
    )
    official_urls = [
        (
            NEOFORGE_VERSIONS_API,
            "official",
        ),
    ]
    if mc_version == "1.20.1":
        official_urls.append(
            (
                NEOFORGE_LEGACY_FORGE_API,
                "official_forge",
            )
        )
    # BMCLAPI 会把 maven.neoforged.net 改写成 /maven/api/maven/... 导致 404，
    # 所以官方 API 必须用直连官方的 Fetcher。
    try:
        official_fetcher = replace(fetcher, sources=(OFFICIAL,))
    except TypeError:
        official_fetcher = fetcher
    sources: list[tuple[str, str, Fetcher]] = []
    if not only_official:
        sources.append((f"{BMCLAPI_ROOT}/neoforge/list/{mc_version}", "bmcl", fetcher))
    if not only_mirror:
        for url, kind in official_urls:
            sources.append((url, kind, official_fetcher))
    last_error: Exception | None = None
    errors: list[str] = []
    had_empty = False
    for url, kind, active_fetcher in sources:
        try:
            raw = active_fetcher.get_bytes(url, label="NeoForge 版本列表", ttl=600)
        except Exception as exc:  # noqa: BLE001 - 单个源网络异常都换下一个
            last_error = exc
            errors.append(f"{type(exc).__name__}: {exc}")
            continue
        try:
            data = json.loads(raw)
        except json.JSONDecodeError as exc:
            last_error = exc
            errors.append(f"{type(exc).__name__}: {exc}")
            continue
        items: list[str] = []
        if kind == "bmcl" and isinstance(data, list):
            items = [
                str(item["version"])
                for item in data
                if isinstance(item, dict) and item.get("version")
            ]
        elif kind == "official" and isinstance(data, dict):
            items = [
                str(version)
                for version in (data.get("versions") or [])
                if isinstance(version, str) and _neoforge_mc_version(version) == mc_version
            ]
        elif kind == "official_forge" and isinstance(data, dict):
            prefix = mc_version + "-"
            for version in data.get("versions") or []:
                if not isinstance(version, str) or not version:
                    continue
                if version.startswith(prefix):
                    items.append(version[len(prefix) :])
                elif _neoforge_mc_version(version) == mc_version:
                    items.append(version)
                elif re.match(r"^\d+\.\d+", version):
                    # 1.20.1 的 net.neoforged:forge 坐标本身就是 47.x 形式
                    items.append(version)
        stable = [v for v in items if "beta" not in v and "alpha" not in v]
        candidates = stable or items
        if candidates:
            return sorted(set(candidates), key=_version_sort_key)
        had_empty = True
    if had_empty and not errors:
        raise LoaderUnsupportedError(f"NeoForge 不支持 MC {mc_version}")
    raise LoaderInstallError(f"查不到 NeoForge 版本（MC {mc_version}）：{last_error}")


def latest_neoforge(fetcher: Fetcher, mc_version: str) -> str:
    versions = neoforge_versions(fetcher, mc_version)
    if not versions:
        raise LoaderInstallError(f"MC {mc_version} 没有可用的 NeoForge")
    return versions[-1]


# --------------------------------------------------------------------------- #
# 加载器支持的游戏版本目录（带磁盘缓存兜底 + 内存去重）
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class LoaderSupportResult:
    kind: str
    mc_version: str
    status: str  # "supported" | "unsupported" | "unknown"
    stale: bool = False
    error: str = ""


def _support_fetcher(fetcher: Fetcher) -> Fetcher:
    """给支持目录查询用的轻量 Fetcher：短超时、不重试太多次。"""
    try:
        return replace(
            fetcher,
            timeout=min(getattr(fetcher, "timeout", 8.0), 8.0),
            retries=1,
        )
    except TypeError:
        # 测试里的非 dataclass 桩对象
        return fetcher


def _fetch_bytes_with_meta(
    fetcher: Fetcher,
    url: str,
    *,
    label: str = "",
    ttl: float = 0.0,
    allow_stale: bool = False,
) -> tuple[bytes, bool]:
    getter = getattr(fetcher, "get_bytes_with_meta", None)
    if callable(getter):
        return getter(url, label=label, ttl=ttl, allow_stale=allow_stale)
    return fetcher.get_bytes(url, label=label, ttl=ttl), False


def _source_mode_flags(fetcher: Fetcher) -> tuple[bool, bool]:
    sources = getattr(fetcher, "sources", None) or ()
    only_official = (
        len(sources) == 1 and getattr(sources[0], "name", "") == "official"
    )
    only_mirror = (
        len(sources) == 1 and getattr(sources[0], "name", "") == "bmclapi"
    )
    return only_official, only_mirror


def _parse_fabric_intermediary(raw: bytes) -> set[str]:
    data = json.loads(raw.decode("utf-8"))
    versions: set[str] = set()
    if not isinstance(data, list):
        return versions
    for item in data:
        if not isinstance(item, dict):
            continue
        value = item.get("version")
        if value is None:
            continue
        text = str(value).strip()
        if text:
            versions.add(text)
    return versions


def _parse_forge_mc_list(raw: bytes) -> set[str]:
    data = json.loads(raw.decode("utf-8"))
    if not isinstance(data, list):
        return set()
    return {
        item.strip()
        for item in data
        if isinstance(item, str) and item.strip()
    }


def _parse_forge_promotions(raw: bytes) -> set[str]:
    data = json.loads(raw.decode("utf-8"))
    if not isinstance(data, dict):
        return set()
    promos = data.get("promos", {})
    if not isinstance(promos, dict):
        return set()
    versions: set[str] = set()
    for key in promos:
        if not isinstance(key, str):
            continue
        if key.endswith("-recommended") or key.endswith("-latest") or "-" in key:
            prefix = key.rsplit("-", 1)[0].strip()
            if prefix:
                versions.add(prefix)
    return versions


def _parse_forge_maven_metadata(raw: bytes) -> set[str]:
    text = raw.decode("utf-8", "replace")
    versions: set[str] = set()
    for match in re.finditer(r"<version>([^<]+)</version>", text):
        value = match.group(1).strip()
        if not value:
            continue
        if "-" in value:
            value = value.split("-", 1)[0].strip()
        if value:
            versions.add(value)
    return versions


def _parse_neoforge_versions_api(raw: bytes) -> set[str]:
    data = json.loads(raw.decode("utf-8"))
    if not isinstance(data, dict):
        return set()
    versions: set[str] = set()
    for value in data.get("versions") or []:
        if not isinstance(value, str):
            continue
        mc = _neoforge_mc_version(value)
        if mc:
            versions.add(mc)
    return versions


def _parse_neoforge_maven_metadata(raw: bytes) -> set[str]:
    text = raw.decode("utf-8", "replace")
    versions: set[str] = set()
    for match in re.finditer(r"<version>([^<]+)</version>", text):
        value = match.group(1).strip()
        if not value:
            continue
        mc = _neoforge_mc_version(value)
        if mc:
            versions.add(mc)
    return versions


def _parse_neoforge_legacy_versions(raw: bytes) -> set[str]:
    data = json.loads(raw.decode("utf-8"))
    if not isinstance(data, dict):
        return set()
    versions: set[str] = set()
    for value in data.get("versions") or []:
        if not isinstance(value, str):
            continue
        text = value.strip()
        if not text:
            continue
        if text.startswith("47."):
            versions.add("1.20.1")
            continue
        if "-" in text:
            prefix = text.split("-", 1)[0].strip()
            if re.fullmatch(r"\d+\.\d+(?:\.\d+)?", prefix):
                versions.add(prefix)
                continue
        mc = _neoforge_mc_version(text)
        if mc:
            versions.add(mc)
    return versions


def _try_support_candidates(
    candidates: Sequence[tuple[str, Fetcher, Callable[[bytes], set[str]]]],
    *,
    ttl: float,
    allow_stale: bool,
    label: str,
) -> tuple[frozenset[str], bool]:
    """先按优先级新鲜拉取；全部失败且允许时再按同一顺序读旧磁盘缓存。"""
    last_exc: Exception | None = None
    for url, active_fetcher, parser in candidates:
        try:
            raw, _stale = _fetch_bytes_with_meta(
                active_fetcher,
                url,
                label=label,
                ttl=ttl,
                allow_stale=False,
            )
            values = parser(raw)
        except Exception as exc:  # noqa: BLE001 - 换下一个候选源
            last_exc = exc
            continue
        if values:
            return frozenset(values), False

    if allow_stale:
        for url, active_fetcher, parser in candidates:
            reader = getattr(active_fetcher, "_cache_read_stale", None)
            if not callable(reader):
                continue
            try:
                raw = reader(url)
            except Exception:  # noqa: BLE001
                raw = None
            if raw is None:
                continue
            try:
                values = parser(raw)
            except Exception as exc:  # noqa: BLE001
                last_exc = exc
                continue
            if values:
                return frozenset(values), True

    raise LoaderInstallError(f"拿不到 {label}：{last_exc or '空结果'}")


def supported_mc_versions(
    fetcher: Fetcher,
    kind: str,
    *,
    ttl: float = LOADER_SUPPORT_TTL,
    allow_stale: bool = True,
) -> tuple[frozenset[str], bool]:
    """返回 ``(该加载器支持的 MC 版本集合, 是否来自过期磁盘缓存)``。"""
    if kind not in ("fabric", "forge", "neoforge"):
        raise LoaderInstallError(f"未知的加载器类型：{kind}")

    sf = _support_fetcher(fetcher)
    only_official, only_mirror = _source_mode_flags(sf)

    if kind == "fabric":
        candidates = [
            (FABRIC_INTERMEDIARY_URL, sf, _parse_fabric_intermediary),
        ]
        return _try_support_candidates(
            candidates,
            ttl=ttl,
            allow_stale=allow_stale,
            label="Fabric 支持版本列表",
        )

    if kind == "forge":
        maven_meta = f"{FORGE_MAVEN}/net/minecraftforge/forge/maven-metadata.xml"
        if only_official:
            candidates = [
                (FORGE_PROMOTIONS, sf, _parse_forge_promotions),
                (maven_meta, sf, _parse_forge_maven_metadata),
            ]
        elif only_mirror:
            candidates = [
                (FORGE_MC_LIST_URL, sf, _parse_forge_mc_list),
                (maven_meta, sf, _parse_forge_maven_metadata),
            ]
        else:
            candidates = [
                (FORGE_MC_LIST_URL, sf, _parse_forge_mc_list),
                (FORGE_PROMOTIONS, sf, _parse_forge_promotions),
                (maven_meta, sf, _parse_forge_maven_metadata),
            ]
        return _try_support_candidates(
            candidates,
            ttl=ttl,
            allow_stale=allow_stale,
            label="Forge 支持版本列表",
        )

    # ---- NeoForge ----
    if only_mirror:
        raise LoaderInstallError("仅镜像模式不提供 NeoForge 全量版本列表")

    try:
        official_fetcher = replace(sf, sources=(OFFICIAL,))
    except TypeError:
        official_fetcher = sf

    main_candidates = [
        (NEOFORGE_VERSIONS_API, official_fetcher, _parse_neoforge_versions_api),
        (
            NEOFORGE_MAVEN_METADATA_URL,
            official_fetcher,
            _parse_neoforge_maven_metadata,
        ),
    ]
    main_versions, stale = _try_support_candidates(
        main_candidates,
        ttl=ttl,
        allow_stale=allow_stale,
        label="NeoForge 支持版本列表",
    )
    versions = set(main_versions)
    # 历史 1.20.1（net.neoforged:forge）合并；主列表已成功后即使 legacy
    # 接口抖动也保底把 1.20.1 算作支持，避免误判。
    try:
        raw, _legacy_stale = _fetch_bytes_with_meta(
            official_fetcher,
            NEOFORGE_LEGACY_FORGE_API,
            label="NeoForge 1.20.1 版本列表",
            ttl=ttl,
            allow_stale=True,
        )
        legacy_versions = _parse_neoforge_legacy_versions(raw)
    except Exception:  # noqa: BLE001 - 主列表已成功，legacy 抖动只保底
        versions.add("1.20.1")
    else:
        if legacy_versions:
            versions.update(legacy_versions)
        else:
            versions.add("1.20.1")
    return frozenset(versions), stale


def _check_neoforge_bmcl_single(
    fetcher: Fetcher,
    mc_version: str,
    *,
    ttl: float = LOADER_SUPPORT_TTL,
    allow_stale: bool = True,
) -> LoaderSupportResult:
    """BMCLAPI 的 NeoForge 单版本列表。"""
    sf = _support_fetcher(fetcher)
    url = f"{BMCLAPI_ROOT}/neoforge/list/{mc_version}"
    raw, stale = _fetch_bytes_with_meta(
        sf,
        url,
        label=f"NeoForge 版本列表（{mc_version}）",
        ttl=ttl,
        allow_stale=allow_stale,
    )
    data = json.loads(raw.decode("utf-8"))
    if not isinstance(data, list):
        raise LoaderInstallError("BMCLAPI NeoForge 接口返回格式异常")
    return LoaderSupportResult(
        "neoforge",
        mc_version,
        "supported" if len(data) > 0 else "unsupported",
        stale=stale,
    )


def check_loader_support(
    fetcher: Fetcher,
    kind: str,
    mc_version: str,
    *,
    ttl: float = LOADER_SUPPORT_TTL,
    allow_stale: bool = True,
) -> LoaderSupportResult:
    mc = str(mc_version or "").strip()
    if not mc or mc == "?":
        return LoaderSupportResult(kind, mc, "unknown", error="无法识别游戏版本")

    last_exc: Exception | None = None
    try:
        versions, stale = supported_mc_versions(
            fetcher, kind, ttl=ttl, allow_stale=allow_stale
        )
    except Exception as exc:  # noqa: BLE001 - 全量目录失败，下面尝试单版本回退
        last_exc = exc
        versions = None
        stale = False
    if versions is not None:
        return LoaderSupportResult(
            kind,
            mc,
            "supported" if mc in versions else "unsupported",
            stale=stale,
        )

    if kind == "neoforge":
        only_official, _only_mirror = _source_mode_flags(fetcher)
        if not only_official:
            try:
                return _check_neoforge_bmcl_single(
                    fetcher, mc, ttl=ttl, allow_stale=allow_stale
                )
            except Exception as exc:  # noqa: BLE001
                last_exc = exc

    return LoaderSupportResult(kind, mc, "unknown", error=str(last_exc))


class LoaderSupportCache:
    """加载器支持信息的进程内缓存：目录级 + 单版本级 + single-flight 去重。"""

    def __init__(self, *, ttl: float = LOADER_SUPPORT_TTL):
        self.ttl = ttl
        self._catalogs: dict[tuple[str, str], tuple[frozenset[str], bool, float]] = {}
        self._per_mc: dict[
            tuple[str, str, str], tuple[LoaderSupportResult, float]
        ] = {}
        self._inflight: dict[tuple, threading.Event] = {}
        self._lock = threading.Lock()

    def _catalog_fresh(self, source_mode: str, kind: str) -> bool:
        with self._lock:
            entry = self._catalogs.get((source_mode, kind))
            return entry is not None and time.time() - entry[2] < self.ttl

    def peek(
        self, source_mode: str, kind: str, mc_version: str
    ) -> LoaderSupportResult | None:
        mc = str(mc_version or "").strip()
        if not mc or mc == "?":
            return None
        now = time.time()
        with self._lock:
            catalog = self._catalogs.get((source_mode, kind))
            if catalog is not None:
                versions, stale, stamp = catalog
                if now - stamp < self.ttl:
                    return LoaderSupportResult(
                        kind,
                        mc,
                        "supported" if mc in versions else "unsupported",
                        stale=stale,
                    )
            per_mc = self._per_mc.get((source_mode, kind, mc))
            if per_mc is not None:
                result, stamp = per_mc
                if now - stamp < self.ttl:
                    return result
        return None

    def _run_inflight(self, key: tuple, producer: Callable[[], object]) -> tuple:
        with self._lock:
            event = self._inflight.get(key)
            if event is None:
                event = threading.Event()
                self._inflight[key] = event
                leader = True
            else:
                leader = False
        if not leader:
            event.wait()
            outcome = getattr(event, "_gelauncher_outcome", None)
            if outcome is None:
                return ("error", "并发查询未返回结果")
            return outcome
        try:
            outcome = ("ok", producer())
        except Exception as exc:  # noqa: BLE001 - 调用方根据 outcome 处理
            outcome = ("error", f"{type(exc).__name__}: {exc}")
        with self._lock:
            # 结果挂在 Event 上，避免后续同 key 查询覆盖等待者结果
            event._gelauncher_outcome = outcome  # type: ignore[attr-defined]
            self._inflight.pop(key, None)
            event.set()
        return outcome

    def _single_mc(
        self,
        source_mode: str,
        fetcher: Fetcher,
        kind: str,
        mc: str,
        *,
        ttl: float,
    ) -> LoaderSupportResult:
        key = ("per_mc", source_mode, kind, mc)

        def producer() -> LoaderSupportResult:
            try:
                result = _check_neoforge_bmcl_single(
                    fetcher, mc, ttl=ttl, allow_stale=True
                )
            except Exception as exc:  # noqa: BLE001
                result = LoaderSupportResult(
                    kind, mc, "unknown", error=str(exc)
                )
            # 瞬时网络失败（unknown）不缓存，避免网络恢复后长时间不自动重试
            if result.status != "unknown":
                with self._lock:
                    self._per_mc[(source_mode, kind, mc)] = (result, time.time())
            return result

        outcome = self._run_inflight(key, producer)
        if outcome[0] == "error":
            return LoaderSupportResult(kind, mc, "unknown", error=str(outcome[1]))
        return outcome[1]

    def check(
        self,
        source_mode: str,
        fetcher: Fetcher,
        kind: str,
        mc_version: str,
        *,
        force_refresh: bool = False,
    ) -> LoaderSupportResult:
        mc = str(mc_version or "").strip()
        if not mc or mc == "?":
            return LoaderSupportResult(kind, mc, "unknown", error="无法识别游戏版本")

        if not force_refresh:
            hit = self.peek(source_mode, kind, mc)
            if hit is not None:
                return hit

        if force_refresh:
            with self._lock:
                self._catalogs.pop((source_mode, kind), None)
                self._per_mc.pop((source_mode, kind, mc), None)
            ttl = 0.0
        else:
            ttl = self.ttl

        if kind == "neoforge" and source_mode == "mirror":
            return self._single_mc(source_mode, fetcher, kind, mc, ttl=ttl)

        key = ("catalog", source_mode, kind)

        def catalog_producer() -> tuple[frozenset[str], bool]:
            versions, stale = supported_mc_versions(
                fetcher, kind, ttl=ttl, allow_stale=True
            )
            with self._lock:
                self._catalogs[(source_mode, kind)] = (
                    versions,
                    stale,
                    time.time(),
                )
            return versions, stale

        outcome = self._run_inflight(key, catalog_producer)
        if outcome[0] == "ok":
            versions, stale = outcome[1]
            return LoaderSupportResult(
                kind,
                mc,
                "supported" if mc in versions else "unsupported",
                stale=stale,
            )

        if kind == "neoforge" and source_mode != "official":
            return self._single_mc(source_mode, fetcher, kind, mc, ttl=ttl)
        return LoaderSupportResult(kind, mc, "unknown", error=str(outcome[1]))

    def preload(
        self,
        source_mode: str,
        fetcher: Fetcher,
        kinds: Sequence[str] = LOADER_ORDER,
    ) -> dict[str, bool]:
        todo = []
        for kind in kinds:
            if source_mode == "mirror" and kind == "neoforge":
                continue
            if self._catalog_fresh(source_mode, kind):
                continue
            todo.append(kind)

        results: dict[str, bool] = {}
        for kind in kinds:
            if source_mode == "mirror" and kind == "neoforge":
                continue
            if kind not in todo:
                results[kind] = True
        if not todo:
            return results

        def worker(kind: str) -> tuple[str, bool]:
            def producer() -> tuple[frozenset[str], bool]:
                versions, stale = supported_mc_versions(
                    fetcher, kind, ttl=self.ttl, allow_stale=True
                )
                with self._lock:
                    self._catalogs[(source_mode, kind)] = (
                        versions,
                        stale,
                        time.time(),
                    )
                return versions, stale

            outcome = self._run_inflight(
                ("catalog", source_mode, kind), producer
            )
            return kind, outcome[0] == "ok"

        try:
            pool = concurrent.futures.ThreadPoolExecutor(max_workers=len(todo))
            futures = [pool.submit(worker, kind) for kind in todo]
            try:
                for future in concurrent.futures.as_completed(futures):
                    try:
                        kind, ok = future.result()
                    except Exception:  # noqa: BLE001
                        continue
                    results[kind] = ok
            finally:
                pool.shutdown(wait=False)
        except Exception:  # noqa: BLE001 - 线程都起不来时退化为串行
            for kind in todo:
                kind2, ok = worker(kind)
                results[kind2] = ok
        return results

    def invalidate(self, source_mode: str | None = None) -> None:
        with self._lock:
            if source_mode is None:
                self._catalogs.clear()
                self._per_mc.clear()
                return
            for key in [k for k in self._catalogs if k[0] == source_mode]:
                self._catalogs.pop(key, None)
            for key in [k for k in self._per_mc if k[0] == source_mode]:
                self._per_mc.pop(key, None)


def _new_version_dir(layout: GameLayout, before: set[str]) -> str:
    after = set(layout.installed_versions())
    new = after - before
    if len(new) == 1:
        return new.pop()
    if not new:
        raise LoaderInstallError("installer 跑完了，但没生成新的版本目录")
    raise LoaderInstallError(f"installer 生成了多个版本目录：{', '.join(sorted(new))}")


def _absorb_generated_version(
    layout: GameLayout, instance: str, generated: str, *, loader: str
) -> None:
    """把 installer 生成的那个版本合并进实例，然后删掉生成目录。"""
    import shutil

    generated_dir = layout.version_dir(generated)
    json_path = layout.version_json_path(generated)
    if not json_path.is_file():
        raise LoaderInstallError(f"installer 没写出 {generated}.json")
    patch = json.loads(json_path.read_text(encoding="utf-8-sig"))

    # 老版本（如 1.12.2）会生成一个独立的可执行 jar，搬到实例目录里
    if patch.get("jar"):
        source = generated_dir / f"{patch['jar']}.jar"
        if source.is_file():
            target_name = f"{instance}-{loader}"
            shutil.copy2(source, layout.version_dir(instance) / f"{target_name}.jar")
            patch["jar"] = target_name

    _merge_loader_json(layout, instance, patch, loader=loader)
    if generated != instance:
        shutil.rmtree(generated_dir, ignore_errors=True)


def _ensure_vanilla_shim(layout: GameLayout, instance: str, actual: str) -> bool:
    """Forge/NeoForge installer 需要"以真实版本号命名"的原版目录。

    实例名和版本号不一样时（例如实例 "生存服" 对应 1.21.8），临时建一个
    ``versions/1.21.8/`` 让 installer 能找到原版；返回 True 表示这个目录是临时建的。
    """
    import os
    import shutil

    if layout.version_dir(actual).exists():
        return False
    source_json = layout.version_json_path(instance)
    data = json.loads(source_json.read_text(encoding="utf-8-sig"))
    data["id"] = actual
    data.pop("clientVersion", None)
    data.pop("_geLoader", None)
    layout.version_dir(actual).mkdir(parents=True, exist_ok=True)
    layout.version_json_path(actual).write_text(
        json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    source_jar = layout.version_jar_path(instance)
    if source_jar.is_file():
        target_jar = layout.version_jar_path(actual)
        try:
            os.link(source_jar, target_jar)
        except OSError:
            shutil.copy2(source_jar, target_jar)
    return True


def _drop_vanilla_shim(layout: GameLayout, actual: str) -> None:
    import shutil

    shutil.rmtree(layout.version_dir(actual), ignore_errors=True)


def _loader_library_artifacts(library, env: Environment):
    """返回该库实际需要下载的文件：纯 native 库只下 native classifier，不造主 jar。"""
    if library.artifact is None and library.natives:
        native, _classifier = libraries.native_artifact(library, env)
        return [native] if native is not None else []
    artifact = library.artifact or libraries.synthetic_artifact(library)
    result = [artifact] if artifact is not None else []
    if library.natives:
        native, _classifier = libraries.native_artifact(library, env)
        if native is not None and native is not artifact:
            result.append(native)
    return result


def _mirrored_library_jobs(
    layout: GameLayout, version: VersionJson, env: Environment
) -> list[DownloadJob]:
    """和 _library_jobs 一样，但每个库都带多源回退（官方 → BMCLAPI → 腾讯 → Central）。"""
    from .forge_processors import _artifact_urls

    jobs: list[DownloadJob] = []
    for library in version.libraries:
        if not allow(library.rules, env):
            continue
        for artifact in _loader_library_artifacts(library, env):
            relative = libraries.artifact_relative_path(library, artifact)
            jobs.append(
                DownloadJob(
                    urls=_artifact_urls(artifact.url, relative),
                    destination=layout.libraries_dir / relative,
                    sha1=artifact.sha1,
                    size=artifact.size,
                    label=relative,
                )
            )
    return jobs


def _library_jobs(
    layout: GameLayout, version: VersionJson, env: Environment
) -> list[DownloadJob]:
    jobs: list[DownloadJob] = []
    for library in version.libraries:
        if not allow(library.rules, env):
            continue
        for artifact in _loader_library_artifacts(library, env):
            relative = libraries.artifact_relative_path(library, artifact)
            urls = [artifact.url] if artifact.url else []
            if not urls:
                base = library.url or FABRIC_MAVEN
                urls = [f"{base.rstrip('/')}/{relative}"]
            jobs.append(
                DownloadJob(
                    urls=urls,
                    destination=layout.libraries_dir / relative,
                    sha1=artifact.sha1,
                    size=artifact.size,
                    label=relative,
                )
            )
    return jobs


# --------------------------------------------------------------------------- #
# Fabric：installer 方式（备用，需要能访问 maven.fabricmc.net）
# --------------------------------------------------------------------------- #


def _install_fabric_via_installer(
    layout: GameLayout,
    mc_version: str,
    loader_version: str,
    *,
    fetcher: Fetcher,
    java: JavaRuntime | None,
    progress: ProgressHook | None,
) -> LoaderReport:
    installer_version, installer_url = latest_fabric_installer(fetcher)
    cache_dir = layout.root / "launcher" / "installers"
    cache_dir.mkdir(parents=True, exist_ok=True)
    installer_path = cache_dir / f"fabric-installer-{installer_version}.jar"
    _notify(progress, "download", f"下载 fabric-installer {installer_version}…")
    _download_installer(fetcher, [installer_url], installer_path, installer_path.name)

    java = java or find_java(None)
    _notify(progress, "install", f"运行 Fabric installer（Java {java.major}）…")
    output = run_installer(
        java,
        installer_path,
        [
            "client",
            "-dir",
            str(layout.root),
            "-mcversion",
            mc_version,
            "-loader",
            loader_version,
            "-noprofile",
        ],
        cwd=layout.root,
        on_line=lambda line: _notify(progress, "log", line),
    )
    version_id = fabric_version_id(mc_version, loader_version)
    verify_installed(layout, version_id, mc_version)
    return LoaderReport(
        version_id=version_id,
        loader="fabric",
        installer_path=installer_path,
        installer_output=output,
    )


# --------------------------------------------------------------------------- #
# Forge
# --------------------------------------------------------------------------- #


def seed_install_profile_libraries(
    fetcher: Fetcher,
    layout: GameLayout,
    installer_path: Path,
    *,
    progress: ProgressHook | None = None,
    cancel=None,
) -> tuple[int, list[tuple[str, str]]]:
    """把 installer 里列到的库先下好（``install_profile.json`` + ``version.json``）。

    为什么需要这一步（实测）：Forge/NeoForge installer 自己的 HTTP 客户端不认
    ``--mirror``（或跟随 BMCLAPI 的 302 后被 403），会直连 maven.neoforged.net 超时；
    另外 ``version.json`` 里的早期加载库（earlydisplay 之类）不在 install_profile 里，
    只预下载 profile 那部分仍会失败。先把两份清单里的文件按 sha1 备好，
    installer 会"File exists: Checksum validated"直接跳过。
    """
    import zipfile

    try:
        with zipfile.ZipFile(installer_path) as archive:
            profile = json.loads(archive.read("install_profile.json").decode("utf-8-sig"))
            try:
                version = json.loads(archive.read("version.json").decode("utf-8-sig"))
            except KeyError:
                ver_info = profile.get("versionInfo")
                if isinstance(ver_info, dict):
                    version = ver_info
                elif isinstance(ver_info, str) and ver_info.strip():
                    version = json.loads(ver_info)
                else:
                    version = {}
    except (KeyError, zipfile.BadZipFile) as exc:
        raise LoaderInstallError(f"读不了 installer 的 install_profile.json：{exc}") from exc

    entries: list[dict] = []
    entries.extend(profile.get("libraries") or [])
    entries.extend(version.get("libraries") or [])

    jobs: list[DownloadJob] = []
    seen: set[str] = set()
    for entry in entries:
        artifact = (entry.get("downloads") or {}).get("artifact") or {}
        path = artifact.get("path")
        url = artifact.get("url")
        if not path or not url or path in seen:
            continue
        seen.add(path)
        urls = [url]
        # NeoForge 官方 maven 从这台机器连不上，镜像（BMCLAPI）也缺早期库，
        # HMCL 用的是 neoforged.forgecdn.net，实测 0.6s 就有文件。
        if "maven.neoforged.net/" in url:
            urls.append(url.replace("https://maven.neoforged.net/", NEOFORGED_CDN))
        # installer 里混着 maven central 的坐标（asm / guava / gson…）。
        # BMCLAPI 在并发预下载时会握手超时，多挂一个腾讯 maven 镜像兜底（实测 0.4s）。
        if "maven.neoforged.net" in url and "net/neoforged" not in path:
            urls.append(f"{MAVEN_CENTRAL_MIRROR}/{path}")
        jobs.append(
            DownloadJob(
                urls=urls,
                destination=layout.libraries_dir / path,
                sha1=artifact.get("sha1"),
                size=artifact.get("size"),
                label=path,
            )
        )
    if not jobs:
        return 0, []
    _notify(progress, "seed", f"预下载 installer 需要的 {len(jobs)} 个库…")
    should_stop = cancel.cancelled if cancel else None
    report = fetcher.download_all(jobs, should_stop=should_stop)
    if report.failures:
        # 镜像偶尔握手超时，失败的再补一轮（installer 自己重试的话会直接连官方域名）
        failed = {name for name, _ in report.failures}
        retry_jobs = [job for job in jobs if job.label in failed]
        if retry_jobs:
            again = fetcher.download_all(retry_jobs, should_stop=should_stop)
            still_failed = {name for name, _ in again.failures}
            report.failures = [item for item in report.failures if item[0] in still_failed]
            report.downloaded += again.downloaded
            report.skipped += again.skipped
    return report.downloaded + report.skipped, report.failures


def _has_processors(installer_path: Path) -> bool:
    """installer 里有没有 processors 流程（有就能绕开 installer 命令行）。"""
    try:
        from .forge_processors import read_profile

        return bool(read_profile(installer_path).processors)
    except Exception:  # noqa: BLE001 - 读不了就当没有，退回命令行方式
        return False


def _attach_via_processors(
    layout: GameLayout,
    instance: str,
    actual: str,
    installer_path: Path,
    *,
    loader: str,
    fetcher: Fetcher,
    java: JavaRuntime | None,
    progress: ProgressHook | None = None,
    cancel=None,
) -> None:
    """跑 processors，把产出的版本 JSON 合并进实例，并下载加载器库。

    合并和下载是一体的：中途失败必须把实例 JSON 恢复原样，
    否则会留下"指向加载器但库不全"的半坏实例。
    """
    from .forge_processors import (
        ProcessorError,
        artifact_relative_path,
        install_with_processors,
        read_profile,
    )

    profile = read_profile(installer_path)
    java_path = None
    if profile.processors:
        runtime = _resolve_loader_java(layout, instance, java)
        java_path = runtime.path
    patch = install_with_processors(
        layout,
        instance,
        actual,
        installer_path,
        fetcher=fetcher,
        java=java_path,
        progress=progress,
        cancel=cancel,
    )

    json_path = layout.version_json_path(instance)
    original = json_path.read_bytes() if json_path.is_file() else None
    try:
        raw = _merge_loader_json(layout, instance, patch, loader=loader)

        merged = VersionJson.from_dict(raw, f"merged({instance})")
        env = Environment()
        jobs = _mirrored_library_jobs(layout, merged, env)
        _notify(progress, "libraries", f"下载 {len(jobs)} 个加载器库…")
        report = fetcher.download_all(
            jobs, should_stop=(cancel.cancelled if cancel else None)
        )

        # 实例自带的库（例如 OptiFine）可能不在标准 Maven，失败可以容忍；
        # 但加载器自己的库（patch 里的客户端适用非 native 库）缺了就是坏安装，必须报错。
        from .models import Library as _Library

        critical: list[str] = []
        for entry in patch.get("libraries") or []:
            if entry.get("clientreq") is False:
                continue
            artifact_dict = (entry.get("downloads") or {}).get("artifact") or {}
            if entry.get("natives") and not artifact_dict:
                continue
            try:
                lib_obj = _Library.from_dict(entry)
                if not allow(lib_obj.rules, env):
                    continue
            except Exception:  # noqa: BLE001
                pass
            path = artifact_dict.get("path")
            if not path:
                try:
                    path = artifact_relative_path(str(entry.get("name") or ""))
                except Exception:  # noqa: BLE001
                    path = ""
            if path:
                critical.append(path)
        missing = [
            item for item in critical if not (layout.libraries_dir / item).is_file()
        ]
        if missing:
            raise LoaderInstallError(
                "加载器库缺失：\n  " + "\n  ".join(missing[:8])
            )
        if not report.ok:
            _notify(
                progress,
                "libraries",
                f"[警告] {len(report.failures)} 个实例自带的库没下载成功（启动时会再检查）："
                + "、".join(name for name, _reason in report.failures[:5]),
            )
    except Exception:
        if original is not None:
            try:
                json_path.write_bytes(original)
            except OSError:
                pass
        raise


def _validate_loader_version(value: str, label: str) -> str:
    text = str(value or "").strip()
    if not re.fullmatch(r"[0-9A-Za-z._+\-]+", text):
        raise LoaderInstallError(f"{label} 版本号不合法：{value!r}")
    return text


def install_forge(
    layout: GameLayout,
    instance: str,
    *,
    forge_version: str | None = None,
    fetcher: Fetcher | None = None,
    java: JavaRuntime | None = None,
    progress: ProgressHook | None = None,
    use_mirror: bool = True,
    attach: bool = True,
    cancel=None,
) -> LoaderReport:
    fetcher = _prefer_mirror(fetcher or Fetcher(sources=DEFAULT_SOURCES))
    fetcher = _ensure_cache(fetcher, layout)
    require_vanilla(layout, instance)
    actual = layout.actual_version(instance)
    _raise_if_cancelled(cancel)
    if attach:
        _require_no_other_loader(layout, instance, "forge")

    _notify(progress, "resolve", f"查 Forge 版本（MC {actual}）…")
    forge_version = _validate_loader_version(
        forge_version or forge_version_for(fetcher, actual), "Forge"
    )
    coordinate = (
        forge_version
        if forge_version.startswith(actual + "-")
        else f"{actual}-{forge_version}"
    )

    cache_dir = layout.root / "launcher" / "installers"
    cache_dir.mkdir(parents=True, exist_ok=True)
    installer_name = f"forge-{coordinate}-installer.jar"
    installer_path = cache_dir / installer_name

    sources = getattr(fetcher, "sources", None) or ()
    only_official = (
        len(sources) == 1 and getattr(sources[0], "name", "") == "official"
    )

    def _forge_urls(coord: str, name: str) -> list[str]:
        urls = [f"{FORGE_MAVEN}/net/minecraftforge/forge/{coord}/{name}"]
        if not only_official:
            urls.append(f"{BMCLAPI_ROOT}/maven/net/minecraftforge/forge/{coord}/{name}")
        return urls

    download_urls = _forge_urls(coordinate, installer_name)
    if not coordinate.endswith(f"-{actual}"):
        alt_coord = f"{coordinate}-{actual}"
        alt_name = f"forge-{alt_coord}-installer.jar"
        download_urls.extend(_forge_urls(alt_coord, alt_name))
    _notify(progress, "download", f"下载 {installer_name}…")
    _call_download_installer(
        fetcher,
        download_urls,
        installer_path,
        installer_name,
        cancel,
    )

    # installer / processors 都要求有一个以真实版本号命名的原版目录
    created_shim = _ensure_vanilla_shim(layout, instance, actual)
    try:
        # 优先用 install_profile 安装：自己下库、自己合并版本 JSON，不依赖 installer 联网。
        # 老 Forge 没有 processors、只有 version.json，也走这条路（HMCL 的做法）。
        from .forge_processors import ProcessorError, read_profile

        profile_usable = True
        try:
            read_profile(installer_path)
        except Exception:  # noqa: BLE001 - 不是标准 installer，退回命令行
            profile_usable = False

        if profile_usable:
            _notify(progress, "processors", "用 install_profile 方式安装（不依赖 installer 命令行）…")
            try:
                _attach_via_processors(
                    layout,
                    instance,
                    actual,
                    installer_path,
                    loader="forge",
                    fetcher=fetcher,
                    java=java,
                    progress=progress,
                    cancel=cancel,
                )
            except (ProcessorError, LoaderInstallError, JavaError) as exc:
                _notify(
                    progress,
                    "processors",
                    f"profile 方式失败（{exc}），改试 installer 命令行兜底…",
                )
            else:
                if loader_of(layout, instance) != "forge":
                    raise LoaderInstallError("Forge 合并进实例失败")
                _notify(progress, "done", f"{instance} 已装上 Forge（{coordinate}）")
                return LoaderReport(
                    version_id=instance, loader="forge", installer_path=installer_path
                )

        return _install_forge_via_cli(
            layout,
            instance,
            actual,
            installer_path,
            coordinate,
            attach=attach,
            use_mirror=use_mirror,
            java=java,
            fetcher=fetcher,
            progress=progress,
            cancel=cancel,
            created_shim=created_shim,
        )
    finally:
        if created_shim:
            _drop_vanilla_shim(layout, actual)

def _install_forge_via_cli(
    layout: GameLayout,
    instance: str,
    actual: str,
    installer_path: Path,
    coordinate: str,
    *,
    attach: bool,
    use_mirror: bool,
    java: JavaRuntime | None,
    fetcher: Fetcher,
    progress: ProgressHook | None,
    cancel,
    created_shim: bool,
) -> LoaderReport:
    """兜底：调用官方 installer 命令行（老 installer 或 profile 解析失败时）。"""
    seeded, failures = seed_install_profile_libraries(
        fetcher, layout, installer_path, progress=progress, cancel=cancel
    )
    if failures:
        _notify(
            progress,
            "seed",
            f"[警告] {len(failures)} 个库预下载失败，交给 installer 自己重试："
            + ", ".join(name for name, _ in failures[:3]),
        )
    else:
        _notify(progress, "seed", f"{seeded} 个库已就位")

    java = _resolve_loader_java(layout, instance, java)
    args = ["--installClient", str(layout.root)]
    if use_mirror:
        # Forge installer 的 --mirror 会把库下载指到镜像，避免直连 maven.minecraftforge.net
        args += ["--mirror", BMCLAPI_MAVEN]
    ensure_launcher_profiles(layout)
    _notify(progress, "install", f"运行 Forge installer（Java {java.major}）…")
    output = run_installer(
        java,
        installer_path,
        args,
        cwd=layout.root,
        on_line=lambda line: _notify(progress, "log", line),
        cancel=cancel,
    )

    generated = forge_version_id(actual, coordinate)
    verify_installed(layout, generated, actual)
    if not attach:
        return LoaderReport(
            version_id=generated,
            loader="forge",
            installer_path=installer_path,
            installer_output=output,
        )

    _absorb_generated_version(layout, instance, generated, loader="forge")
    if loader_of(layout, instance) != "forge":
        raise LoaderInstallError("Forge 合并进实例失败")
    _notify(progress, "done", f"{instance} 已装上 Forge（{coordinate}）")
    return LoaderReport(
        version_id=instance,
        loader="forge",
        installer_path=installer_path,
        installer_output=output,
    )


def install_neoforge(
    layout: GameLayout,
    instance: str,
    *,
    neoforge_version: str | None = None,
    fetcher: Fetcher | None = None,
    java: JavaRuntime | None = None,
    progress: ProgressHook | None = None,
    use_mirror: bool = True,
    attach: bool = True,
    cancel=None,
) -> LoaderReport:
    fetcher = _prefer_mirror(fetcher or Fetcher(sources=DEFAULT_SOURCES))
    fetcher = _ensure_cache(fetcher, layout)
    require_vanilla(layout, instance)
    actual = layout.actual_version(instance)
    _raise_if_cancelled(cancel)
    if attach:
        _require_no_other_loader(layout, instance, "neoforge")

    _notify(progress, "resolve", f"查 NeoForge 版本（MC {actual}）…")
    version = _validate_loader_version(
        neoforge_version or latest_neoforge(fetcher, actual), "NeoForge"
    )

    cache_dir = layout.root / "launcher" / "installers"
    cache_dir.mkdir(parents=True, exist_ok=True)
    sources = getattr(fetcher, "sources", None) or ()
    only_official = (
        len(sources) == 1 and getattr(sources[0], "name", "") == "official"
    )
    legacy_forge = (
        actual == "1.20.1"
        or version.startswith("47.")
        or version.startswith("1.20.1-")
    )
    if legacy_forge:
        coord = version if version.startswith("1.20.1-") else f"1.20.1-{version}"
        installer_name = f"forge-{coord}-installer.jar"
        if only_official:
            download_urls = [
                f"{NEOFORGE_MAVEN}/net/neoforged/forge/{coord}/{installer_name}"
            ]
        else:
            download_urls = [
                f"{NEOFORGED_CDN}releases/net/neoforged/forge/{coord}/{installer_name}",
                f"{NEOFORGE_MAVEN}/net/neoforged/forge/{coord}/{installer_name}",
            ]
    else:
        installer_name = f"neoforge-{version}-installer.jar"
        if only_official:
            download_urls = [
                f"{NEOFORGE_MAVEN}/net/neoforged/neoforge/{version}/{installer_name}"
            ]
        else:
            download_urls = [
                f"{BMCLAPI_ROOT}/neoforge/version/{version}/download/installer.jar",
                f"{NEOFORGED_CDN}releases/net/neoforged/neoforge/{version}/{installer_name}",
                f"{NEOFORGE_MAVEN}/net/neoforged/neoforge/{version}/{installer_name}",
            ]
    installer_path = cache_dir / installer_name
    _notify(progress, "download", f"下载 {installer_name}…")
    _call_download_installer(
        fetcher,
        download_urls,
        installer_path,
        installer_name,
        cancel,
    )

    # installer / processors 都要求有一个以真实版本号命名的原版目录
    created_shim = _ensure_vanilla_shim(layout, instance, actual)
    try:
        if _has_processors(installer_path):
            _notify(progress, "processors", "用 processors 方式安装（不依赖 installer 命令行）…")
            try:
                _attach_via_processors(
                    layout,
                    instance,
                    actual,
                    installer_path,
                    loader="neoforge",
                    fetcher=fetcher,
                    java=java,
                    progress=progress,
                    cancel=cancel,
                )
            except (ProcessorError, JavaError) as exc:
                raise LoaderInstallError(f"NeoForge 安装失败：{exc}") from exc
            if loader_of(layout, instance) != "neoforge":
                raise LoaderInstallError("NeoForge 合并进实例失败")
            _notify(progress, "done", f"{instance} 已装上 NeoForge（{version}）")
            return LoaderReport(
                version_id=instance, loader="neoforge", installer_path=installer_path
            )

        try:
            java = _resolve_loader_java(layout, instance, java)
        except (LoaderInstallError, JavaError) as exc:
            if isinstance(exc, JavaError):
                raise LoaderInstallError(f"NeoForge 安装失败：{exc}") from exc
            raise
        # NeoForge installer 不认 --mirror，会直接连 maven.neoforged.net（实测超时），
        # 所以先把 install_profile 里的库用我们自己的下载器（带镜像/赛跑）备好。
        seeded, failures = seed_install_profile_libraries(
            fetcher, layout, installer_path, progress=progress, cancel=cancel
        )
        if failures:
            _notify(
                progress,
                "seed",
                f"[警告] {len(failures)} 个库预下载失败："
                + ", ".join(name for name, _ in failures[:3]),
            )
        else:
            _notify(progress, "seed", f"{seeded} 个库已就位")

        args = ["--installClient", str(layout.root)]
        if use_mirror:
            args += ["--mirror", BMCLAPI_MAVEN]
        before = set(layout.installed_versions())
        ensure_launcher_profiles(layout)
        _notify(progress, "install", f"运行 NeoForge installer（Java {java.major}）…")
        output = run_installer(
            java,
            installer_path,
            args,
            cwd=layout.root,
            on_line=lambda line: _notify(progress, "log", line),
            cancel=cancel,
        )

        generated = _new_version_dir(layout, before)
        verify_installed(layout, generated, actual)
        if not attach:
            return LoaderReport(
                version_id=generated,
                loader="neoforge",
                installer_path=installer_path,
                installer_output=output,
            )

        _absorb_generated_version(layout, instance, generated, loader="neoforge")
        if loader_of(layout, instance) != "neoforge":
            raise LoaderInstallError("NeoForge 合并进实例失败")
        _notify(progress, "done", f"{instance} 已装上 NeoForge（{version}）")
        return LoaderReport(
            version_id=instance,
            loader="neoforge",
            installer_path=installer_path,
            installer_output=output,
        )
    finally:
        if created_shim:
            _drop_vanilla_shim(layout, actual)


# --------------------------------------------------------------------------- #
# 公共
# --------------------------------------------------------------------------- #


def _fetch_installer_sha1(fetcher: Fetcher, urls: list[str]) -> str | None:
    """installer 必须校验 sha1：它接下来会被 java -jar 执行。"""
    for url in urls:
        try:
            raw = fetcher.get_bytes(url + ".sha1", label="installer 校验值", ttl=600)
        except Exception:  # noqa: BLE001 - 换下一个源
            continue
        token = raw.decode("utf-8", "replace").strip().split()
        if token and re.fullmatch(r"[0-9a-fA-F]{40}", token[0]):
            return token[0].lower()
    return None


def _download_job_with_cancel(fetcher: Fetcher, job: DownloadJob, cancel):
    should_stop = cancel.cancelled if cancel else None
    try:
        params = inspect.signature(fetcher.download).parameters
    except (TypeError, ValueError):
        params = {}
    if "should_stop" in params or any(
        item.kind == inspect.Parameter.VAR_KEYWORD for item in params.values()
    ):
        return fetcher.download(job, should_stop=should_stop)
    return fetcher.download(job)


def _download_installer(
    fetcher: Fetcher,
    urls: list[str],
    destination: Path,
    label: str,
    *,
    cancel=None,
) -> Path:
    from .net import DownloadError

    sha1 = _fetch_installer_sha1(fetcher, urls)
    try:
        report = _download_job_with_cancel(
            fetcher,
            DownloadJob(
                urls=urls,
                destination=destination,
                label=label,
                sha1=sha1,
            ),
            cancel,
        )
    except DownloadError as exc:
        raise LoaderInstallError(f"installer 下载失败：{exc}") from exc
    if not report.ok:
        raise LoaderInstallError(f"installer 下载失败：{report.failures}")
    if sha1:
        _VERIFIED_INSTALLERS.add(str(destination.resolve()))
    return destination


def _call_download_installer(
    fetcher: Fetcher,
    urls: list[str],
    destination: Path,
    label: str,
    cancel,
) -> Path:
    """兼容测试/旧调用里不接受 cancel 关键字的 _download_installer 桩。"""
    try:
        params = inspect.signature(_download_installer).parameters
    except (TypeError, ValueError):
        params = {}
    if "cancel" in params or any(
        item.kind == inspect.Parameter.VAR_KEYWORD for item in params.values()
    ):
        return _download_installer(
            fetcher, urls, destination, label, cancel=cancel
        )
    return _download_installer(fetcher, urls, destination, label)


def ensure_launcher_profiles(layout: GameLayout) -> None:
    """Forge installer 需要一个 launcher_profiles.json，缺了会直接报错退出。"""
    path = layout.root / "launcher_profiles.json"
    if path.is_file():
        return
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            '{"profiles":{},"settings":{},"version":3}', encoding="utf-8"
        )
    except OSError:
        pass

def run_installer(
    java: JavaRuntime,
    installer: Path,
    args: list[str],
    *,
    cwd: Path,
    timeout: int = INSTALLER_TIMEOUT,
    on_line: Callable[[str], None] | None = None,
    cancel=None,
) -> list[str]:
    """跑 installer，把输出逐行喂给回调，失败时抛出带尾部日志的异常。"""
    if str(installer.resolve()) not in _VERIFIED_INSTALLERS:
        # 没校验过的 jar 一律不执行；profile 安装不需要跑它
        raise LoaderInstallError(
            "installer 没有通过 sha1 校验，拒绝执行。\n"
            "如果这个版本没有可用的 sha1，只能使用 install_profile 方式安装。"
        )
    command = [str(java.path), "-jar", str(installer), *args]
    output: list[str] = []
    try:
        process = subprocess.Popen(
            command,
            cwd=str(cwd),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except OSError as exc:
        raise LoaderInstallError(f"启动 installer 失败：{exc}") from exc

    assert process.stdout is not None

    last_output = [time.monotonic()]

    def pump() -> None:
        for line in process.stdout:  # type: ignore[union-attr]
            text = line.rstrip("\r\n")
            output.append(text)
            last_output[0] = time.monotonic()
            if on_line is not None:
                on_line(text)

    thread = threading.Thread(target=pump, daemon=True)
    thread.start()
    watcher = None
    if cancel is not None:

        def _watch() -> None:
            while process.poll() is None:
                if cancel.wait(0.2):
                    process.kill()
                    return

        watcher = threading.Thread(target=_watch, daemon=True)
        watcher.start()
    # 除了总超时，还检测"长时间没有任何输出"：
    # installer 连不上 files.minecraftforge.net 时会静默挂着，白等十几分钟
    started = time.monotonic()
    returncode = None
    while True:
        returncode = process.poll()
        if returncode is not None:
            break
        now = time.monotonic()
        if cancel is not None and cancel.cancelled():
            process.kill()
            returncode = process.wait()
            break
        if now - last_output[0] > INSTALLER_IDLE_TIMEOUT:
            process.kill()
            raise LoaderInstallError(
                f"installer 已经 {INSTALLER_IDLE_TIMEOUT} 秒没有任何输出，判定卡死并终止。\n"
                "多半是连不上 files.minecraftforge.net。可以试试：\n"
                "· 换一个更新的 Forge/NeoForge 版本\n"
                "· 检查网络是否能访问 files.minecraftforge.net，或稍后重试\n"
                f"最后输出：\n{tail(output)}"
            )
        if now - started > timeout:
            process.kill()
            raise LoaderInstallError(
                f"installer 超过 {timeout // 60} 分钟没结束，已终止。\n最后输出：\n{tail(output)}"
            )
        time.sleep(0.2)
    thread.join(timeout=5)
    if cancel is not None:
        cancel.raise_if_cancelled()

    if returncode != 0:
        joined = "\n".join(output)
        if "installClient is not a recognized option" in joined:
            raise LoaderInstallError(
                "这个版本的 installer 不支持命令行安装客户端（只有 --installServer）。"
                "这个版本太老，建议换一个更新的加载器版本。"
            )
        raise LoaderInstallError(
            f"installer 退出码 {returncode}，安装失败。\n最后 50 行输出：\n{tail(output)}"
        )
    return output


def tail(lines: list[str], count: int = 50) -> str:
    return "\n".join(lines[-count:])


def require_vanilla(layout: GameLayout, mc_version: str) -> None:
    if not layout.version_json_path(mc_version).is_file():
        raise LoaderInstallError(
            f"还没装原版 {mc_version}：找不到 {layout.version_json_path(mc_version)}\n"
            f"先运行：ge install --version-id {mc_version}"
        )


def verify_installed(layout: GameLayout, version_id: str, mc_version: str) -> None:
    """装完后的机制验收：目录在、JSON 在、inheritsFrom 指回原版。"""
    json_path = layout.version_json_path(version_id)
    if not json_path.is_file():
        installed = ", ".join(layout.installed_versions()) or "（空）"
        raise LoaderInstallError(
            f"没找到 {json_path}\n现在的版本目录：{installed}\n"
            "可能 installer 把文件装到别处了，或者版本命名规则变了。"
        )
    data = json.loads(json_path.read_text(encoding="utf-8-sig"))
    parent = data.get("inheritsFrom")
    if parent and parent != mc_version:
        raise LoaderInstallError(
            f"{version_id} 的 inheritsFrom 是 {parent!r}，期望 {mc_version!r}。"
            "安装可能装到了别的原版上。"
        )
