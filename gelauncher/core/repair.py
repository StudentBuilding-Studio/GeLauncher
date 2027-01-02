"""补全一个实例缺的文件：库 / assets / 客户端 jar / 日志配置。

黑屏、没声音、进不去世界，十有八九是 assets 或库没下全（比如安装时用了 --no-assets，
或者别的启动器装到一半）。这里按 sha1 只补缺的那部分。
"""

from __future__ import annotations

from dataclasses import dataclass, field

from . import inherit, install_vanilla as iv
from .inherit import InheritError
from .layout import GameLayout
from .models import VersionJsonError
from .net import DownloadJob, DownloadReport, Fetcher, for_bulk_assets
from .rules import Environment


class RepairError(RuntimeError):
    """没有可补的东西，或者版本 JSON 读不了。"""


@dataclass
class RepairReport:
    instance: str
    downloads: DownloadReport
    unresolved: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.downloads.failures and not self.unresolved


def _asset_jobs(layout: GameLayout, index_path) -> list[DownloadJob]:
    """把资源索引展开成下载任务（与安装时同一套逻辑）。"""
    return list(iv._asset_jobs(layout, index_path))


def repair_instance(
    layout: GameLayout,
    instance: str,
    *,
    fetcher: Fetcher,
    env: Environment | None = None,
    progress=None,
    curse_api_key: str = "",
    cancel=None,
) -> RepairReport:
    from . import modpack

    env = env or Environment()
    try:
        version = inherit.resolve(layout, instance)
    except (InheritError, VersionJsonError) as exc:
        raise RepairError(f"读不了 {instance} 的版本 JSON：{exc}") from exc

    jobs: list[DownloadJob] = []
    asset_jobs: list[DownloadJob] = []
    downloads = DownloadReport()
    had_tasks = False

    def on_repair_done(job: DownloadJob, _report: DownloadReport) -> None:
        nonlocal done
        done += 1
        if progress is not None and (done % step == 0 or done == total):
            progress("repair", done, total, job.describe())

    done = 0
    total = 0
    step = 1

    # 客户端 jar：实例目录里没有就补
    jar = version.jar or instance
    if not layout.version_jar_path(jar).is_file():
        client = version.downloads.get("client")
        if client and client.url:
            jobs.append(
                DownloadJob(
                    urls=[client.url],
                    destination=layout.version_jar_path(jar),
                    sha1=client.sha1,
                    size=client.size,
                    label=f"{jar}.jar",
                )
            )

    # 库
    jobs.extend(iv._library_jobs(layout, version, env))

    # assets 索引 + 对象
    if version.asset_index is not None:
        index = version.asset_index
        index_path = layout.asset_index_path(index.id)
        if not index_path.is_file() and index.url:
            index_job = DownloadJob(
                urls=[index.url],
                destination=index_path,
                sha1=index.sha1,
                size=index.size,
                label=f"indexes/{index.id}.json",
            )
            had_tasks = True
            done = 0
            total = 1
            step = 1

            def on_index_done(
                job: DownloadJob, _report: DownloadReport
            ) -> None:
                if progress is not None:
                    progress("repair", 1, 1, job.describe())

            downloads.merge(
                fetcher.download_all(
                    [index_job],
                    on_done=on_index_done,
                    should_stop=(cancel.cancelled if cancel else None),
                )
            )
        if index_path.is_file():
            asset_jobs.extend(iv._asset_jobs(layout, index.id))

    # 日志配置
    if version.logging is not None and version.logging.file.url:
        log_file = version.logging.file
        jobs.append(
            DownloadJob(
                urls=[log_file.url],
                destination=layout.log_config_path(log_file.id),
                sha1=log_file.sha1,
                size=log_file.size,
                label=f"log_configs/{log_file.id}",
            )
        )

    if jobs or asset_jobs:
        had_tasks = True
        total = len(jobs) + len(asset_jobs)
        done = 0
        step = 1 if total <= 20 else (10 if total <= 200 else 200)
        should_stop = cancel.cancelled if cancel else None
        if jobs:
            downloads.merge(
                fetcher.download_all(
                    jobs,
                    on_done=on_repair_done,
                    should_stop=should_stop,
                )
            )
        if asset_jobs:
            try:
                asset_fetcher = for_bulk_assets(fetcher)
            except Exception:  # noqa: BLE001 - 兼容测试替身
                asset_fetcher = fetcher
            downloads.merge(
                asset_fetcher.download_all(
                    asset_jobs,
                    on_done=on_repair_done,
                    should_stop=should_stop,
                )
            )

    modpack_result = modpack.repair_modpack_files(
        layout,
        instance,
        fetcher=fetcher,
        curse_api_key=curse_api_key,
        progress=progress,
        cancel=cancel,
    )
    checked = 0
    unresolved: list[str] = []
    notes: list[str] = []
    if modpack_result is not None:
        downloads.merge(modpack_result.downloads)
        checked = modpack_result.checked
        unresolved = list(modpack_result.unresolved)
        notes = list(modpack_result.notes)

    if not had_tasks and checked == 0 and not unresolved and not notes:
        raise RepairError("没有缺的文件")

    return RepairReport(
        instance=instance,
        downloads=downloads,
        unresolved=unresolved,
        notes=notes,
    )
