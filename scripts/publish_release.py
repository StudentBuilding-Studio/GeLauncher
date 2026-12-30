"""本地一键发布脚本：构建产物、生成 SHA256SUMS 并发布到 CNB / GitHub。

纯标准库实现。用法示例：
    python scripts/publish_release.py --dry-run
    python scripts/publish_release.py --build --target all
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from gelauncher.core import updater  # noqa: E402

CNB_REPO = "studentbuilding-studio/GeLauncher"
GITHUB_REPO = "StudentBuilding-Studio/GeLauncher"
CNB_API_BASE = "https://api.cnb.cool"
DEFAULT_CNB_TOKEN_FILE = Path.home() / ".gelauncher-secrets" / "cnb_token"
GH_FALLBACK_CMD = (
    Path.home()
    / ".gemini"
    / "config"
    / "plugins"
    / "github"
    / "skills"
    / "github"
    / "scripts"
    / "gh.cmd"
)


class _NotFound(RuntimeError):
    pass


def read_version() -> str:
    path = ROOT / "gelauncher" / "__init__.py"
    text = path.read_text(encoding="utf-8")
    match = re.search(r'__version__\s*=\s*["\']([^"\']+)["\']', text)
    if not match:
        raise RuntimeError(f"无法从 {path} 读取版本号")
    return match.group(1)


def prepare_artifacts(
    exe_path: Path, version: str, out_dir: Path
) -> tuple[Path, Path, str]:
    """复制版本化 exe、计算 SHA-256 并写出 SHA256SUMS.txt。"""
    exe_path = Path(exe_path)
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    versioned_exe = out_dir / f"GeLauncher-{version}.exe"
    try:
        same = exe_path.resolve() == versioned_exe.resolve()
    except OSError:
        same = False
    if not same:
        shutil.copy2(exe_path, versioned_exe)
    hasher = hashlib.sha256()
    with versioned_exe.open("rb") as handle:
        while True:
            chunk = handle.read(1024 * 1024)
            if not chunk:
                break
            hasher.update(chunk)
    digest = hasher.hexdigest()
    sums_path = out_dir / "SHA256SUMS.txt"
    sums_path.write_text(
        f"{digest}  {versioned_exe.name}\n", encoding="utf-8"
    )
    return versioned_exe, sums_path, digest


def _http_request(
    method: str,
    url: str,
    *,
    data: bytes | None = None,
    headers: dict[str, str] | None = None,
    timeout: float = 60.0,
) -> bytes:
    request = urllib.request.Request(
        url, data=data, headers=headers or {}, method=method.upper()
    )
    try:
        try:
            response = urllib.request.urlopen(request, timeout=timeout)
        except TypeError:
            response = urllib.request.urlopen(request)
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            raise _NotFound(url) from exc
        detail = ""
        try:
            detail = exc.read().decode("utf-8", errors="replace").strip()
        except Exception:  # noqa: BLE001
            detail = ""
        if detail:
            raise RuntimeError(
                f"HTTP {exc.code} ({method} {url}): {detail}"
            ) from exc
        raise
    try:
        status = getattr(response, "status", None)
        if not isinstance(status, int):
            getcode = getattr(response, "getcode", None)
            status = getcode() if callable(getcode) else 200
        if isinstance(status, int) and status == 404:
            raise _NotFound(url)
        if isinstance(status, int) and status >= 400:
            raise RuntimeError(f"HTTP {status}: {method} {url}")
        return response.read()
    finally:
        close = getattr(response, "close", None)
        if callable(close):
            try:
                close()
            except Exception:  # noqa: BLE001
                pass


def _json_body(data) -> bytes:
    return json.dumps(data, ensure_ascii=False).encode("utf-8")


def _read_token_file(path: Path) -> str:
    try:
        lines = Path(path).read_text(encoding="utf-8").splitlines()
    except OSError:
        return ""
    for line in lines:
        stripped = line.strip()
        if stripped and not stripped.startswith("#"):
            return stripped
    return ""


def resolve_cnb_token(token_file: Path | None = None) -> tuple[str, str]:
    """按优先级解析 CNB 令牌，返回 (token, 来源说明)；找不到返回 ("", "")。"""
    if token_file is not None:
        token = _read_token_file(Path(token_file))
        if token:
            return token, f"密钥文件 {Path(token_file)}"
    for env_name in ("CNB_TOKEN", "CNB_ACCESS_TOKEN"):
        token = os.environ.get(env_name, "").strip()
        if token:
            return token, f"环境变量 {env_name}"
    default_path = Path(DEFAULT_CNB_TOKEN_FILE)
    if token_file is None or Path(token_file) != default_path:
        token = _read_token_file(default_path)
        if token:
            return token, f"密钥文件 {default_path}"
    return "", ""


def _redact_secrets(text: str, *secrets: str) -> str:
    redacted = str(text)
    for secret in secrets:
        if secret:
            redacted = redacted.replace(secret, "***")
    return redacted


def push_to_cnb(repo: str, branch: str, tag: str, token: str) -> None:
    """用 Basic 认证头推送分支与标签到 CNB，避免令牌写入 URL / git 配置。"""
    basic = base64.b64encode(f"cnb:{token}".encode("utf-8")).decode("ascii")
    header = f"Authorization: Basic {basic}"
    cmd = [
        "git",
        "-c",
        f"http.extraHeader={header}",
        "push",
        f"https://cnb.cool/{repo}.git",
        branch,
        tag,
    ]
    try:
        subprocess.run(
            cmd,
            cwd=str(ROOT),
            capture_output=True,
            text=True,
            check=True,
        )
    except subprocess.CalledProcessError as exc:
        detail = "\n".join(
            part
            for part in (
                (exc.stderr or "").strip(),
                (exc.stdout or "").strip(),
            )
            if part
        )
        if not detail:
            detail = f"git 退出码 {exc.returncode}"
        safe = _redact_secrets(detail, token, basic)
        raise RuntimeError(f"git push 到 CNB 失败：{safe}") from None
    except OSError as exc:
        safe = _redact_secrets(str(exc), token, basic)
        raise RuntimeError(f"git push 到 CNB 失败：{safe}") from None


def _find_gh() -> str:
    found = shutil.which("gh")
    if found:
        return found
    if Path(GH_FALLBACK_CMD).is_file():
        return str(GH_FALLBACK_CMD)
    return "gh"


def _gh_env(gh_command: str) -> dict[str, str]:
    env = os.environ.copy()
    if gh_command.lower().endswith((".cmd", ".bat")) and env.get("PSModulePath"):
        env.pop("PSModulePath", None)
    return env


def _extract_release_id(payload) -> str:
    if isinstance(payload, dict):
        for key in ("release_id", "id"):
            value = payload.get(key)
            if value not in (None, ""):
                return str(value)
        nested = payload.get("release")
        if nested is not None:
            return _extract_release_id(nested)
    raise RuntimeError("CNB 返回的 Release 信息缺少 release_id")


def publish_to_cnb(
    repo: str,
    tag: str,
    title: str,
    body: str,
    files: list[Path],
    token: str,
) -> str:
    """按 CNB Swagger 协议发布 Release 并上传附件，返回 release_id。"""
    auth_headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/json",
    }
    encoded_tag = urllib.parse.quote(tag, safe="")
    tags_url = f"{CNB_API_BASE}/{repo}/-/releases/tags/{encoded_tag}"
    try:
        raw = _http_request("GET", tags_url, headers=auth_headers)
        payload = json.loads(raw.decode("utf-8")) if raw else {}
        release_id = _extract_release_id(payload)
    except _NotFound:
        create_url = f"{CNB_API_BASE}/{repo}/-/releases"
        create_payload = {
            "tag_name": tag,
            "target_commitish": "main",
            "name": title,
            "body": body,
            "draft": False,
            "prerelease": False,
            "make_latest": "true",
        }
        raw = _http_request(
            "POST",
            create_url,
            data=_json_body(create_payload),
            headers={**auth_headers, "Content-Type": "application/json"},
        )
        payload = json.loads(raw.decode("utf-8")) if raw else {}
        release_id = _extract_release_id(payload)

    for file in files:
        file = Path(file)
        size = file.stat().st_size
        upload_url_api = (
            f"{CNB_API_BASE}/{repo}/-/releases/{release_id}/asset-upload-url"
        )
        raw = _http_request(
            "POST",
            upload_url_api,
            data=_json_body(
                {
                    "asset_name": file.name,
                    "size": size,
                    "overwrite": True,
                    "ttl": 0,
                }
            ),
            headers={**auth_headers, "Content-Type": "application/json"},
        )
        info = json.loads(raw.decode("utf-8")) if raw else {}
        upload_url = info.get("upload_url")
        verify_url = info.get("verify_url")
        if not upload_url or not verify_url:
            raise RuntimeError("CNB 上传地址响应缺少 upload_url 或 verify_url")
        _http_request(
            "PUT",
            str(upload_url),
            data=file.read_bytes(),
            headers={
                "Content-Type": "application/octet-stream",
                "Content-Length": str(size),
            },
        )
        verify_full = str(verify_url)
        if verify_full.startswith("/"):
            verify_full = CNB_API_BASE + verify_full
        _http_request(
            "POST",
            verify_full,
            data=b"",
            headers={**auth_headers, "Content-Type": "application/json"},
        )
    return str(release_id)


def publish_to_github(
    repo: str, tag: str, title: str, body: str, files: list[Path]
) -> None:
    gh = _find_gh()
    env = _gh_env(gh)
    view = subprocess.run(
        [gh, "release", "view", tag, "--repo", repo],
        capture_output=True,
        text=True,
        env=env,
    )
    paths = [str(Path(file)) for file in files]
    # 通过临时文件传 --notes-file，避免 Windows 下经由 gh.cmd 传多行 --notes 时被 cmd.exe 换行截断而丢弃附件参数
    tmp_notes: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            suffix=".txt",
            prefix="gelauncher-notes-",
            delete=False,
        ) as handle:
            handle.write(body)
            tmp_notes = Path(handle.name)
        if view.returncode == 0:
            subprocess.run(
                [
                    gh,
                    "release",
                    "upload",
                    tag,
                    "--repo",
                    repo,
                    "--clobber",
                    *paths,
                ],
                check=True,
                env=env,
            )
            subprocess.run(
                [
                    gh,
                    "release",
                    "edit",
                    tag,
                    "--repo",
                    repo,
                    "--title",
                    title,
                    "--notes-file",
                    str(tmp_notes),
                ],
                check=True,
                env=env,
            )
        else:
            subprocess.run(
                [
                    gh,
                    "release",
                    "create",
                    tag,
                    "--repo",
                    repo,
                    "--title",
                    title,
                    "--notes-file",
                    str(tmp_notes),
                    *paths,
                ],
                check=True,
                env=env,
            )
    finally:
        if tmp_notes is not None:
            try:
                tmp_notes.unlink(missing_ok=True)
            except OSError:
                pass


def _verify_public_source(
    source_name: str, fetch_fn, version: str, digest: str, *, retries: int = 1
) -> bool:
    last_error = ""
    for attempt in range(max(1, retries)):
        try:
            info = fetch_fn()
        except Exception as exc:  # noqa: BLE001
            last_error = str(exc)
            info = None
        else:
            if info is None:
                last_error = f"{source_name} 未返回可用的正式版（可能缺少 exe 附件）"
            elif updater.normalize_version(info.version) != version:
                last_error = f"期望版本 {version}，实际 {info.version}"
            elif (info.sha256 or "").lower() != digest.lower():
                last_error = "SHA-256 与本地产物不一致"
            else:
                print(f"{source_name} 公开拉取校验通过：{info.version}  {info.sha256}")
                return True
        if attempt + 1 < retries:
            time.sleep(3.0)
    print(f"{source_name} 公开拉取校验失败：{last_error}", file=sys.stderr)
    return False


def _verify_cnb_public(version: str, digest: str) -> bool:
    return _verify_public_source("CNB", updater.fetch_from_cnb, version, digest)


def _verify_github_public(version: str, digest: str) -> bool:
    return _verify_public_source(
        "GitHub", updater.fetch_from_github, version, digest, retries=3
    )


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="发布 GeLauncher 新版本")
    parser.add_argument("--version", default="", help="覆盖版本号（默认读 __init__.py）")
    parser.add_argument("--tag", default="", help="覆盖 Git tag（默认 v{version}）")
    parser.add_argument("--build", action="store_true", help="先运行 Nuitka 构建")
    parser.add_argument(
        "--target", choices=["all", "cnb", "github"], default="all"
    )
    parser.add_argument("--exe", type=Path, default=None, help="源 exe 路径")
    parser.add_argument("--notes", default="", help="发布说明文本")
    parser.add_argument("--notes-file", type=Path, default=None, help="发布说明文件")
    parser.add_argument("--dry-run", action="store_true", help="只生成产物并打印计划")
    parser.add_argument(
        "--cnb-token-file",
        type=Path,
        default=None,
        help=f"显式指定 CNB 令牌文件（默认回退 {DEFAULT_CNB_TOKEN_FILE}）",
    )
    parser.add_argument(
        "--branch",
        default="main",
        help="推送 CNB 时使用的分支（默认 main）",
    )
    parser.add_argument(
        "--push-cnb",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="发布 CNB 时同时推送分支与标签（默认开启；--no-push-cnb 可跳过）",
    )
    parser.add_argument(
        "--skip-verify", action="store_true", help="跳过发布后的匿名拉取校验"
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    version = args.version.strip() or read_version()
    tag = args.tag.strip() or f"v{version}"
    if args.build:
        subprocess.run(
            [
                "powershell",
                "-ExecutionPolicy",
                "Bypass",
                "-File",
                "packaging/build_nuitka.ps1",
            ],
            cwd=str(ROOT),
            check=True,
        )
    exe_path = args.exe if args.exe is not None else ROOT / "dist" / "GeLauncher.exe"
    exe_path = Path(exe_path)
    if args.notes_file is not None:
        body = Path(args.notes_file).read_text(encoding="utf-8")
    elif args.notes:
        body = args.notes
    else:
        body = f"GeLauncher {version}"
    title = f"GeLauncher {version}"
    out_dir = exe_path.parent
    versioned_exe, sums_path, digest = prepare_artifacts(
        exe_path, version, out_dir
    )
    files = [versioned_exe, sums_path]
    token, token_source = resolve_cnb_token(args.cnb_token_file)

    if args.dry_run:
        print("== 发布计划（dry-run，不执行任何上传）==")
        print(f"版本：{version}")
        print(f"Tag：{tag}")
        print(f"分支：{args.branch}")
        print(f"标题：{title}")
        print(f"目标：{args.target}")
        print(f"CNB 密钥来源：{token_source or '未找到（dry-run 不发布）'}")
        print(f"推送 CNB：{'是' if args.push_cnb else '否'}")
        print(f"版本化产物：{versioned_exe}")
        print(f"校验文件：{sums_path}")
        print(f"SHA-256：{digest}")
        print("发布说明：")
        print(body)
        return 0

    targets = {"all": ("cnb", "github"), "cnb": ("cnb",), "github": ("github",)}[
        args.target
    ]
    if "cnb" in targets:
        if not token:
            print(
                "缺少 CNB 令牌。可临时设置环境变量：\n"
                "  $env:CNB_TOKEN = '<你的令牌>'\n"
                "或把令牌写入密钥文件实现永久免输入一键发布：\n"
                f"  {DEFAULT_CNB_TOKEN_FILE}\n"
                "也可以用 --cnb-token-file 指定独立密钥文件。",
                file=sys.stderr,
            )
            return 1
        if args.push_cnb:
            push_to_cnb(CNB_REPO, args.branch, tag, token)
            print(f"CNB 推送完成：分支 {args.branch}，标签 {tag}")
        release_id = publish_to_cnb(
            CNB_REPO, tag, title, body, files, token
        )
        print(f"CNB 发布完成：release_id={release_id}")
    if "github" in targets:
        publish_to_github(GITHUB_REPO, tag, title, body, files)
        print("GitHub 发布完成")
    if not args.skip_verify and "cnb" in targets:
        if not _verify_cnb_public(version, digest):
            return 1
    if not args.skip_verify and "github" in targets:
        if not _verify_github_public(version, digest):
            return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
