"""面向真实整合包的拟真端到端测试脚本（不纳入默认 pytest 回归）。

安全约定：
- 绝不向 ``--pack-dir``（默认 ``D:\\Minecraft``）写入任何文件，只做只读读取。
- 所有安装、下载、解压均落在独立临时目录（默认 ``<repo>/.tmp/e2e-mc``），
  复用的只有该临时目录下的 ``libraries/`` 与 ``assets/``，测完可自动清理实例目录。

三档用法示例：
  # L1：扫描全部包，测试格式识别 + 覆盖文件安全解压（零网络流量）
  python scripts/e2e_modpack_real.py --tier 1

  # L2：真实解析 CurseForge/Modrinth 元数据 + 抽样真下若干文件验哈希
  python scripts/e2e_modpack_real.py --tier 2 --sample 5

  # L3：对指定代表包执行全链路真实安装（原版+加载器+Mod+覆盖）+ launch.prepare(dry_run=True)
  python scripts/e2e_modpack_real.py --tier 3 --pack "D:\\Minecraft\\1.16.5-Forge.mrpack"
"""

from __future__ import annotations

import argparse
import json
import shutil
import sys
import tempfile
import time
import zipfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
DEPS_DIR = REPO_ROOT / ".deps"
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
if DEPS_DIR.is_dir() and str(DEPS_DIR) not in sys.path:
    sys.path.insert(0, str(DEPS_DIR))

from gelauncher.config import Config
from gelauncher.core import launch, modpack
from gelauncher.core.accounts import Account
from gelauncher.core.java import find_java, java_major_compatible
from gelauncher.core.layout import GameLayout
from gelauncher.core.net import DownloadJob, Fetcher, sources_for


DEFAULT_PACK_DIR = Path(r"D:\Minecraft")
DEFAULT_WORK_ROOT = REPO_ROOT / ".tmp" / "e2e-mc"


def _collect_archives(pack_dir: Path, explicit: list[str]) -> list[Path]:
    if explicit:
        paths = [Path(item) for item in explicit]
        missing = [p for p in paths if not p.is_file()]
        if missing:
            raise SystemExit(f"找不到指定整合包：{', '.join(str(p) for p in missing)}")
        return paths
    if not pack_dir.is_dir():
        raise SystemExit(f"整合包目录不存在：{pack_dir}")
    return sorted(
        p
        for p in pack_dir.iterdir()
        if p.is_file() and p.suffix.lower() in (".zip", ".mrpack")
    )


def _safe_test_instance_name(archive: Path) -> str:
    stem = archive.stem.replace(" ", "_")
    cleaned = "".join(ch if ch.isalnum() or ch in "._-" else "_" for ch in stem).strip("._ ")
    return f"e2e_{cleaned[:36] or 'pack'}"


