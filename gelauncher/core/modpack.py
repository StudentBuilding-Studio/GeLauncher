"""整合包导入：解析清单 → 建实例（原版 + 加载器）→ 下 mod/配置 → 解压覆盖文件。

支持的格式（按 HMCL 的检测顺序裁剪）：

- **MCBBS**：``mcbbs.packaging``，用 ``addons`` 决定版本/加载器，``overrides/`` 是文件
- **Modrinth**：``modrinth.index.json``（.mrpack），``files[].downloads`` 是直链
- **HMCL 导出包**：``modpack.json`` + ``minecraft/pack.json``，``minecraft/`` 是实例快照
- **手动整合包**：压缩包里直接是一个 ``.minecraft`` 结构（有 mods/config/versions 等）
"""

from __future__ import annotations

import concurrent.futures
import dataclasses
import json
import re
import os
import threading
import time
import urllib.parse
import zipfile
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path

from . import install_loader, install_vanilla, net
from .cancel import Cancelled, CancelToken
from .layout import GameLayout
from .net import DownloadJob, DownloadReport, Fetcher

ProgressHook = "Callable[[str, str], None]"

#: CurseForge API key 不内置：留空时走 mod.mcimirror.top 代理（不需要 key）。
#: 想用官方 API 就在本地设置环境变量 GE_CURSE_API_KEY 或配置文件 curse_api_key。
DEFAULT_CURSE_API_KEY = ""
CURSE_API_KEY_ENV = "GE_CURSE_API_KEY"


def effective_curse_api_key(configured: str = "") -> str:
    """配置 > 环境变量 > 内置 key。"""
    if configured and configured.strip():
        return configured.strip()
    return (os.environ.get(CURSE_API_KEY_ENV) or DEFAULT_CURSE_API_KEY or "").strip()


class ModpackError(RuntimeError):
    """整合包读不了 / 信息不全。"""


@dataclass
class ModpackFile:
    path: str
    urls: list[str] = field(default_factory=list)
    sha1: str | None = None
    size: int | None = None
    #: CurseForge 文件靠 projectID/fileID 查 API 才能拿到下载地址
    project_id: int | None = None
    file_id: int | None = None
    required: bool = True
    sha512: str | None = None


@dataclass
class ModpackInfo:
    provider: str
    name: str
    version: str
    game_version: str | None
    loader: str | None = None
    loader_version: str | None = None
    files: list[ModpackFile] = field(default_factory=list)
    #: 要解压进实例目录的 zip 前缀（例如 "overrides/"、"minecraft/"）
    overrides: list[str] = field(default_factory=list)
    #: 解压时跳过的条目（例如 "minecraft/pack.json"）
    skip: set[str] = field(default_factory=set)
    notes: list[str] = field(default_factory=list)
    manifest: dict = field(default_factory=dict)
    skip_dirs: set[str] = field(default_factory=set)

    def summary(self) -> str:
        loader = f"{self.loader} {self.loader_version or ''}".strip() if self.loader else "原版"
        head = f"{self.name} {self.version}".strip()
        return f"{head}（{self.provider}，MC {self.game_version or '?'}，{loader}）"


# --------------------------------------------------------------------------- #
# 解析
# --------------------------------------------------------------------------- #

_LOADER_ALIASES = {
    "fabric": "fabric",
    "fabric-loader": "fabric",
    "forge": "forge",
    "neoforge": "neoforge",
    "neo-forge": "neoforge",
}


def _decode_zip_name(zinfo: zipfile.ZipInfo) -> str:
    if zinfo.flag_bits & 0x800:
        name = zinfo.filename
    else:
        raw = zinfo.filename
        try:
            name = raw.encode("cp437").decode("utf-8")
        except (UnicodeEncodeError, UnicodeDecodeError):
            try:
                name = raw.encode("cp437").decode("gb18030")
            except (UnicodeEncodeError, UnicodeDecodeError):
                name = raw
    return name.replace("\\", "/")


def _is_zip_symlink(zinfo: zipfile.ZipInfo) -> bool:
    return ((zinfo.external_attr >> 16) & 0o170000) == 0o120000


def _zip_index(archive: zipfile.ZipFile) -> list[tuple[str, zipfile.ZipInfo]]:
    return [(_decode_zip_name(zinfo), zinfo) for zinfo in archive.infolist()]


def _root_prefix_for(names: list[str], marker: str) -> str | None:
    if marker in names:
        return ""
    top_dirs = {
        name.split("/", 1)[0]
        for name in names
        if "/" in name and name.split("/", 1)[0]
    }
    if len(top_dirs) == 1:
        top = next(iter(top_dirs))
        if f"{top}/{marker}" in names:
            return f"{top}/"
    return None


