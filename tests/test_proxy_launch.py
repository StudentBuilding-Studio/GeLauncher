"""启动游戏时按需注入 HTTP(S) 代理 JVM 参数。"""

from __future__ import annotations

import json
from pathlib import Path

from gelauncher.core import launch as launch_module
from gelauncher.core import net
from gelauncher.core.java import JavaRuntime
from gelauncher.core.launch import LaunchOptions, prepare
from gelauncher.core.layout import GameLayout


def _make_layout(tmp_path: Path, jvm_args: list[str] | None = None) -> GameLayout:
    layout = GameLayout(tmp_path)
    version_dir = layout.version_dir("1.21.8")
    version_dir.mkdir(parents=True, exist_ok=True)
    payload = {
        "id": "1.21.8",
        "type": "release",
        "mainClass": "net.minecraft.client.main.Main",
        "arguments": {
            "jvm": ["-cp", "${classpath}", *(jvm_args or [])],
            "game": ["--version", "${version_name}"],
        },
        "libraries": [],
    }
    layout.version_json_path("1.21.8").write_text(
        json.dumps(payload), encoding="utf-8"
    )
    layout.version_jar_path("1.21.8").write_bytes(b"x")
    return layout


def _prepare(tmp_path: Path, monkeypatch, **kwargs):
    monkeypatch.setattr(
        launch_module,
        "find_java",
        lambda required, path: JavaRuntime(path=Path("java"), version="17.0.1"),
    )
    layout = kwargs.pop("layout", None) or _make_layout(tmp_path, kwargs.pop("jvm_args", None))
    return prepare(
        LaunchOptions(
            layout=layout,
            version_id="1.21.8",
            dry_run=True,
            **kwargs,
        )
    )


def test_prepare_injects_system_proxy_before_version_jvm_args(tmp_path, monkeypatch):
    monkeypatch.setattr(
        net,
        "jvm_proxy_arguments",
        lambda: (
            [
                "-Dhttp.proxyHost=127.0.0.1",
                "-Dhttp.proxyPort=7890",
                "-Dhttp.nonProxyHosts=localhost|127.*|[::1]",
            ],
            ["本地代理 127.0.0.1:7890 未响应，已改用直连"],
        ),
    )
    plan = _prepare(tmp_path, monkeypatch)
    command = plan.command
    assert "-Dhttp.proxyHost=127.0.0.1" in command
    assert command.index("-Dhttp.proxyHost=127.0.0.1") > command.index(
        "-Dfile.encoding=UTF-8"
    )
    assert command.index("-Dhttp.proxyHost=127.0.0.1") < command.index("-cp")
    assert "本地代理 127.0.0.1:7890 未响应，已改用直连" in plan.warnings


def test_prepare_skips_injection_when_extra_jvm_args_override(tmp_path, monkeypatch):
    called = []
    monkeypatch.setattr(
        net,
        "jvm_proxy_arguments",
        lambda: called.append(True) or (["-Dhttp.proxyHost=auto"], []),
    )
    plan = _prepare(
        tmp_path,
        monkeypatch,
        extra_jvm_args=("-Dhttp.proxyHost=user.proxy",),
    )
    assert called == []
    assert "-Dhttp.proxyHost=user.proxy" in plan.command
    assert "-Dhttp.proxyHost=auto" not in plan.command


def test_prepare_skips_injection_when_disabled(tmp_path, monkeypatch):
    called = []
    monkeypatch.setattr(
        net,
        "jvm_proxy_arguments",
        lambda: called.append(True) or (["-Dhttp.proxyHost=auto"], []),
    )
    plan = _prepare(tmp_path, monkeypatch, use_system_proxy=False)
    assert called == []
    assert not any("proxyHost" in item for item in plan.command)