def run_tier1(archives: list[Path]) -> tuple[int, int]:
    """L1：离线识别 + 覆盖文件安全解压冒烟（零网络）。"""
    print("=" * 72)
    print(f"[L1] 离线格式识别 + 覆盖文件解压冒烟（共 {len(archives)} 个压缩包）")
    print("=" * 72)
    ok_count = 0
    reject_count = 0

    for archive in archives:
        t0 = time.perf_counter()
        try:
            info = modpack.detect(archive)
        except modpack.ModpackError as exc:
            reject_count += 1
            print(f"  [REJECT] {archive.name} -> {exc}")
            continue

        # 在临时目录试跑完整覆盖解压与核心文件防覆写校验
        with tempfile.TemporaryDirectory(prefix="ge-e2e-t1-") as tmp:
            root = Path(tmp) / "inst"
            root.mkdir(parents=True, exist_ok=True)
            sentinel_json = root / "inst.json"
            sentinel_json.write_text('{"sentinel": true}', encoding="utf-8")

            extracted = 0
            skipped_unsafe = 0
            skipped_protected = 0
            skip_dirs = {d.lower() for d in info.skip_dirs}
            with zipfile.ZipFile(archive) as zf:
                index = modpack._zip_index(zf)
                for prefix in info.overrides:
                    for decoded, zinfo in index:
                        if decoded.endswith("/") or zinfo.is_dir():
                            continue
                        if modpack._is_zip_symlink(zinfo) or decoded in info.skip:
                            continue
                        if not decoded.startswith(prefix):
                            continue
                        rel = decoded[len(prefix) :]
                        if rel.split("/", 1)[0].lower() in skip_dirs:
                            continue
                        target = modpack._safe_target(root, rel)
                        if target is None:
                            skipped_unsafe += 1
                            continue
                        if modpack._is_protected_target(root, target, "inst"):
                            skipped_protected += 1
                            continue
                        target.parent.mkdir(parents=True, exist_ok=True)
                        with zf.open(zinfo) as src, target.open("wb") as dst:
                            shutil.copyfileobj(src, dst, length=1024 * 1024)
                        extracted += 1

            assert sentinel_json.read_text(encoding="utf-8") == '{"sentinel": true}', (
                f"{archive.name} 解压覆写了受保护的核心 JSON！"
            )

        dt = time.perf_counter() - t0
        ok_count += 1
        curse_cnt = sum(1 for f in info.files if f.project_id)
        print(
            f"  [OK]     {archive.name} ({dt:.2f}s)\n"
            f"           {info.summary()} | remote_files={len(info.files)} (curse={curse_cnt}) "
            f"| overrides_extracted={extracted} (unsafe={skipped_unsafe}, protected={skipped_protected})"
        )
        if info.notes:
            print(f"           notes={info.notes}")

    print(f"[L1 汇总] 识别并解压通过 {ok_count} 个，拒绝非整合包 {reject_count} 个\n")
    return ok_count, reject_count


def run_tier2(archives: list[Path], *, sample: int, source_mode: str, curse_api_key: str) -> int:
    """L2：真实 API 解析 + 抽样真下校验哈希（优先抽含空格/非 jar 文件）。"""
    print("=" * 72)
    print(f"[L2] 真实 API 解析 + 抽样真下验哈希（每包最多抽样 {sample} 个文件，源={source_mode}）")
    print("=" * 72)
    fetcher = Fetcher(sources=sources_for(source_mode), threads=4)
    failures = 0

    for archive in archives:
        try:
            info = modpack.detect(archive)
        except modpack.ModpackError:
            continue
        remote_entries = [f for f in info.files if f.urls or (f.project_id and f.file_id)]
        if not remote_entries:
            print(f"  [SKIP] {archive.name}（{info.provider}，无远程下载项）")
            continue

        t0 = time.perf_counter()
        resolved_jobs: list[tuple[str, list[str], str | None, str | None, int | None]] = []
        curse_entries = [f for f in remote_entries if not f.urls and f.project_id and f.file_id]
        if curse_entries:
            batch = modpack._resolve_curse_batch(curse_entries, curse_api_key)
            print(
                f"  [API]  {archive.name}: CurseForge 批量解析 {len(batch)}/{len(curse_entries)} "
                f"({time.perf_counter() - t0:.2f}s)"
            )
            if len(batch) < len(curse_entries):
                print(f"         [WARN] 有 {len(curse_entries) - len(batch)} 个条目未在批量结果中")
            for entry in curse_entries:
                key = (int(entry.project_id), int(entry.file_id))
                if key in batch:
                    rel, urls, sha1, size = batch[key]
                    resolved_jobs.append((entry.path or rel, urls, entry.sha1 or sha1, entry.sha512, entry.size or size))
        for entry in remote_entries:
            if entry.urls:
                resolved_jobs.append((entry.path, list(entry.urls), entry.sha1, entry.sha512, entry.size))

        # 优先挑含空格/特殊字符或非 .jar 的文件作为高价值抽样样本
        def _priority(item: tuple[str, list[str], str | None, str | None, int | None]) -> tuple[int, int, str]:
            rel = item[0]
            non_jar = 0 if not rel.lower().endswith(".jar") else 1
            special = 0 if any(ch in rel for ch in " []()+") else 1
            return (non_jar, special, rel)

        chosen = sorted(resolved_jobs, key=_priority)[:sample]
        with tempfile.TemporaryDirectory(prefix="ge-e2e-t2-") as tmp:
            root = Path(tmp)
            jobs = []
            for rel, urls, sha1, sha512, size in chosen:
                target = modpack._safe_target(root, rel)
                if target is None:
                    continue
                jobs.append(
                    DownloadJob(
                        urls=urls,
                        destination=target,
                        sha1=sha1,
                        sha512=sha512,
                        size=size,
                        label=rel,
                    )
                )
            t1 = time.perf_counter()
            report = fetcher.download_all(jobs)
            dt = time.perf_counter() - t1
            print(
                f"  [DL]   {archive.name}: 抽样 {len(jobs)} 个 -> 成功 {report.downloaded}, "
                f"失败 {len(report.failures)}, {report.bytes_written / 1048576:.2f} MB ({dt:.2f}s)"
            )
            for label, reason in report.failures:
                failures += 1
                print(f"         [FAIL] {label}: {reason[:160]}")
            for job in jobs:
                if job.destination.is_file():
                    print(f"         [VERIFIED] {job.label} ({job.destination.stat().st_size} B)")

    print(f"[L2 汇总] 抽样下载失败数：{failures}\n")
    return failures