def _read_json(archive: zipfile.ZipFile, name: str) -> dict | None:
    target = None
    for decoded, zinfo in _zip_index(archive):
        if decoded == name:
            target = zinfo
            break
    try:
        raw = archive.read(target if target is not None else name)
    except KeyError:
        return None
    try:
        data = json.loads(raw.decode("utf-8-sig"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None
    return data if isinstance(data, dict) else None


def _is_unsupported_loader(kind: str) -> bool:
    kind = (kind or "").lower()
    return kind.startswith("quilt") or kind.startswith("optifine") or kind.startswith("liteloader")


def _modrinth(archive: zipfile.ZipFile) -> ModpackInfo | None:
    names = [name for name, _ in _zip_index(archive)]
    base = _root_prefix_for(names, "modrinth.index.json")
    if base is None:
        return None
    manifest = _read_json(archive, f"{base}modrinth.index.json")
    if manifest is None:
        return None
    dependencies = manifest.get("dependencies") or {}
    game_version = dependencies.get("minecraft")
    loader = None
    loader_version = None
    for key in ("fabric-loader", "forge", "neoforge", "neo-forge", "quilt-loader"):
        if key in dependencies:
            kind = _LOADER_ALIASES.get(key)
            if kind:
                loader = kind
                loader_version = str(dependencies[key])
            break
    info = ModpackInfo(
        provider="Modrinth",
        name=str(manifest.get("name") or "").strip() or "未命名整合包",
        version=str(manifest.get("versionId") or ""),
        game_version=str(game_version) if game_version else None,
        loader=loader,
        loader_version=loader_version,
        overrides=[f"{base}overrides/", f"{base}client-overrides/"],
        manifest=manifest,
    )
    for entry in manifest.get("files") or []:
        if not isinstance(entry, dict):
            continue
        env = entry.get("env") or {}
        if env.get("client") == "unsupported":
            continue
        path = entry.get("path")
        urls = [url for url in entry.get("downloads") or [] if isinstance(url, str)]
        if not isinstance(path, str) or not urls:
            continue
        hashes = entry.get("hashes") or {}
        info.files.append(
            ModpackFile(
                path=path,
                urls=urls,
                sha1=hashes.get("sha1"),
                size=entry.get("fileSize"),
                sha512=hashes.get("sha512"),
            )
        )
    if "quilt-loader" in dependencies:
        info.notes.append("这个包用的是 Quilt 加载器，Ge 暂不支持，需要手动装")
        info.loader = None
    return info


def _hmcl(archive: zipfile.ZipFile) -> ModpackInfo | None:
    names = [name for name, _ in _zip_index(archive)]
    base = _root_prefix_for(names, "modpack.json")
    if base is None:
        return None
    if f"{base}minecraft/pack.json" not in names:
        return None
    manifest = _read_json(archive, f"{base}modpack.json")
    pack = _read_json(archive, f"{base}minecraft/pack.json")
    if manifest is None or pack is None:
        return None
    jar = pack.get("jar") or {}
    game_version = (
        (jar.get("id") if isinstance(jar, dict) else None)
        or pack.get("clientVersion")
        or manifest.get("gameVersion")
        or pack.get("id")
    )
    loader = None
    loader_version = None
    unsupported: set[str] = set()
    for patch in pack.get("patches") or []:
        if not isinstance(patch, dict):
            continue
        patch_id = str(patch.get("id") or "")
        kind = _LOADER_ALIASES.get(patch_id.lower())
        if kind and patch.get("version"):
            if loader is None:
                loader = kind
                loader_version = str(patch["version"])
        elif _is_unsupported_loader(patch_id):
            unsupported.add(patch_id)
    notes: list[str] = []
    if unsupported:
        notes.append(
            f"这个包包含 Ge 暂不支持的加载器：{'、'.join(sorted(unsupported))}，需要手动安装"
        )
    return ModpackInfo(
        provider="HMCL",
        name=str(manifest.get("name") or "").strip() or "未命名整合包",
        version=str(manifest.get("version") or ""),
        game_version=str(game_version) if game_version else None,
        loader=loader,
        loader_version=loader_version,
        overrides=[f"{base}minecraft/"],
        skip={f"{base}minecraft/pack.json"},
        notes=notes,
        manifest={"modpack": manifest, "pack": pack},
    )


def _mcbbs(archive: zipfile.ZipFile) -> ModpackInfo | None:
    names = [name for name, _ in _zip_index(archive)]
    base = _root_prefix_for(names, "mcbbs.packmeta")
    if base is None:
        base = _root_prefix_for(names, "mcbbs.packaging")
    if base is None:
        return None
    manifest = _read_json(archive, f"{base}mcbbs.packmeta") or _read_json(
        archive, f"{base}mcbbs.packaging"
    )
    if manifest is None or manifest.get("manifestType") != "minecraftModpack":
        return None
    game_version = None
    loader = None
    loader_version = None
    unsupported: set[str] = set()
    for addon in manifest.get("addons") or []:
        if not isinstance(addon, dict):
            continue
        addon_id = str(addon.get("id") or "").lower()
        version = str(addon.get("version") or "")
        if addon_id in ("game", "minecraft"):
            game_version = version
            continue
        kind = _LOADER_ALIASES.get(addon_id)
        if kind and version:
            loader = kind
            loader_version = version
        elif _is_unsupported_loader(addon_id):
            unsupported.add(addon_id)
            if addon_id.startswith("quilt"):
                loader = None
                loader_version = None
    info = ModpackInfo(
        provider="MCBBS",
        name=str(manifest.get("name") or "").strip() or "未命名整合包",
        version=str(manifest.get("version") or ""),
        game_version=game_version,
        loader=loader,
        loader_version=loader_version,
        overrides=[f"{base}overrides/"],
        manifest=manifest,
    )
    if unsupported:
        info.notes.append(
            f"这个包包含 Ge 暂不支持的加载器：{'、'.join(sorted(unsupported))}，需要手动安装"
        )
    file_api = str(manifest.get("fileApi") or "").rstrip("/")
    for entry in manifest.get("files") or []:
        if not isinstance(entry, dict):
            continue
        entry_type = str(entry.get("type") or "").lower()
        if (
            entry_type == "curse"
            and entry.get("projectID") is not None
            and entry.get("fileID") is not None
        ):
            info.files.append(
                ModpackFile(
                    path=str(entry.get("path") or "").lstrip("/"),
                    urls=[],
                    sha1=entry.get("hash"),
                    project_id=int(entry["projectID"]),
                    file_id=int(entry["fileID"]),
                    required=bool(entry.get("force", True)),
                )
            )
            continue
        path = entry.get("path")
        if not isinstance(path, str) or not path:
            continue
        clean_path = path.lstrip("/")
        # MCBBS 的 files 记录的是实例内相对路径，内容通常就在 overrides/ 里；
        # 配了 fileApi 的服务器化整合包才需要另外下载。
        urls = (
            [f"{file_api}/{urllib.parse.quote(clean_path, safe='/')}"]
            if file_api
            else []
        )
        info.files.append(
            ModpackFile(
                path=clean_path,
                urls=urls,
                sha1=entry.get("hash"),
            )
        )
    return info


def _multimc(archive: zipfile.ZipFile) -> ModpackInfo | None:
    names = [name for name, _ in _zip_index(archive)]
    base = _root_prefix_for(names, "mmc-pack.json")
    if base is None or f"{base}instance.cfg" not in names:
        return None
    pack = _read_json(archive, f"{base}mmc-pack.json")
    if pack is None:
        return None
    game_version = None
    loader = None
    loader_version = None
    has_quilt = False
    for component in pack.get("components") or []:
        if not isinstance(component, dict):
            continue
        uid = str(component.get("uid") or "")
        version = str(component.get("version") or "")
        if uid == "net.minecraft":
            game_version = version
        elif uid == "net.minecraftforge":
            loader, loader_version = "forge", version
        elif uid == "net.fabricmc.fabric-loader":
            loader, loader_version = "fabric", version
        elif uid in ("net.neoforged", "net.neoforged.neoforge"):
            loader, loader_version = "neoforge", version
        elif uid == "org.quiltmc.quilt-loader":
            has_quilt = True
    prefix = ""
    if any(name.startswith(f"{base}.minecraft/") for name in names):
        prefix = f"{base}.minecraft/"
    elif any(name.startswith(f"{base}minecraft/") for name in names):
        prefix = f"{base}minecraft/"
    pack_name = "MultiMC 整合包"
    cfg_entry = next(
        (zinfo for decoded, zinfo in _zip_index(archive) if decoded == f"{base}instance.cfg"),
        None,
    )
    try:
        config_text = archive.read(cfg_entry if cfg_entry is not None else f"{base}instance.cfg").decode(
            "utf-8", "replace"
        )
    except KeyError:
        config_text = ""
    for line in config_text.splitlines():
        if line.startswith("name="):
            pack_name = line.split("=", 1)[1].strip() or pack_name
            break
    info = ModpackInfo(
        provider="MultiMC",
        name=pack_name,
        version=str(pack.get("formatVersion") or ""),
        game_version=game_version,
        loader=loader,
        loader_version=loader_version,
        overrides=[prefix] if prefix else [],
        manifest=pack,
    )
    if has_quilt:
        info.notes.append("这个包用的是 Quilt 加载器，Ge 暂不支持，需要手动装")
    return info


def _curse(archive: zipfile.ZipFile) -> ModpackInfo | None:
    names = [name for name, _ in _zip_index(archive)]
    base = _root_prefix_for(names, "manifest.json")
    if base is None:
        return None
    if f"{base}mcbbs.packmeta" in names or f"{base}mcbbs.packaging" in names:
        return None  # 这是 MCBBS 包，交给 _mcbbs
    manifest = _read_json(archive, f"{base}manifest.json")
    if manifest is None or manifest.get("manifestType") != "minecraftModpack":
        return None
    minecraft = manifest.get("minecraft") or {}
    game_version = str(minecraft.get("version") or "") or None
    loader = None
    loader_version = None
    mod_loaders = [
        entry for entry in minecraft.get("modLoaders") or [] if isinstance(entry, dict)
    ]
    ordered = [entry for entry in mod_loaders if entry.get("primary") is True]
    ordered.extend(entry for entry in mod_loaders if entry.get("primary") is not True)
    unsupported: set[str] = set()
    for entry in ordered:
        loader_id = str(entry.get("id") or "")
        if "-" not in loader_id:
            if _is_unsupported_loader(loader_id):
                unsupported.add(loader_id)
            continue
        kind, version = loader_id.split("-", 1)
        kind = _LOADER_ALIASES.get(kind.lower())
        if kind:
            if loader is None:
                loader, loader_version = kind, version
        else:
            raw_kind = loader_id.split("-", 1)[0]
            if _is_unsupported_loader(raw_kind):
                unsupported.add(loader_id)
    overrides = str(manifest.get("overrides") or "overrides").strip("/")
    info = ModpackInfo(
        provider="CurseForge",
        name=str(manifest.get("name") or "").strip() or "未命名整合包",
        version=str(manifest.get("version") or ""),
        game_version=game_version,
        loader=loader,
        loader_version=loader_version,
        overrides=[f"{base}{overrides}/"] if overrides else [],
        manifest=manifest,
    )
    if unsupported:
        info.notes.append(
            f"这个包包含 Ge 暂不支持的加载器：{'、'.join(sorted(unsupported))}，需要手动安装"
        )
    for entry in manifest.get("files") or []:
        if not isinstance(entry, dict):
            continue
        info.files.append(
            ModpackFile(
                path="",
                urls=[],
                project_id=entry.get("projectID"),
                file_id=entry.get("fileID"),
                required=bool(entry.get("required", True)),
            )
        )
    return info


_MC_DIR_MARKERS = ("mods", "config", "versions", "resourcepacks", "shaderpacks", "options.txt", "saves")


def _manual_root(archive: zipfile.ZipFile) -> str | None:
    names = [name for name, _ in _zip_index(archive)]
    prefixes = [""]
    first = {name.split("/", 1)[0] for name in names if "/" in name}
    prefixes.extend(f"{entry}/" for entry in first)
    best: tuple[int, str] | None = None
    for prefix in prefixes:
        score = 0
        for marker in _MC_DIR_MARKERS:
            if any(name == prefix + marker or name.startswith(prefix + marker + "/") for name in names):
                score += 1
        if score >= 2 and (best is None or score > best[0]):
            best = (score, prefix)
    return best[1] if best else None


def _infer_from_version_json(archive: zipfile.ZipFile, prefix: str) -> tuple[str | None, str | None, str | None]:
    names = [name for name, _ in _zip_index(archive)]
    candidates = [
        name
        for name in names
        if name.startswith(prefix + "versions/") and name.endswith(".json") and name.count("/") == 2 + prefix.count("/")
    ]
    for name in candidates:
        data = _read_json(archive, name)
        if not data or not data.get("mainClass"):
            continue
        main = str(data["mainClass"]).lower()
        names = " ".join(str(lib.get("name", "")) for lib in data.get("libraries") or []).lower()
        loader = None
        loader_version = None
        if "fabric" in main or "net.fabricmc" in names:
            loader = "fabric"
            for lib in data.get("libraries") or []:
                if str(lib.get("name", "")).startswith("net.fabricmc:fabric-loader:"):
                    loader_version = str(lib["name"]).split(":")[2]
        elif "neoforge" in names or "net.neoforged" in names:
            loader = "neoforge"
            for lib in data.get("libraries") or []:
                if str(lib.get("name", "")).startswith("net.neoforged:neoforge:"):
                    loader_version = str(lib["name"]).split(":")[2]
        elif "forge" in main or "minecraftforge" in names:
            loader = "forge"
            for lib in data.get("libraries") or []:
                if str(lib.get("name", "")).startswith("net.minecraftforge:forge:"):
                    loader_version = str(lib["name"]).split(":")[2]
        base = data.get("clientVersion") or data.get("inheritsFrom") or data.get("jar") or data.get("id")
        return (str(base) if base else None, loader, loader_version)
    return (None, None, None)


def _manual(archive: zipfile.ZipFile) -> ModpackInfo | None:
    root = _manual_root(archive)
    if root is None:
        return None
    game_version, loader, loader_version = _infer_from_version_json(archive, root)
    info = ModpackInfo(
        provider="手动整合包",
        name="手动整合包",
        version="",
        game_version=game_version,
        loader=loader,
        loader_version=loader_version,
        overrides=[root],
        skip={f"{root}launcher_profiles.json"},
        skip_dirs={"versions", "libraries", "assets", "logs", "crash-reports"},
    )
    if game_version is None:
        info.notes.append("压缩包里没有版本 JSON，需要手动指定游戏版本")
    return info


_PROVIDERS = (_mcbbs, _multimc, _curse, _modrinth, _hmcl, _manual)


def detect(archive_path: Path) -> ModpackInfo:
    """按顺序试各种格式，返回第一个能认出来的。"""
    try:
        with zipfile.ZipFile(archive_path) as archive:
            for provider in _PROVIDERS:
                try:
                    info = provider(archive)
                except (OSError, zipfile.BadZipFile):
                    raise
                except Exception:  # noqa: BLE001 - 单个格式解析失败就换下一个
                    continue
                if info is not None:
                    return info
    except zipfile.BadZipFile as exc:
        raise ModpackError(f"不是有效的 zip：{exc}") from exc
    raise ModpackError("认不出这个整合包格式（支持 .mrpack、MCBBS、HMCL 导出包、.minecraft 结构 zip）")


# --------------------------------------------------------------------------- #
# 安装
# --------------------------------------------------------------------------- #


@dataclass
class ModpackReport:
    instance: str
    info: ModpackInfo
    downloads: DownloadReport
    loader_installed: bool = False
    unresolved: int = 0

    @property
    def complete(self) -> bool:
        """所有 Curse 文件都解析到下载地址，且下载没有失败。"""
        return self.unresolved == 0 and not self.downloads.failures

    @property
    def ok(self) -> bool:
        return not self.downloads.failures


@dataclass
class ModpackRepairResult:
    downloads: DownloadReport
    unresolved: list[str]
    notes: list[str]
    checked: int = 0


def _safe_target(root: Path, relative: str) -> Path | None:
    """把 zip 里的相对路径落到实例目录里，挡掉 ../ 之类越界。"""
    relative = relative.replace("\\", "/").lstrip("/")
    if not relative or relative.endswith("/"):
        return None
    segments = relative.split("/")
    illegal = set('<>:"/\\|?*')
    for segment in segments:
        if (
            not segment
            or segment in (".", "..")
            or any(ord(ch) < 32 for ch in segment)
            or any(ch in illegal or ch == ":" for ch in segment)
            or segment.endswith(".")
            or segment.endswith(" ")
            or install_vanilla.is_windows_reserved_name(segment)
        ):
            return None
    target = (root / relative).resolve()
    try:
        target.relative_to(root.resolve())
    except ValueError:
        return None
    return target


def _is_protected_target(root: Path, target: Path, instance: str) -> bool:
    try:
        relative = target.resolve().relative_to(root.resolve())
    except ValueError:
        return True
    rel_text = os.path.normcase(relative.as_posix()).lower()
    protected = {
        os.path.normcase(name).lower()
        for name in (
            f"{instance}.json",
            f"{instance}.jar",
            f"{instance}.json.vanilla-backup",
            "gelauncher-modpack.json",
        )
    }
    return rel_text in protected


def _install_loader(
    layout: GameLayout,
    instance: str,
    info: ModpackInfo,
    *,
    fetcher: Fetcher,
    progress,
    cancel=None,
    java=None,
) -> bool:
    if not info.loader:
        return False
    progress("loader", f"安装 {info.loader} {info.loader_version or ''}".strip())
    if cancel is not None:
        cancel.raise_if_cancelled()
    try:
        if info.loader_version and not re.fullmatch(
            r"[0-9A-Za-z._+\-]+", str(info.loader_version)
        ):
            raise ModpackError(f"整合包里的加载器版本不合法：{info.loader_version!r}")
        if info.loader == "fabric":
            install_loader.attach_fabric(
                layout,
                instance,
                loader_version=info.loader_version,
                fetcher=fetcher,
                cancel=cancel,
            )
        elif info.loader == "forge":
            install_loader.install_forge(
                layout,
                instance,
                forge_version=info.loader_version,
                fetcher=fetcher,
                java=java,
                cancel=cancel,
            )
        elif info.loader == "neoforge":
            install_loader.install_neoforge(
                layout,
                instance,
                neoforge_version=info.loader_version,
                fetcher=fetcher,
                java=java,
                cancel=cancel,
            )
    except install_loader.LoaderInstallError as exc:
        raise ModpackError(f"装加载器失败：{exc}") from exc
    return True


#: api.curseforge.com 在部分网络下会被 Cloudflare 直接 403（连 /v1/games 都 403），
#: HMCL 用的是 mod.mcimirror.top 的代理，实测可用。
CURSE_API_MIRROR = "https://mod.mcimirror.top/curseforge"
CURSE_CDN = "https://edge.forgecdn.net/files"
CURSE_CDN_MIRROR = "https://mod.mcimirror.top/files"


def _curse_json(
    path: str,
    api_key: str,
    *,
    method: str = "GET",
    payload: dict | None = None,
) -> dict:
    """查 CurseForge API：先官方（带 key），被挡就换 mcimirror 代理。"""
    attempts: list[tuple[str, dict[str, str]]] = []
    if api_key:
        attempts.append(
            (f"https://api.curseforge.com/v1{path}", {"X-API-KEY": api_key})
        )
    # 没有 key（或官方被挡）时直接用代理，代理不需要 key
    attempts.append((f"{CURSE_API_MIRROR}/v1{path}", {}))
    body = None
    if payload is not None:
        body = json.dumps(payload).encode("utf-8")
    last_error: Exception | None = None
    for url, extra in attempts:
        headers = {"Accept": "application/json", "User-Agent": "gelauncher/0.1"}
        if payload is not None:
            headers["Content-Type"] = "application/json"
        headers.update(extra)
        for attempt in range(2):
            try:
                with net.open_request(
                    url,
                    method=method.upper(),
                    body=body,
                    headers=headers,
                    timeout=20,
                ) as response:
                    return json.loads(response.read().decode("utf-8"))
            except Exception as exc:  # noqa: BLE001 - 换下一个入口
                last_error = exc
                if attempt == 0:
                    import time

                    time.sleep(0.4)
    raise ModpackError(f"查 CurseForge 文件失败：{last_error}")


def _curse_cdn_urls(
    file_id: int, file_name: str, download_url: str | None = None
) -> list[str]:
    """按优先级构造 CurseForge 文件下载地址，并对文件名做 URL 编码。"""
    urls: list[str] = []
    if download_url:
        urls.append(str(download_url))
    if file_name:
        encoded = urllib.parse.quote(file_name, safe="")
        urls.append(f"{CURSE_CDN}/{file_id // 1000}/{file_id % 1000}/{encoded}")
        urls.append(f"{CURSE_CDN_MIRROR}/{file_id // 1000}/{file_id % 1000}/{encoded}")
    return list(dict.fromkeys(urls))


def _curse_file(project_id: int, file_id: int, api_key: str) -> tuple[str | None, list[str]]:
    """查 CurseForge 文件信息，返回 (文件名, 可用下载地址)。"""
    payload = _curse_json(f"/mods/{project_id}/files/{file_id}", api_key)
    data = payload.get("data") or {}
    name = data.get("fileName")
    download = data.get("downloadUrl")
    urls = _curse_cdn_urls(
        file_id,
        str(name) if name else "",
        str(download) if download else None,
    )
    return name, urls


_DEFAULT_CURSE_FILE = _curse_file


def _curse_workers(fetcher, cap: int = 6) -> int:
    threads = getattr(fetcher, "threads", net.DEFAULT_DOWNLOAD_THREADS)
    try:
        threads = int(threads)
    except (TypeError, ValueError):
        threads = net.DEFAULT_DOWNLOAD_THREADS
    return min(cap, max(1, threads))


def _resolve_curse_batch(
    entries: list[ModpackFile],
    api_key: str,
    *,
    cancel=None,
    max_workers: int = 6,
) -> dict[tuple[int, int], tuple[str, list[str], str | None, int | None]]:
    """批量解析 CurseForge 文件，并按 classId 分流到 mods / resourcepacks / shaderpacks。"""
    pairs: list[tuple[int, int]] = []
    seen_pairs: set[tuple[int, int]] = set()
    for entry in entries:
        if entry.project_id is None or entry.file_id is None:
            continue
        key = (int(entry.project_id), int(entry.file_id))
        if key in seen_pairs:
            continue
        seen_pairs.add(key)
        pairs.append(key)
    if not pairs:
        return {}

    file_ids = list(dict.fromkeys(file_id for _, file_id in pairs))
    file_data: dict[int, dict] = {}
    pending_chunks: list[list[int]] = [
        file_ids[start : start + 40] for start in range(0, len(file_ids), 40)
    ]
    while pending_chunks:
        if cancel is not None:
            cancel.raise_if_cancelled()
        round_chunks = pending_chunks
        pending_chunks = []
        workers = min(max(1, max_workers), len(round_chunks))

        def query_files(chunk: list[int]):
            if cancel is not None:
                cancel.raise_if_cancelled()
            return _curse_json(
                "/mods/files",
                api_key,
                method="POST",
                payload={"fileIds": chunk},
            )

        pool = concurrent.futures.ThreadPoolExecutor(max_workers=workers)
        futures = {pool.submit(query_files, chunk): chunk for chunk in round_chunks}
        cancelled = False
        try:
            for future in concurrent.futures.as_completed(futures):
                if cancel is not None:
                    cancel.raise_if_cancelled()
                chunk = futures[future]
                try:
                    payload = future.result()
                except Cancelled:
                    raise
                except Exception:  # noqa: BLE001 - 批次失败二分减压后再试
                    if len(chunk) > 10:
                        mid = len(chunk) // 2
                        pending_chunks.extend([chunk[:mid], chunk[mid:]])
                    continue
                for item in payload.get("data") or []:
                    if not isinstance(item, dict):
                        continue
                    try:
                        fid = int(item.get("id", item.get("fileID", item.get("fileId"))))
                    except (TypeError, ValueError):
                        continue
                    file_data[fid] = item
        except Cancelled:
            cancelled = True
            for pending in futures:
                pending.cancel()
            raise
        finally:
            pool.shutdown(wait=not cancelled, cancel_futures=cancelled)

    # 资源包与光影包均为 .zip（.jar 均为模组），仅对非 .jar 文件批量查 /mods 的 classId，
    # 避免对上百个普通 .jar 模组拉取完整 mod 详情导致代理超时。
    project_ids = list(
        dict.fromkeys(
            project_id
            for project_id, file_id in pairs
            if (item := file_data.get(file_id)) is not None
            and str(item.get("fileName") or "").strip()
            and not str(item.get("fileName") or "").lower().endswith(".jar")
        )
    )
    class_ids: dict[int, int] = {}
    class_chunks = [
        project_ids[start : start + 40] for start in range(0, len(project_ids), 40)
    ]
    if class_chunks:
        if cancel is not None:
            cancel.raise_if_cancelled()
        workers = min(max(1, max_workers), len(class_chunks))

        def query_mods(chunk: list[int]):
            if cancel is not None:
                cancel.raise_if_cancelled()
            return _curse_json(
                "/mods",
                api_key,
                method="POST",
                payload={"modIds": chunk},
            )

        pool = concurrent.futures.ThreadPoolExecutor(max_workers=workers)
        futures = {pool.submit(query_mods, chunk): chunk for chunk in class_chunks}
        cancelled = False
        try:
            for future in concurrent.futures.as_completed(futures):
                if cancel is not None:
                    cancel.raise_if_cancelled()
                try:
                    payload = future.result()
                except Cancelled:
                    raise
                except Exception:  # noqa: BLE001 - classId 查不到时按默认 mods/ 兜底
                    continue
                for item in payload.get("data") or []:
                    if not isinstance(item, dict):
                        continue
                    try:
                        pid = int(item.get("id", item.get("modId")))
                    except (TypeError, ValueError):
                        continue
                    try:
                        class_ids[pid] = int(item.get("classId"))
                    except (TypeError, ValueError):
                        class_ids[pid] = 0
        except Cancelled:
            cancelled = True
            for pending in futures:
                pending.cancel()
            raise
        finally:
            pool.shutdown(wait=not cancelled, cancel_futures=cancelled)

    results: dict[tuple[int, int], tuple[str, list[str], str | None, int | None]] = {}
    for project_id, file_id in pairs:
        item = file_data.get(file_id)
        if item is None:
            continue
        name = str(item.get("fileName") or "")
        if not name:
            continue
        download = item.get("downloadUrl")
        urls = _curse_cdn_urls(
            file_id,
            name,
            str(download) if download else None,
        )
        sha1 = None
        for digest in item.get("hashes") or []:
            if isinstance(digest, dict) and digest.get("algo") == 1:
                value = digest.get("value")
                if value:
                    sha1 = str(value)
                break
        size: int | None
        try:
            raw_size = item.get("fileLength")
            size = int(raw_size) if raw_size is not None else None
        except (TypeError, ValueError):
            size = None
        class_id = class_ids.get(project_id)
        if class_id == 12:
            folder = "resourcepacks"
        elif class_id == 6552:
            folder = "shaderpacks"
        else:
            folder = "mods"
        results[(project_id, file_id)] = (
            f"{folder}/{name}",
            urls,
            sha1,
            size,
        )
    return results


def install_modpack(
    layout: GameLayout,
    archive_path: Path,
    *,
    instance_name: str | None = None,
    info: ModpackInfo | None = None,
    game_version: str | None = None,
    curse_api_key: str | None = None,
    cancel=None,
    fetcher: Fetcher,
    progress=None,
    java=None,
) -> ModpackReport:
    def notify(stage: str, message: str) -> None:
        if progress is not None:
            progress(stage, message)

    if cancel is not None:
        cancel.raise_if_cancelled()
    info = info or detect(archive_path)
    version = (game_version or info.game_version or "").strip()
    if not version:
        raise ModpackError("识别不出游戏版本，请手动指定（例如 1.20.1）")

    instance = install_vanilla.validate_instance_name(instance_name or info.name or version)
    if layout.instance_exists(instance) or layout.version_dir(instance).exists():
        raise install_vanilla.InstanceExistsError(f"实例「{instance}」已经存在")

    notify("vanilla", f"安装原版 {version}…")
    report = install_vanilla.install_version(
        layout, version, instance_name=instance, fetcher=fetcher, cancel=cancel
    )
    if not report.ok:
        raise ModpackError("原版安装失败：" + str(report.downloads.failures[:3]))

    if cancel is not None:
        cancel.raise_if_cancelled()
    loader_installed = _install_loader(
        layout,
        instance,
        info,
        fetcher=fetcher,
        progress=notify,
        cancel=cancel,
        java=java,
    )

    root = layout.version_dir(instance)
    jobs: list[DownloadJob] = []
    unresolved: list[str] = []
    total = len(info.files)
    curse_entries = [
        entry
        for entry in info.files
        if not entry.urls and entry.project_id and entry.file_id
    ]
    batch_results: dict[tuple[int, int], tuple[str, list[str], str | None, int | None]] = {}
    if curse_entries and _curse_file is _DEFAULT_CURSE_FILE:
        try:
            batch_results = _resolve_curse_batch(
                curse_entries,
                curse_api_key or "",
                cancel=cancel,
                max_workers=_curse_workers(fetcher),
            )
        except Cancelled:
            raise
        except Exception as exc:  # noqa: BLE001 - 批量失败时逐条回退
            notify("curse", f"批量解析 CurseForge 文件失败：{exc}")
            batch_results = {}
    single_results: dict[tuple[int, int], tuple[bool, object]] = {}
    missing_keys: list[tuple[int, int]] = []
    seen_missing: set[tuple[int, int]] = set()
    for entry in info.files:
        if entry.urls or not entry.project_id or not entry.file_id:
            continue
        key = (int(entry.project_id), int(entry.file_id))
        if key in batch_results or key in seen_missing:
            continue
        seen_missing.add(key)
        missing_keys.append(key)
    if missing_keys:
        if cancel is not None:
            cancel.raise_if_cancelled()
        workers = min(_curse_workers(fetcher), len(missing_keys))

        def query_single(project_id: int, file_id: int):
            if cancel is not None:
                cancel.raise_if_cancelled()
            return _curse_file(project_id, file_id, curse_api_key or "")

        pool = concurrent.futures.ThreadPoolExecutor(max_workers=workers)
        futures = {
            pool.submit(query_single, project_id, file_id): (project_id, file_id)
            for project_id, file_id in missing_keys
        }
        cancelled = False
        try:
            for future in concurrent.futures.as_completed(futures):
                if cancel is not None:
                    cancel.raise_if_cancelled()
                key = futures[future]
                try:
                    single_results[key] = (True, future.result())
                except Cancelled:
                    raise
                except Exception as exc:  # noqa: BLE001 - API 查询失败就记账
                    single_results[key] = (False, exc)
        except Cancelled:
            cancelled = True
            for pending in futures:
                pending.cancel()
            raise
        finally:
            pool.shutdown(wait=not cancelled, cancel_futures=cancelled)
    for index, entry in enumerate(info.files, start=1):
        urls = list(entry.urls)
        path = entry.path
        if not urls and entry.project_id and entry.file_id:
            key = (int(entry.project_id), int(entry.file_id))
            resolved = batch_results.get(key)
            if resolved is not None:
                target_rel, curse_urls, batch_sha1, batch_size = resolved
                path = entry.path or target_rel
                if entry.sha1 is None and batch_sha1:
                    entry.sha1 = batch_sha1
                if entry.size is None and batch_size is not None:
                    entry.size = batch_size
                if curse_urls:
                    urls = list(curse_urls)
                if path:
                    notify("files", f"[{index}/{total}] {Path(path).name}")
            else:
                ok, result_value = single_results.get(key, (False, None))
                if ok:
                    name, curse_urls = result_value  # type: ignore[misc]
                elif result_value is not None:
                    exc = result_value
                    notify(
                        "curse",
                        f"[{index}/{total}] 解析 CurseForge 文件失败 "
                        f"(project {entry.project_id} / file {entry.file_id})：{exc}",
                    )
                    name, curse_urls = None, []
                else:
                    name, curse_urls = None, []
                if isinstance(curse_urls, str):
                    curse_urls = [curse_urls]
                if name:
                    if not entry.path:
                        path = f"mods/{name}"
                    notify("files", f"[{index}/{total}] {name}")
                if curse_urls:
                    urls = list(curse_urls)
        target = _safe_target(root, path)
        if path and not entry.path:
            entry.path = path
        if urls:
            entry.urls = list(urls)
        if not urls:
            # MCBBS 的 addon 文件本来就在 overrides 里，没有 URL 很正常
            if entry.project_id:
                unresolved.append(path or f"project {entry.project_id}")
            continue
        if target is None or _is_protected_target(root, target, instance):
            continue
        if path and not entry.path:
            entry.path = path
        jobs.append(
            DownloadJob(
                urls=urls,
                destination=target,
                sha1=entry.sha1,
                sha512=entry.sha512,
                size=entry.size,
                label=path,
            )
        )
    if unresolved:
        note = f"{len(unresolved)} 个文件没有解析到下载地址"
        info.notes.append(note)
        notify("curse", note + "：" + "、".join(unresolved[:8]) + ("…" if len(unresolved) > 8 else ""))
    downloads = DownloadReport()
    if jobs:
        notify("files", f"开始下载 {len(jobs)} 个整合包文件…")
        done = 0
        active_fetcher = fetcher
        status_lock = threading.Lock()
        active_files: dict[str, tuple[int, int]] = {}
        last_bytes: dict[str, int] = {}
        if isinstance(fetcher, Fetcher) and progress is not None:
            speed_samples: deque[tuple[float, int]] = deque()
            cumulative_bytes = 0
            last_status_at = 0.0

            def _format_speed(bps: float) -> str:
                if bps >= 1024 * 1024:
                    return f"{bps / (1024 * 1024):.1f} MB/s"
                return f"{bps / 1024:.0f} KB/s"

            def _short_name(label: str) -> str:
                name = Path(label).name or str(label)
                if len(name) > 24:
                    return name[:23] + "…"
                return name

            def _on_bytes(written: int, total: int, label: str) -> None:
                nonlocal cumulative_bytes, last_status_at
                now = time.monotonic()
                message = None
                with status_lock:
                    previous = last_bytes.get(label, 0)
                    if written > previous:
                        cumulative_bytes += written - previous
                    last_bytes[label] = written
                    active_files[label] = (written, total)
                    speed_samples.append((now, cumulative_bytes))
                    window_start = now - 2.0
                    while (
                        len(speed_samples) > 1
                        and speed_samples[0][0] < window_start
                    ):
                        speed_samples.popleft()
                    oldest_t, oldest_bytes = speed_samples[0]
                    elapsed = now - oldest_t
                    speed = (
                        (cumulative_bytes - oldest_bytes) / elapsed
                        if elapsed > 0.05
                        else 0.0
                    )
                    if now - last_status_at >= 0.8:
                        last_status_at = now
                        short = _short_name(label)
                        speed_str = _format_speed(speed)
                        mb_done = written / (1024 * 1024)
                        if total > 0:
                            mb_total = total / (1024 * 1024)
                            message = (
                                f"下载 {done}/{len(jobs)}  {short}  "
                                f"{mb_done:.1f}/{mb_total:.1f} MB  {speed_str}"
                            )
                        else:
                            message = (
                                f"下载 {done}/{len(jobs)}  {short}  "
                                f"{mb_done:.1f} MB  {speed_str}"
                            )
                if message is not None:
                    notify("files_status", message)

            active_fetcher = dataclasses.replace(fetcher, progress=_on_bytes)

        def _file_done(job: DownloadJob, result: DownloadReport) -> None:
            nonlocal done
            with status_lock:
                active_files.pop(job.describe(), None)
                last_bytes.pop(job.describe(), None)
                done += 1
                current_done = done
            if result.failures:
                notify("files", f"[{current_done}/{len(jobs)}] 失败 {job.label}：{result.failures[0][1][:120]}")
            else:
                notify("files", f"[{current_done}/{len(jobs)}] 完成 {job.label}")

        downloads.merge(
            active_fetcher.download_all(
                jobs,
                on_done=_file_done,
                should_stop=(cancel.cancelled if cancel else None),
            )
        )
        if downloads.failures:
            notify("files", f"下载失败 {len(downloads.failures)} 个文件")

    notify("files_status", "正在解压覆盖文件…")
    notify("overrides", "解压覆盖文件…")
    override_count = 0
    total_bytes = 0
    max_bytes = 20 * 1024 * 1024 * 1024
    skip_dirs = {directory.lower() for directory in info.skip_dirs}
    with zipfile.ZipFile(archive_path) as archive:
        index = _zip_index(archive)
        for prefix in info.overrides:
            for decoded_name, zinfo in index:
                if cancel is not None:
                    cancel.raise_if_cancelled()
                if decoded_name.endswith("/") or zinfo.is_dir():
                    continue
                if _is_zip_symlink(zinfo):
                    continue
                if override_count > 200_000:
                    raise ModpackError("整合包覆盖文件过多，已停止解压")
                if decoded_name in info.skip:
                    continue
                if not decoded_name.startswith(prefix):
                    continue
                relative = decoded_name[len(prefix) :]
                first_segment = relative.split("/", 1)[0].lower()
                if first_segment in skip_dirs:
                    continue
                target = _safe_target(root, relative)
                if target is None:
                    continue
                if _is_protected_target(root, target, instance):
                    continue
                target.parent.mkdir(parents=True, exist_ok=True)
                with archive.open(zinfo) as source, target.open("wb") as sink:
                    while True:
                        if cancel is not None:
                            cancel.raise_if_cancelled()
                        chunk = source.read(1024 * 1024)
                        if not chunk:
                            break
                        total_bytes += len(chunk)
                        if total_bytes > max_bytes:
                            raise ModpackError("整合包解压后超过 20GB，已停止解压")
                        sink.write(chunk)
                override_count += 1
    notify("overrides", f"覆盖文件解压完成：{override_count} 个")

    manifest_files = [
        {
            "path": entry.path,
            "urls": list(entry.urls),
            "sha1": entry.sha1,
            "sha512": entry.sha512,
            "size": entry.size,
            "projectId": entry.project_id,
            "fileId": entry.file_id,
            "required": entry.required,
        }
        for entry in info.files
    ]
    metadata = {
        "provider": info.provider,
        "name": info.name,
        "version": info.version,
        "gameVersion": version,
        "loader": info.loader,
        "loaderVersion": info.loader_version,
        "notes": info.notes,
        "files": [entry.path for entry in info.files],
        "failed": [label for label, _reason in downloads.failures],
        "unresolved": list(unresolved),
        "manifestFiles": manifest_files,
    }
    _write_modpack_metadata(root, metadata)

    notify(
        "done",
        f"{instance} 导入完成：下载 {downloads.downloaded} 个、跳过 {downloads.skipped} 个、"
        f"失败 {len(downloads.failures)} 个、未解析 {len(unresolved)} 个",
    )
    return ModpackReport(
        instance=instance,
        info=info,
        downloads=downloads,
        loader_installed=loader_installed,
        unresolved=len(unresolved),
    )


def _write_modpack_metadata(root: Path, metadata: dict) -> None:
    metadata_path = root / "gelauncher-modpack.json"
    temp_path = root / "gelauncher-modpack.json.tmp"
    try:
        temp_path.write_text(
            json.dumps(metadata, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        os.replace(temp_path, metadata_path)
    finally:
        try:
            temp_path.unlink(missing_ok=True)
        except OSError:
            pass


def _as_int(value) -> int | None:
    if value is None or value == "":
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _manifest_file_matches(
    target: Path,
    sha1: str | None,
    sha512: str | None,
    size: int | None,
) -> bool:
    try:
        stat = target.stat()
    except OSError:
        return False
    if not target.is_file() or stat.st_size <= 0:
        return False
    if sha512 is not None or sha1 is not None:
        try:
            if sha512 is not None and net.sha512_of(target).lower() != sha512.lower():
                return False
            if sha1 is not None and net.sha1_of(target).lower() != sha1.lower():
                return False
        except OSError:
            return False
        return True
    if size is not None:
        return stat.st_size == size
    return True


def _normalize_urls(raw) -> list[str]:
    if isinstance(raw, str):
        return [raw] if raw else []
    if isinstance(raw, list):
        return [str(item) for item in raw if isinstance(item, str) and item]
    return []


def repair_modpack_files(
    layout: GameLayout,
    instance: str,
    *,
    fetcher: Fetcher,
    curse_api_key: str = "",
    progress=None,
    cancel: CancelToken | None = None,
    _curse_file=_DEFAULT_CURSE_FILE,
) -> ModpackRepairResult | None:
    """按 gelauncher-modpack.json 补全整合包缺失/失败的文件。"""
    effective_curse_file = _curse_file
    module_curse_file = globals().get("_curse_file")
    if (
        effective_curse_file is _DEFAULT_CURSE_FILE
        and module_curse_file is not None
        and module_curse_file is not _DEFAULT_CURSE_FILE
    ):
        effective_curse_file = module_curse_file
    root = layout.version_dir(instance)
    metadata_path = root / "gelauncher-modpack.json"
    if not metadata_path.is_file():
        return None
    try:
        data = json.loads(metadata_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return ModpackRepairResult(
            downloads=DownloadReport(),
            unresolved=[],
            notes=[f"整合包记录损坏，已跳过整合包文件补全：{exc}"],
        )
    if not isinstance(data, dict):
        return ModpackRepairResult(
            downloads=DownloadReport(),
            unresolved=[],
            notes=["整合包记录格式不对，已跳过整合包文件补全"],
        )

    result = ModpackRepairResult(downloads=DownloadReport(), unresolved=[], notes=[])
    manifest_files = data.get("manifestFiles")
    if not isinstance(manifest_files, list):
        failed_old = data.get("failed")
        unresolved_old = data.get("unresolved")
        files_old = data.get("files")
        failed_list = failed_old if isinstance(failed_old, list) else []
        unresolved_list = unresolved_old if isinstance(unresolved_old, list) else []
        files_list = files_old if isinstance(files_old, list) else []
        missing: list[str] = []
        seen_missing: set[str] = set()

        def add_missing(value) -> None:
            text = str(value or "")
            if not text or text in seen_missing:
                return
            seen_missing.add(text)
            missing.append(text)

        for item in failed_list:
            text = str(item or "")
            if not text:
                continue
            target = _safe_target(root, text)
            if (
                target is not None
                and not _is_protected_target(root, target, instance)
                and target.is_file()
            ):
                continue
            add_missing(text)
        for item in unresolved_list:
            add_missing(item)
        for raw_path in files_list:
            text = str(raw_path or "")
            if not text:
                continue
            target = _safe_target(root, text)
            if (
                target is None
                or _is_protected_target(root, target, instance)
                or not target.is_file()
            ):
                add_missing(text)
        result.checked = len([item for item in files_list if str(item or "")])
        result.unresolved = missing
        if missing:
            result.notes.append(
                f"有 {len(missing)} 个旧版导入缺失的整合包文件缺少下载信息，无法自动补全，请重新导入整合包"
            )
        return result

    entries: list[dict] = []
    pending_curse: list[dict] = []
    for raw in manifest_files:
        if not isinstance(raw, dict):
            continue
        item = dict(raw)
        urls_data = raw.get("urls")
        urls = _normalize_urls(urls_data)
        path = str(raw.get("path") or "")
        sha1 = str(raw["sha1"]) if raw.get("sha1") else None
        sha512 = str(raw["sha512"]) if raw.get("sha512") else None
        size = _as_int(raw.get("size"))
        project_id = _as_int(raw.get("projectId"))
        file_id = _as_int(raw.get("fileId"))
        required = bool(raw.get("required", True))
        result.checked += 1
        target = _safe_target(root, path) if path else None
        protected = target is not None and _is_protected_target(
            root, target, instance
        )
        if (
            path
            and target is not None
            and not protected
            and _manifest_file_matches(target, sha1, sha512, size)
        ):
            result.downloads.skipped += 1
            entries.append(
                {
                    "item": item,
                    "path": path,
                    "urls": urls,
                    "sha1": sha1,
                    "sha512": sha512,
                    "size": size,
                    "project_id": project_id,
                    "file_id": file_id,
                    "required": required,
                    "skipped": True,
                }
            )
            continue
        state = {
            "item": item,
            "path": path,
            "urls": urls,
            "sha1": sha1,
            "sha512": sha512,
            "size": size,
            "project_id": project_id,
            "file_id": file_id,
            "required": required,
            "skipped": False,
        }
        entries.append(state)
        if project_id is not None and file_id is not None:
            pending_curse.append(state)

    if pending_curse:
        curse_entries = [
            ModpackFile(
                path=state["path"],
                urls=list(state["urls"]),
                sha1=state["sha1"],
                size=state["size"],
                project_id=state["project_id"],
                file_id=state["file_id"],
                required=state["required"],
                sha512=state["sha512"],
            )
            for state in pending_curse
        ]
        batch_results: dict[
            tuple[int, int], tuple[str, list[str], str | None, int | None]
        ] = {}
        if _curse_file is _DEFAULT_CURSE_FILE:
            try:
                batch_results = _resolve_curse_batch(
                    curse_entries,
                    curse_api_key or "",
                    cancel=cancel,
                    max_workers=_curse_workers(fetcher),
                )
            except Cancelled:
                raise
            except Exception:  # noqa: BLE001 - 批量失败时逐条回退
                batch_results = {}
        single_results: dict[tuple[int, int], tuple[bool, object]] = {}
        missing_states: list[tuple[tuple[int, int], dict]] = []
        seen_missing: set[tuple[int, int]] = set()
        for state in pending_curse:
            key = (int(state["project_id"]), int(state["file_id"]))
            if key in batch_results or key in seen_missing:
                continue
            seen_missing.add(key)
            missing_states.append((key, state))
        if missing_states:
            if cancel is not None:
                cancel.raise_if_cancelled()
            workers = min(_curse_workers(fetcher), len(missing_states))

            def query_single_repair(project_id: int, file_id: int):
                if cancel is not None:
                    cancel.raise_if_cancelled()
                return effective_curse_file(
                    project_id, file_id, curse_api_key or ""
                )

            pool = concurrent.futures.ThreadPoolExecutor(max_workers=workers)
            futures = {
                pool.submit(
                    query_single_repair,
                    state["project_id"],
                    state["file_id"],
                ): key
                for key, state in missing_states
            }
            cancelled = False
            try:
                for future in concurrent.futures.as_completed(futures):
                    if cancel is not None:
                        cancel.raise_if_cancelled()
                    key = futures[future]
                    try:
                        single_results[key] = (True, future.result())
                    except Cancelled:
                        raise
                    except Exception as exc:  # noqa: BLE001
                        single_results[key] = (False, exc)
            except Cancelled:
                cancelled = True
                for pending in futures:
                    pending.cancel()
                raise
            finally:
                pool.shutdown(wait=not cancelled, cancel_futures=cancelled)
        for state in pending_curse:
            key = (int(state["project_id"]), int(state["file_id"]))
            resolved = batch_results.get(key)
            if resolved is not None:
                target_rel, curse_urls, batch_sha1, batch_size = resolved
                if target_rel:
                    state["path"] = str(target_rel)
                if curse_urls:
                    state["urls"] = [str(item) for item in curse_urls]
                if batch_sha1:
                    state["sha1"] = str(batch_sha1)
                if batch_size is not None:
                    state["size"] = batch_size
            else:
                ok, result_value = single_results.get(key, (False, None))
                if ok:
                    name, curse_urls = result_value  # type: ignore[misc]
                elif result_value is not None:
                    name, curse_urls = None, []
                else:
                    name, curse_urls = None, []
                if isinstance(curse_urls, str):
                    curse_urls = [curse_urls]
                if curse_urls:
                    state["urls"] = [str(item) for item in curse_urls]
                if name and not state["path"]:
                    state["path"] = f"mods/{name}"

    job_entries: list[tuple[DownloadJob, dict]] = []
    refreshed_items: list[dict] = []
    unresolved: list[str] = []
    for state in entries:
        item = state["item"]
        path = state["path"]
        urls = list(state["urls"])
        sha1 = state["sha1"]
        sha512 = state["sha512"]
        size = state["size"]
        project_id = state["project_id"]
        file_id = state["file_id"]
        required = state["required"]
        item.update(
            {
                "path": path,
                "urls": urls,
                "sha1": sha1,
                "sha512": sha512,
                "size": size,
                "projectId": project_id,
                "fileId": file_id,
                "required": required,
            }
        )
        refreshed_items.append(item)
        if state["skipped"]:
            continue
        target = _safe_target(root, path) if path else None
        safe = target is not None and not _is_protected_target(
            root, target, instance
        )
        if not urls and project_id is None and not path:
            # MCBBS 等整合包的纯覆盖条目没有 URL 和路径，属于正常情况
            continue
        if not urls or not path or not safe:
            if path:
                unresolved.append(path)
            elif project_id is not None:
                unresolved.append(f"project {project_id}")
            else:
                unresolved.append("未知文件")
            continue
        job = DownloadJob(
            urls=urls,
            destination=target,
            sha1=sha1,
            sha512=sha512,
            size=size,
            label=path,
        )
        job_entries.append((job, item))

    if job_entries:
        jobs = [job for job, _item in job_entries]
        total = len(jobs)
        step = 1 if total <= 20 else (10 if total <= 200 else 200)
        done = 0

        def _on_done(job: DownloadJob, _report: DownloadReport) -> None:
            nonlocal done
            done += 1
            if progress is not None and (done % step == 0 or done == total):
                progress("modpack", done, total, job.describe())

        result.downloads.merge(
            fetcher.download_all(
                jobs,
                on_done=_on_done,
                should_stop=(cancel.cancelled if cancel else None),
            )
        )

    failed_labels = {label for label, _reason in result.downloads.failures}
    failed: list[str] = []
    seen_failed: set[str] = set()
    for job, _item in job_entries:
        label = job.describe()
        if label in failed_labels and label not in seen_failed:
            seen_failed.add(label)
            failed.append(label)
    data["manifestFiles"] = refreshed_items
    data["files"] = [str(item.get("path") or "") for item in refreshed_items]
    data["failed"] = failed
    data["unresolved"] = list(unresolved)
    _write_modpack_metadata(root, data)
    result.unresolved = unresolved
    return result
