"""repair_instance：4 参数进度、inheritsFrom、缺失资源索引与整合包补全。"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from gelauncher.core import modpack
from gelauncher.core import repair as repair_module
from gelauncher.core.layout import GameLayout
from gelauncher.core.net import DownloadReport
from gelauncher.core.repair import RepairError, repair_instance


class FakeFetcher:
    def __init__(self, writer=None):
        self.jobs = []
        self.calls = []
        self.writer = writer

    def download_all(self, jobs, on_done=None, should_stop=None):
        report = DownloadReport()
        self.calls.append(list(jobs))
        for job in jobs:
            self.jobs.append(job)
            job.destination.parent.mkdir(parents=True, exist_ok=True)
            if self.writer is not None:
                self.writer(job)
            else:
                job.destination.write_bytes(b"data")
            report.downloaded += 1
            if on_done is not None:
                on_done(job, report)
        return report


def _write_version(layout: GameLayout, version_id: str, payload: dict) -> None:
    path = layout.version_json_path(version_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload), encoding="utf-8")


def test_repair_progress_uses_four_arguments(tmp_path):
    layout = GameLayout(tmp_path / ".minecraft")
    _write_version(
        layout,
        "inst",
        {
            "id": "inst",
            "downloads": {
                "client": {"url": "https://example/client.jar", "sha1": None, "size": 4}
            },
            "logging": {
                "client": {
                    "file": {
                        "id": "log.xml",
                        "url": "https://example/log.xml",
                        "sha1": None,
                        "size": 4,
                    },
                    "argument": "-Dlog4j.configurationFile=${path}",
                    "type": "log4j2-xml",
                }
            },
        },
    )
    progress_calls = []

    def app_style_progress(stage: str, done: int, total: int, label: str) -> None:
        progress_calls.append((stage, done, total, label))

    fetcher = FakeFetcher()
    report = repair_instance(
        layout, "inst", fetcher=fetcher, progress=app_style_progress
    )
    assert report.ok
    assert report.downloads.downloaded == 2
    assert len(progress_calls) == 2
    assert progress_calls[-1][:3] == ("repair", 2, 2)
    assert all(len(call) == 4 for call in progress_calls)


def test_repair_inherits_from_parent_and_missing_asset_index(tmp_path):
    layout = GameLayout(tmp_path / ".minecraft")
    digest = "aa" * 20
    _write_version(
        layout,
        "1.20.1",
        {
            "id": "1.20.1",
            "downloads": {
                "client": {"url": "https://example/client.jar", "sha1": None, "size": 4}
            },
            "assetIndex": {
                "id": "26",
                "url": "https://example/26.json",
                "sha1": None,
                "size": 50,
            },
        },
    )
    _write_version(layout, "child", {"id": "child", "inheritsFrom": "1.20.1"})

    def writer(job):
        if job.destination.name == "26.json":
            job.destination.write_text(
                json.dumps({"objects": {"a.txt": {"hash": digest, "size": 4}}}),
                encoding="utf-8",
            )
        else:
            job.destination.write_bytes(b"data")

    fetcher = FakeFetcher(writer=writer)
    progress_calls = []
    report = repair_instance(
        layout,
        "child",
        fetcher=fetcher,
        progress=lambda stage, done, total, label: progress_calls.append(
            (stage, done, total, label)
        ),
    )
    assert report.ok
    assert layout.version_jar_path("1.20.1").is_file()
    assert layout.asset_index_path("26").is_file()
    assert layout.asset_object_path(digest).is_file()
    assert report.downloads.downloaded == 3
    assert progress_calls


def test_repair_inherits_cycle_raises_repair_error(tmp_path):
    layout = GameLayout(tmp_path / ".minecraft")
    _write_version(layout, "a", {"id": "a", "inheritsFrom": "b"})
    _write_version(layout, "b", {"id": "b", "inheritsFrom": "a"})
    with pytest.raises(RepairError):
        repair_instance(layout, "a", fetcher=FakeFetcher())


def test_repair_merges_modpack_files_and_keeps_notes(tmp_path):
    layout = GameLayout(tmp_path / ".minecraft")
    _write_version(layout, "pack", {"id": "pack"})
    root = layout.version_dir("pack")
    metadata = {
        "provider": "Modrinth",
        "files": ["mods/a.jar"],
        "failed": ["mods/a.jar"],
        "unresolved": [],
        "manifestFiles": [
            {
                "path": "mods/a.jar",
                "urls": ["https://cdn.example/a.jar"],
                "sha1": None,
                "sha512": None,
                "size": None,
                "projectId": None,
                "fileId": None,
                "required": True,
            }
        ],
    }
    (root / "gelauncher-modpack.json").write_text(
        json.dumps(metadata), encoding="utf-8"
    )
    progress_calls = []
    report = repair_instance(
        layout,
        "pack",
        fetcher=FakeFetcher(),
        progress=lambda stage, done, total, label: progress_calls.append(
            (stage, done, total, label)
        ),
    )
    assert report.ok
    assert report.downloads.downloaded == 1
    assert report.unresolved == []
    assert report.notes == []
    assert progress_calls and progress_calls[0][:3] == ("modpack", 1, 1)
    assert (root / "mods" / "a.jar").read_bytes() == b"data"


def test_repair_reports_nothing_to_repair(tmp_path):
    layout = GameLayout(tmp_path / ".minecraft")
    _write_version(layout, "empty", {"id": "empty"})
    with pytest.raises(RepairError, match="没有缺的文件"):
        repair_instance(layout, "empty", fetcher=FakeFetcher())


def test_repair_uses_for_bulk_assets_for_asset_objects(tmp_path, monkeypatch):
    layout = GameLayout(tmp_path / ".minecraft")
    digest = "bb" * 20
    _write_version(
        layout,
        "bulk",
        {
            "id": "bulk",
            "assetIndex": {"id": "26", "sha1": None, "size": 10},
        },
    )
    index_path = layout.asset_index_path("26")
    index_path.parent.mkdir(parents=True, exist_ok=True)
    index_path.write_text(
        json.dumps({"objects": {"b.txt": {"hash": digest, "size": 4}}}),
        encoding="utf-8",
    )
    called = []

    def fake_bulk(fetcher):
        called.append(fetcher)
        return fetcher

    monkeypatch.setattr(repair_module, "for_bulk_assets", fake_bulk)
    progress_calls = []
    report = repair_instance(
        layout,
        "bulk",
        fetcher=FakeFetcher(),
        progress=lambda stage, done, total, label: progress_calls.append(
            (stage, done, total, label)
        ),
    )
    assert report.ok
    assert called
    assert layout.asset_object_path(digest).is_file()
    assert progress_calls and progress_calls[-1][:3] == ("repair", 1, 1)