def run_tier3(
    archives: list[Path],
    *,
    work_root: Path,
    source_mode: str,
    curse_api_key: str,
    keep: bool,
    threads: int,
    game_version: str | None = None,
) -> int:
    """L3：全链路真实安装 + launch.prepare(dry_run=True) 闭环验证。"""
    print("=" * 72)
    print(f"[L3] 全链路真机安装 + launch.prepare(dry_run=True)")
    print(f"     隔离工作目录：{work_root}")
    print("=" * 72)
    work_root.mkdir(parents=True, exist_ok=True)
    layout = GameLayout(work_root)
    fetcher = Fetcher(sources=sources_for(source_mode), threads=threads)
    failures = 0

    for archive in archives:
        instance = _safe_test_instance_name(archive)
        inst_dir = layout.version_dir(instance)
        if inst_dir.exists():
            shutil.rmtree(inst_dir)

        print(f"\n>>> 开始安装：{archive.name} -> 实例「{instance}」")
        t0 = time.perf_counter()
        stage_times: dict[str, float] = {}
        current_stage: list[str] = ["init"]
        stage_start: list[float] = [t0]

        def progress(stage: str, message: str) -> None:
            now = time.perf_counter()
            if stage != current_stage[0]:
                stage_times[current_stage[0]] = stage_times.get(current_stage[0], 0.0) + (
                    now - stage_start[0]
                )
                current_stage[0] = stage
                stage_start[0] = now
            # 刷屏类进度仅按节点打印，关键阶段完整输出
            if (
                stage in ("vanilla", "loader", "curse", "overrides", "done")
                or "失败" in message
                or "开始下载" in message
                or "下载 " in message
            ):
                print(f"  [{stage}] {message}", flush=True)

        try:
            info = modpack.detect(archive)
            report = modpack.install_modpack(
                layout,
                archive,
                instance_name=instance,
                info=info,
                game_version=game_version,
                curse_api_key=curse_api_key,
                fetcher=fetcher,
                progress=progress,
            )
            now = time.perf_counter()
            stage_times[current_stage[0]] = stage_times.get(current_stage[0], 0.0) + (
                now - stage_start[0]
            )
            total_dt = now - t0
            print(
                f"  [INSTALL] 完成 ({total_dt:.1f}s) | complete={report.complete} | "
                f"downloaded={report.downloads.downloaded}, skipped={report.downloads.skipped}, "
                f"failures={len(report.downloads.failures)}, unresolved={report.unresolved}"
            )
            print(
                "  [STAGES]  "
                + ", ".join(f"{k}={v:.1f}s" for k, v in stage_times.items() if k != "init")
            )
            if report.downloads.failures:
                failures += len(report.downloads.failures)
                for label, reason in report.downloads.failures[:10]:
                    print(f"    [DL-FAIL] {label}: {reason[:160]}")
            if report.unresolved:
                failures += report.unresolved

            # 检查 gelauncher-modpack.json 元数据可读，并汇报目录分布
            inst_root = layout.version_dir(instance)
            meta_path = inst_root / "gelauncher-modpack.json"
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
            assert meta["provider"] == info.provider
            dir_counts = {
                sub: sum(1 for f in (inst_root / sub).rglob("*") if f.is_file())
                for sub in ("mods", "resourcepacks", "shaderpacks", "config")
                if (inst_root / sub).is_dir()
            }
            if dir_counts:
                print(f"  [LAYOUT]  {dir_counts}")

            # 闭环验证：launch.prepare(dry_run=True)
            vjson = layout.load_json(instance)
            required_java = vjson.java_version
            chosen_java = find_java(required_java)
            if not java_major_compatible(required_java, chosen_java.major):
                # 尝试找完全兼容的 Java 8
                from gelauncher.core.java import installed_javas

                for candidate in installed_javas():
                    if java_major_compatible(required_java, candidate.major):
                        chosen_java = candidate
                        break

            opts = launch.LaunchOptions(
                layout=layout,
                version_id=instance,
                account=Account.offline("E2ETester"),
                java_path=chosen_java.path,
                isolated=True,
                dry_run=True,
            )
            plan = launch.prepare(opts)
            print(
                f"  [DRY-RUN] launch.prepare PASS! mainClass={plan.version.main_class} | "
                f"Java {plan.java.major} (required={required_java}) | "
                f"cmd_args={len(plan.command)} | warnings={len(plan.warnings)}"
            )
            for warn in plan.warnings[:5]:
                print(f"    [WARN] {warn}")
            if not java_major_compatible(required_java, plan.java.major):
                failures += 1
                print(
                    f"    [FAIL] Java 版本不兼容：需要 {required_java}，实际 {plan.java.major}"
                )
        except Exception as exc:  # noqa: BLE001
            failures += 1
            print(f"  [ERROR] {archive.name} 安装或启动检查失败：{exc}")
        finally:
            if not keep and inst_dir.exists():
                shutil.rmtree(inst_dir, ignore_errors=True)
                print(f"  [CLEAN] 已清理测试实例目录 {inst_dir.name}（保留 libraries/assets 缓存）")

    print(f"\n[L3 汇总] 失败/异常总数：{failures}\n")
    return failures


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="GeLauncher 真实整合包拟真端到端测试")
    parser.add_argument(
        "--tier",
        type=int,
        choices=(1, 2, 3),
        default=1,
        help="测试档位：1=离线识别+解压，2=真实API+抽样真下，3=全链路安装+launch dry-run",
    )
    parser.add_argument(
        "--pack-dir",
        type=Path,
        default=DEFAULT_PACK_DIR,
        help=f"整合包所在目录（只读，默认 {DEFAULT_PACK_DIR}）",
    )
    parser.add_argument(
        "--pack",
        action="append",
        default=[],
        help="显式指定一个或多个整合包路径（可重复传入）",
    )
    parser.add_argument(
        "--work-root",
        type=Path,
        default=DEFAULT_WORK_ROOT,
        help=f"L3 隔离安装目录（默认 {DEFAULT_WORK_ROOT}）",
    )
    parser.add_argument(
        "--source",
        choices=("auto", "official", "mirror"),
        default=None,
        help="下载源（默认沿用启动器配置）",
    )
    parser.add_argument("--sample", type=int, default=4, help="L2 每包抽样下载文件数（默认 4）")
    parser.add_argument("--threads", type=int, default=8, help="L3 下载并发数（默认 8）")
    parser.add_argument("--game-version", default=None, help="手动指定游戏版本（无 version JSON 的手动包用）")
    parser.add_argument("--keep", action="store_true", help="L3 结束后保留测试实例目录以便人工查看")
    args = parser.parse_args(argv)

    cfg = Config.load()
    source_mode = args.source or cfg.download_source or "auto"
    curse_api_key = modpack.effective_curse_api_key(cfg.curse_api_key)
    archives = _collect_archives(args.pack_dir, args.pack)

    if args.tier == 1:
        ok_count, _ = run_tier1(archives)
        return 0 if ok_count > 0 else 1
    if args.tier == 2:
        return 0 if run_tier2(archives, sample=args.sample, source_mode=source_mode, curse_api_key=curse_api_key) == 0 else 1
    return (
        0
        if run_tier3(
            archives,
            work_root=args.work_root,
            source_mode=source_mode,
            curse_api_key=curse_api_key,
            keep=args.keep,
            threads=args.threads,
            game_version=args.game_version,
        )
        == 0
        else 1
    )


if __name__ == "__main__":
    raise SystemExit(main())
