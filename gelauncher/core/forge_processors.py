"""Forge / NeoForge 的 processors 安装流程（移植自 HMCL 的 ForgeNewInstallTask）。

老的 Forge / NeoForge installer 只支持 ``--installServer``，没有 ``--installClient``，
没法用命令行装客户端。HMCL 的做法是直接读 installer 里的 ``install_profile.json``：

1. 把 installer 内嵌的 ``maven/`` 文件和 install_profile 里列的库准备好；
2. 按 profile 的 ``data`` + 运行时变量（SIDE / MINECRAFT_JAR / ROOT / ...）展开占位符；
3. 依次执行 ``processors``（每个就是一个带 main-class 的 jar），产物写到 libraries 里；
4. 最后把 installer 里的 ``version.json`` 合并进实例。

这里只做"跑处理器 + 产出 patch"，合并交给 ``install_loader._merge_loader_json``。
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import tempfile
import threading
import time
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from .layout import GameLayout
from .net import DownloadJob, DownloadReport, Fetcher

ProgressHook = Callable[[str, str], None]

#: processor 依赖的额外兜底源（javaxdelta 这类第三方库只在 Maven Central 有）
TENCENT_MAVEN = "https://mirrors.cloud.tencent.com/nexus/repository/maven-public/"
MAVEN_CENTRAL = "https://repo1.maven.org/maven2/"
BMCLAPI_MAVEN = "https://bmclapi2.bangbang93.com/maven/"
NEOFORGE_CDN = "https://neoforged.forgecdn.net/"


def _artifact_urls(url: str | None, path: str) -> list[str]:
    """给一个库文件列出所有可尝试的下载地址（去重保序）。"""
    urls: list[str] = []
    if url:
        urls.append(url)
        if url.startswith("https://maven.neoforged.net/"):
            urls.append(url.replace("https://maven.neoforged.net/", NEOFORGE_CDN))
        for host in (
            "https://maven.minecraftforge.net/",
            "https://libraries.minecraft.net/",
            "https://maven.fabricmc.net/",
            "https://maven.neoforged.net/",
        ):
            if url.startswith(host):
                urls.append(BMCLAPI_MAVEN + url[len(host) :])
                break
    # 第三方依赖（如 com.nothome:javaxdelta）只在 Central / 国内镜像有
    urls.append(TENCENT_MAVEN + path)
    urls.append(MAVEN_CENTRAL + path)
    seen: set[str] = set()
    result: list[str] = []
    for item in urls:
        if item not in seen:
            seen.add(item)
            result.append(item)
    return result



class ProcessorError(RuntimeError):
    """processors 安装失败。"""


@dataclass
class InstallProfile:
    minecraft: str
    version: str
    json_entry: str
    data: dict[str, dict[str, str]]
    processors: list[dict]
    libraries: list[dict]
    version_json: dict
    install: dict = field(default_factory=dict)


# --------------------------------------------------------------------------- #
# maven 坐标
# --------------------------------------------------------------------------- #


def _split_descriptor(text: str) -> tuple[str, str, str, str | None, str | None]:
    """``group:artifact:version[:classifier][@ext]`` → 五元组。"""
    ext: str | None = None
    if "@" in text:
        text, ext = text.rsplit("@", 1)
    parts = text.split(":")
    if len(parts) < 3:
        raise ProcessorError(f"看不懂的 maven 坐标：{text}")
    group, artifact, version = parts[0], parts[1], parts[2]
    classifier = parts[3] if len(parts) >= 4 else None
    return group, artifact, version, classifier, ext


def artifact_relative_path(descriptor: str) -> str:
    group, artifact, version, classifier, ext = _split_descriptor(descriptor)
    name = f"{artifact}-{version}" + (f"-{classifier}" if classifier else "") + f".{ext or 'jar'}"
    return f"{group.replace('.', '/')}/{artifact}/{version}/{name}"


def safe_library_path(layout: GameLayout, relative: str, label: str = "库") -> Path:
    """把 install_profile 里的相对路径限制在 libraries/ 内，挡住 ../ 和绝对路径。"""
    root = layout.libraries_dir.resolve()
    target = (root / str(relative)).resolve()
    try:
        target.relative_to(root)
    except ValueError as exc:
        raise ProcessorError(f"{label}路径越界：{relative}") from exc
    return target


def safe_output_path(layout: GameLayout, path: Path, label: str = "输出") -> Path:
    root = layout.root.resolve()
    target = Path(path).resolve()
    try:
        target.relative_to(root)
    except ValueError as exc:
        raise ProcessorError(f"{label}路径越界：{path}") from exc
    return target


def artifact_path(layout: GameLayout, descriptor: str) -> Path:
    return safe_library_path(layout, artifact_relative_path(descriptor), "processor 依赖")


# --------------------------------------------------------------------------- #
# 占位符
# --------------------------------------------------------------------------- #


def replace_tokens(vars: dict[str, str], value: str) -> str:
    """Forge 的占位符语法：``{KEY}``、``'literal'``、反斜杠转义。"""
    out: list[str] = []
    index = 0
    length = len(value)
    while index < length:
        char = value[index]
        if char == "\\":
            index += 1
            if index >= length:
                raise ProcessorError(f"占位符转义不完整：{value}")
            out.append(value[index])
            index += 1
        elif char in "{'":
            quote = char
            key: list[str] = []
            index += 1
            closed = False
            while index < length:
                inner = value[index]
                if inner == "\\":
                    index += 1
                    if index >= length:
                        raise ProcessorError(f"占位符转义不完整：{value}")
                    key.append(value[index])
                    index += 1
                    continue
                if quote == "{" and inner == "}":
                    closed = True
                    index += 1
                    break
                if quote == "'" and inner == "'":
                    closed = True
                    index += 1
                    break
                key.append(inner)
                index += 1
            if not closed:
                raise ProcessorError(f"占位符没有闭合：{value}")
            text = "".join(key)
            if quote == "'":
                out.append(text)
            else:
                if text not in vars:
                    raise ProcessorError(f"未知的安装变量 {{{text}}}")
                out.append(vars[text])
        else:
            out.append(char)
            index += 1
    return "".join(out)


def _parse_literal(
    literal: str,
    vars: dict[str, str],
    layout: GameLayout,
    extract,
) -> str:
    if literal.startswith("{") and literal.endswith("}") and literal.count("{") == 1:
        key = literal[1:-1]
        if key not in vars:
            raise ProcessorError(f"未知的安装变量 {{{key}}}")
        return vars[key]
    if literal.startswith("'") and literal.endswith("'") and literal.count("'") == 2:
        return literal[1:-1]
    if literal.startswith("[") and literal.endswith("]"):
        return str(artifact_path(layout, literal[1:-1]))
    text = replace_tokens(vars, literal)
    if text.startswith("/") or text.startswith("\\"):
        return str(extract(text))
    return text


# --------------------------------------------------------------------------- #
# 读 profile
# --------------------------------------------------------------------------- #


def read_profile(installer: Path) -> InstallProfile:
    with zipfile.ZipFile(installer) as archive:
        try:
            raw = json.loads(archive.read("install_profile.json").decode("utf-8-sig"))
        except KeyError as exc:
            raise ProcessorError("installer 里没有 install_profile.json") from exc
        json_entry = str(raw.get("json") or "/version.json").lstrip("/")
        try:
            version_json = json.loads(archive.read(json_entry).decode("utf-8-sig"))
        except KeyError:
            ver_info = raw.get("versionInfo")
            if isinstance(ver_info, dict):
                version_json = ver_info
            elif isinstance(ver_info, str) and ver_info.strip():
                version_json = json.loads(ver_info.lstrip("\ufeff"))
            else:
                version_json = {}
    if not version_json:
        raise ProcessorError("installer 里没有版本 JSON（既没有 json 也没有 versionInfo）")
    install = raw.get("install") or {}
    install_dict = install if isinstance(install, dict) else {}
    libraries = raw.get("libraries") or install_dict.get("libraries") or []
    return InstallProfile(
        minecraft=str(raw.get("minecraft") or install_dict.get("minecraft") or ""),
        version=str(raw.get("version") or install_dict.get("version") or ""),
        json_entry=json_entry,
        data=raw.get("data") or {},
        processors=raw.get("processors") or [],
        libraries=libraries,
        version_json=version_json,
        install=install_dict,
    )


# --------------------------------------------------------------------------- #
# 准备文件
# --------------------------------------------------------------------------- #


def _copy_legacy_root_jar(installer: Path, layout: GameLayout, install: dict) -> None:
    """老 installer 的 forge universal jar 在压缩包根目录，按 install.path（Maven 坐标）或 install.filePath 放置。"""
    file_path = str(install.get("filePath") or "").strip()
    if not file_path:
        return
    maven_path = str(install.get("path") or "").strip()
    if maven_path and ":" in maven_path:
        target_rel = artifact_relative_path(maven_path)
        target = safe_library_path(layout, target_rel, "install.path")
    else:
        target = safe_library_path(layout, file_path, "install.filePath")
    if target.is_file():
        return
    wanted_entry = file_path.lstrip("/")
    wanted_name = Path(file_path).name
    with zipfile.ZipFile(installer) as archive:
        for entry in archive.namelist():
            if entry.startswith("maven/") or entry.endswith("/"):
                continue
            if entry != wanted_entry and Path(entry).name != wanted_name:
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            with archive.open(entry) as source, target.open("wb") as sink:
                shutil.copyfileobj(source, sink)
            return


def _copy_embedded_maven(installer: Path, layout: GameLayout) -> None:
    with zipfile.ZipFile(installer) as archive:
        for entry in archive.namelist():
            if not entry.startswith("maven/") or entry.endswith("/"):
                continue
            relative = entry[len("maven/") :]
            target = safe_library_path(layout, relative, "installer 内嵌库")
            if target.is_file():
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            with archive.open(entry) as source, target.open("wb") as sink:
                shutil.copyfileobj(source, sink)


def _download_profile_libraries(
    fetcher: Fetcher,
    layout: GameLayout,
    libraries: list[dict],
    *,
    progress: ProgressHook | None = None,
    cancel=None,
) -> DownloadReport:
    jobs: list[DownloadJob] = []
    for entry in libraries:
        if entry.get("clientreq") is False:
            continue
        artifact = (entry.get("downloads") or {}).get("artifact") or {}
        if not artifact and entry.get("natives"):
            continue
        path = artifact.get("path")
        url = artifact.get("url")
        if not path:
            name = entry.get("name") or ""
            try:
                path = artifact_relative_path(name)
            except Exception:  # noqa: BLE001 - 坐标不完整就跳过
                continue
        if not path:
            continue
        if not url and entry.get("url"):
            url = f"{str(entry['url']).rstrip('/')}/{path}"
        destination = safe_library_path(layout, path, "install_profile 库")
        if destination.is_file():
            continue
        jobs.append(
            DownloadJob(
                urls=_artifact_urls(url, path),
                destination=destination,
                sha1=artifact.get("sha1"),
                size=artifact.get("size"),
                label=path,
            )
        )
    if not jobs:
        return DownloadReport()
    if progress:
        progress("processors", f"下载 processor 需要的 {len(jobs)} 个库…")
    return fetcher.download_all(
        jobs, should_stop=(cancel.cancelled if cancel else None)
    )


# --------------------------------------------------------------------------- #
# 执行
# --------------------------------------------------------------------------- #


def _sha1(path: Path) -> str:
    digest = hashlib.sha1()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _main_class(jar: Path) -> str:
    with zipfile.ZipFile(jar) as archive:
        manifest = archive.read("META-INF/MANIFEST.MF").decode("utf-8", "replace")
    for line in manifest.splitlines():
        if line.lower().startswith("main-class:"):
            return line.split(":", 1)[1].strip()
    raise ProcessorError(f"processor jar 里没有 Main-Class：{jar.name}")


def _run_processor(
    java: Path,
    jar: Path,
    classpath: list[Path],
    args: list[str],
    *,
    cwd: Path,
    on_line: Callable[[str], None] | None = None,
    cancel=None,
    timeout: int = 600,
    idle_timeout: int = 180,
) -> None:
    command = [str(java), "-cp", os.pathsep.join(str(p) for p in classpath + [jar]), _main_class(jar), *args]
    output: list[str] = []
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
    assert process.stdout is not None

    last_output = [time.monotonic()]

    def pump() -> None:
        for line in process.stdout:  # type: ignore[union-attr]
            text = line.rstrip("\r\n")
            output.append(text)
            last_output[0] = time.monotonic()
            if on_line:
                on_line(text)

    thread = threading.Thread(target=pump, daemon=True)
    thread.start()
    started = time.monotonic()
    code: int | None = None
    while True:
        code = process.poll()
        if code is not None:
            break
        if cancel is not None and cancel.cancelled():
            process.kill()
            try:
                code = process.wait(timeout=5)
            except Exception:  # noqa: BLE001
                code = -9
            break
        now = time.monotonic()
        if now - last_output[0] > idle_timeout:
            process.kill()
            try:
                process.wait(timeout=5)
            except Exception:  # noqa: BLE001
                pass
            thread.join(timeout=2)
            raise ProcessorError(
                f"processor 已经 {idle_timeout} 秒没有任何输出，判定卡死并终止：{jar.name}\n"
                + "\n".join(output[-20:])
            )
        if now - started > timeout:
            process.kill()
            try:
                process.wait(timeout=5)
            except Exception:  # noqa: BLE001
                pass
            thread.join(timeout=2)
            raise ProcessorError(
                f"processor 超过 {timeout} 秒没结束，已终止：{jar.name}\n"
                + "\n".join(output[-20:])
            )
        time.sleep(0.2)
    thread.join(timeout=5)
    if cancel is not None:
        cancel.raise_if_cancelled()
    if code != 0:
        raise ProcessorError(
            f"processor 失败（退出码 {code}）：{' '.join(args[:3])}\n" + "\n".join(output[-20:])
        )


def _download_mappings(
    fetcher: Fetcher,
    layout: GameLayout,
    output: Path,
    progress: ProgressHook | None,
) -> None:
    manifest = json.loads(fetcher.get_bytes(
        "https://piston-meta.mojang.com/mc/game/version_manifest_v2.json", label="manifest"
    ).decode("utf-8"))
    # 从 version json 里拿 client_mappings：调用方已经把具体 URL 放进了 data 变量里时走不到这里
    raise ProcessorError("DOWNLOAD_MOJMAPS 需要用版本 JSON 里的 client_mappings，暂未支持")


def install_with_processors(
    layout: GameLayout,
    instance: str,
    mc_version: str,
    installer: Path,
    *,
    fetcher: Fetcher,
    java: Path | None = None,
    progress: ProgressHook | None = None,
    cancel=None,
) -> dict:
    """跑完 processors，返回要合并进实例的版本 JSON（patch）。"""
    if cancel is not None:
        cancel.raise_if_cancelled()
    profile = read_profile(installer)
    if profile.minecraft and profile.minecraft != mc_version:
        raise ProcessorError(
            f"installer 是给 {profile.minecraft} 的，当前实例是 {mc_version}"
        )
    _copy_embedded_maven(installer, layout)
    _copy_legacy_root_jar(installer, layout, profile.install)
    report = _download_profile_libraries(
        fetcher, layout, profile.libraries, progress=progress, cancel=cancel
    )
    if not report.ok:
        raise ProcessorError(
            "processor 依赖下载失败："
            + "；".join(f"{name}：{reason}" for name, reason in report.failures[:5])
        )

    temp_dir = Path(tempfile.mkdtemp(prefix="ge-forge-"))
    try:
        with zipfile.ZipFile(installer) as archive:
            extracted: dict[str, Path] = {}

            def extract(entry: str) -> Path:
                key = entry.lstrip("/")
                if key in extracted:
                    return extracted[key]
                try:
                    data = archive.read(key)
                except KeyError as exc:
                    raise ProcessorError(f"installer 里缺少文件：{key}") from exc
                target = temp_dir / Path(key).name
                target.write_bytes(data)
                extracted[key] = target
                return target

            vars: dict[str, str] = {}
            for key, value in profile.data.items():
                if isinstance(value, str):
                    vars[key] = _parse_literal(value, {}, layout, extract)
                elif isinstance(value, dict):
                    chosen = value.get("client") or next(iter(value.values()), "")
                    vars[key] = _parse_literal(str(chosen), {}, layout, extract)

        processors = profile.processors
        if processors:
            vanilla_jar = layout.version_jar_path(mc_version)
            if not vanilla_jar.is_file():
                raise ProcessorError(f"缺少原版客户端 jar：{vanilla_jar}")
            isolated_jar = temp_dir / "minecraft.jar"
            shutil.copy2(vanilla_jar, isolated_jar)
        else:
            isolated_jar = temp_dir / "minecraft.jar"

        vars.update(
            {
                "SIDE": "client",
                "MINECRAFT_JAR": str(isolated_jar.resolve()),
                "MINECRAFT_VERSION": mc_version,
                "ROOT": str(layout.root.resolve()),
                "INSTALLER": str(installer.resolve()),
                "LIBRARY_DIR": str(layout.libraries_dir.resolve()),
            }
        )

        if processors and java is None:
            raise ProcessorError("这个 installer 需要 Java 来运行 processors")
        for index, processor in enumerate(processors, start=1):
            if cancel is not None:
                cancel.raise_if_cancelled()
            sides = processor.get("sides") or []
            if sides and "client" not in sides:
                continue
            outputs = processor.get("outputs") or {}
            parsed_outputs: dict[Path, str] = {}
            missing = False
            for key, value in outputs.items():
                out_path = safe_output_path(
                    layout,
                    Path(_parse_literal(str(key), vars, layout, extract)),
                    "processor 输出",
                )
                expected = _parse_literal(str(value), vars, layout, extract)
                parsed_outputs[out_path] = expected
                if not out_path.is_file() or _sha1(out_path) != expected:
                    if out_path.is_file():
                        out_path.unlink(missing_ok=True)
                    missing = True
            if parsed_outputs and not missing:
                if progress:
                    progress("processors", f"{index}/{len(processors)} 已存在，跳过")
                continue

            if progress:
                progress("processors", f"{index}/{len(processors)} {processor.get('jar', '')}")
            jar_path = artifact_path(layout, str(processor.get("jar")))
            if not jar_path.is_file():
                raise ProcessorError(f"找不到 processor jar：{jar_path}")
            classpath = [artifact_path(layout, str(item)) for item in processor.get("classpath") or []]
            for item in classpath:
                if not item.is_file():
                    raise ProcessorError(f"processor 依赖缺文件：{item}")
            args = [_parse_literal(str(arg), vars, layout, extract) for arg in processor.get("args") or []]
            _run_processor(
                java, jar_path, classpath, args, cwd=temp_dir, on_line=None, cancel=cancel
            )

            for out_path, expected in parsed_outputs.items():
                if not out_path.is_file():
                    raise ProcessorError(f"processor 没有产出文件：{out_path}")
                actual = _sha1(out_path)
                if actual != expected:
                    raise ProcessorError(
                        f"processor 产出校验失败：{out_path.name}\n"
                        f"  期望 {expected}\n  实际 {actual}"
                    )

        patch = dict(profile.version_json)
        patch.setdefault("inheritsFrom", mc_version)
        return patch
    finally:
        shutil.rmtree(temp_dir, ignore_errors=True)


def missing_java_hint(java: Path) -> str:
    return f"运行 processor 需要 Java，当前用的是：{java}"
