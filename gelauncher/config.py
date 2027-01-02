"""启动器自己的配置（放在 %APPDATA%\\GeLauncher\\config.json）。

结构分三块：
- 全局：游戏目录、默认 Java、默认内存、默认是否开日志窗口；
- 账号：离线账号名列表 + 当前选中的那个；
- 实例：按版本 id 存"这个版本自己的设置"（HMCL 的"版本设置"）。

老版本的配置文件只有 username/max_memory_mb 等字段，load() 会补上缺省值，
不会因为字段变多而炸掉。
"""

from __future__ import annotations

import json
import os
import threading
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path
from typing import Any


def config_dir() -> Path:
    override = os.environ.get("GELAUNCHER_CONFIG_DIR", "").strip()
    if override:
        return Path(override)
    base = os.environ.get("APPDATA")
    root = Path(base) if base else Path.home()
    return root / "GeLauncher"


def managed_java_dir() -> Path:
    """启动器自己下载的 Java（Temurin）统一放在配置目录下，而不是游戏目录。"""
    return config_dir() / "java"


def meta_cache_dir() -> Path:
    """元数据缓存目录：放在配置目录下，跨游戏目录复用。"""
    return config_dir() / "cache" / "meta"


def app_logs_dir() -> Path:
    """启动器自身运行日志目录（放在配置目录下）。"""
    return config_dir() / "logs"


def app_log_path() -> Path:
    """启动器自身运行日志文件。"""
    return app_logs_dir() / "gelauncher.log"


def updates_dir() -> Path:
    """自动更新下载/暂存目录（放在配置目录下）。"""
    return config_dir() / "updates"


def config_path() -> Path:
    return config_dir() / "config.json"


_SAVE_LOCK = threading.RLock()

DEFAULT_INSTANCE = {
    "max_memory_mb": None,   # None = 用全局默认
    "java_path": "",         # 空 = 自动查找
    "show_log_window": None,  # None = 用全局默认
    "width": None,
    "height": None,
    #: 追加的 JVM 参数（空格分隔，如 "-XX:+UseG1GC -XX:MaxGCPauseMillis=50"）
    "jvm_args": "",
    #: 进程优先级："idle"/"below"/"normal"/"above"/"high"；None = 用全局默认
    "process_priority": None,
}


def _norm(path: str) -> str:
    """路径比较用的规范形式：统一分隔符 + 忽略大小写。

    Windows 上 ``D:/x`` 和 ``D:\\x`` 是同一个目录，但字符串不相等；
    不做这一步，目录列表会出现同一个文件夹两次。
    """
    return os.path.normcase(os.path.normpath(str(path)))


def _clean_path(path: str) -> str:
    return str(Path(path))


def _looks_like_guid(text: str) -> bool:
    """租户 id 的粗略形状检查（8-4-4-4-12）。"""
    import re

    return bool(re.fullmatch(r"[0-9a-fA-F]{8}(-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}", text or ""))


@dataclass
class Config:
    # ---- 全局 ----
    game_dir: str = ""
    #: 已添加过的游戏目录（版本页左侧的"目录列表"）
    game_dirs: list[str] = field(default_factory=list)
    java_path: str = ""
    #: 已知的 java.exe 路径（下拉框的候选项，检测/手动添加都会往里放）
    java_paths: list[str] = field(default_factory=list)
    max_memory_mb: int = 2048
    width: int | None = None
    height: int | None = None
    show_log_window: bool = False
    #: 下载源："auto" / "official" / "mirror"
    download_source: str = "auto"
    #: 下载代理："auto" / "direct" / "system"
    download_proxy: str = "auto"
    #: 同时下载的文件数量（1..64）
    download_threads: int = 16
    #: 大文件是否启用 HTTP Range 分片并行下载
    download_split: bool = True
    #: CurseForge API key（导入 CurseForge 整合包时用来查文件名和下载地址）
    curse_api_key: str = ""
    #: 主窗口最后的位置/尺寸（"1040x680+100+50"）
    window_geometry: str = ""
    #: 默认 JVM 参数（实例没写就用这个）
    jvm_args: str = ""
    #: 默认进程优先级（实例没写就用这个）
    process_priority: str = "normal"
    #: 外观："system" 跟随系统 / "light" 浅色 / "dark" 深色
    appearance: str = "system"
    #: 启动时是否自动检查更新
    auto_check_update: bool = True
    #: 用户选择"跳过此版本"的版本号
    skipped_update_version: str = ""

    # ---- 账号 ----
    accounts: list[str] = field(default_factory=lambda: ["Player"])
    selected_account: str = "Player"
    #: "offline" 或 "msa"
    selected_account_type: str = "offline"
    #: 微软登录用的 Azure 应用 client id（见 msa-setup.md）
    msa_client_id: str = ""
    #: 登录端点：个人账号 consumers；组织租户（Power Apps/学生/朋友的 Azure）用 common
    msa_authority: str = "consumers"
    #: 已登录的微软账号：[{type,name,uuid,refresh_token,access_token,expires_at,xuid}]
    msa_accounts: list[dict[str, Any]] = field(default_factory=list)

    # ---- 实例 ----
    instances: dict[str, dict[str, Any]] = field(default_factory=dict)

    # 兼容老字段：CLI 的 --username 默认值用它
    username: str = "Player"

    # ---------------------------------------------------------------- 读写

    @classmethod
    def load(cls, path: Path | None = None) -> "Config":
        path = path or config_path()
        backup_path = path.with_name(f"{path.name}.bak")
        config = cls()
        raw: Any = None
        if path.is_file():
            try:
                raw = json.loads(path.read_text(encoding="utf-8"))
            except json.JSONDecodeError:
                # 不要静默清空：留一份损坏文件，并尝试从 .bak 自动恢复
                try:
                    import time as _time

                    corrupt = path.with_name(
                        f"{path.name}.corrupt-{_time.strftime('%Y%m%d-%H%M%S')}"
                    )
                    path.replace(corrupt)
                except OSError:
                    pass
                raw = None
            except OSError:
                raw = None
        if not isinstance(raw, dict) and backup_path.is_file():
            try:
                recovered = json.loads(backup_path.read_text(encoding="utf-8"))
                if isinstance(recovered, dict):
                    raw = recovered
            except (json.JSONDecodeError, OSError):
                raw = None
        if isinstance(raw, dict):
            config._apply(raw)
        if not config.game_dir:
            from .core.layout import default_game_dir

            config.game_dir = str(default_game_dir())
        config._normalize()
        return config

    def _apply(self, raw: dict) -> None:
        known = {item.name for item in fields(self)}
        for key, value in raw.items():
            if key in known and value is not None:
                setattr(self, key, value)
        # 老版本只有一个 username：当成账号列表的初始值
        legacy = raw.get("username")
        if isinstance(legacy, str) and legacy and not raw.get("accounts"):
            self.accounts = [legacy]
            self.selected_account = legacy

    def _normalize(self) -> None:
        self.accounts = [name for name in (self.accounts or []) if isinstance(name, str) and name.strip()]
        if not self.accounts:
            self.accounts = ["Player"]

        # 微软账号：去掉没名字/没 refresh token 的坏记录
        cleaned_msa = []
        for entry in self.msa_accounts or []:
            if not isinstance(entry, dict):
                continue
            name = str(entry.get("name") or "").strip()
            if not name:
                continue
            cleaned_msa.append(dict(entry, type="msa", name=name))
        self.msa_accounts = cleaned_msa

        self.selected_account_type = (
            "msa" if self.selected_account_type == "msa" else "offline"
        )
        if not self._account_exists(self.selected_account, self.selected_account_type):
            self.selected_account_type = "offline"
            self.selected_account = self.accounts[0]
            if self.msa_accounts and not self.accounts:
                self.selected_account_type = "msa"
                self.selected_account = self.msa_accounts[0]["name"]
        if self.username not in self.accounts and not self._account_exists(
            self.username, "msa"
        ):
            self.username = self.selected_account
        if not isinstance(self.instances, dict):
            self.instances = {}

        if self.msa_authority not in ("consumers", "common"):
            # 兜底：单租户应用可以在这里直接填租户 id；其它乱值回落到 consumers
            value = (self.msa_authority or "").strip()
            self.msa_authority = value if _looks_like_guid(value) else "consumers"

        if self.download_source not in ("auto", "official", "mirror"):
            self.download_source = "auto"
        if self.download_proxy not in ("auto", "direct", "system"):
            self.download_proxy = "auto"

        from .core.net import (
            DEFAULT_DOWNLOAD_THREADS,
            MAX_DOWNLOAD_THREADS,
            MIN_DOWNLOAD_THREADS,
        )

        if isinstance(self.download_threads, bool):
            self.download_threads = DEFAULT_DOWNLOAD_THREADS
        else:
            try:
                threads = int(self.download_threads)
            except (TypeError, ValueError):
                threads = DEFAULT_DOWNLOAD_THREADS
            self.download_threads = max(
                MIN_DOWNLOAD_THREADS, min(MAX_DOWNLOAD_THREADS, threads)
            )
        self.download_split = bool(self.download_split)

        if self.appearance not in ("system", "light", "dark"):
            self.appearance = "system"

        self.auto_check_update = bool(self.auto_check_update)
        self.skipped_update_version = str(self.skipped_update_version or "").strip()

        # 目录列表：统一分隔符、去重，并保证当前目录排在最前面
        dirs = [d for d in (self.game_dirs or []) if isinstance(d, str) and d.strip()]
        seen: set[str] = set()
        unique: list[str] = []
        if self.game_dir:
            cleaned = _clean_path(self.game_dir)
            unique.append(cleaned)
            seen.add(_norm(cleaned))
        for directory in dirs:
            cleaned = _clean_path(directory)
            key = _norm(cleaned)
            if key not in seen:
                seen.add(key)
                unique.append(cleaned)
        self.game_dirs = unique
        if unique:
            self.game_dir = unique[0]

        # Java 列表：去重
        methods: list[str] = []
        seen_java: set[str] = set()
        for path in self.java_paths or []:
            if not isinstance(path, str) or not path.strip():
                continue
            cleaned = _clean_path(path)
            key = _norm(cleaned)
            if key in seen_java:
                continue
            seen_java.add(key)
            methods.append(cleaned)
        self.java_paths = methods

    # ---------------------------------------------------------------- 目录 / Java

    def add_game_dir(self, path: str) -> bool:
        cleaned = _clean_path(path)
        key = _norm(cleaned)
        exists = {_norm(d) for d in self.game_dirs}
        self.game_dir = cleaned
        if key in exists:
            return False
        self.game_dirs.insert(0, cleaned)
        return True

    def forget_game_dir(self, path: str) -> None:
        key = _norm(path)
        self.game_dirs = [d for d in self.game_dirs if _norm(d) != key]
        if _norm(self.game_dir) == key:
            self.game_dir = self.game_dirs[0] if self.game_dirs else ""

    def add_java_path(self, path: str) -> bool:
        cleaned = _clean_path(path)
        if not cleaned.strip():
            return False
        with _SAVE_LOCK:
            if _norm(cleaned) in {_norm(p) for p in self.java_paths}:
                return False
            self.java_paths.append(cleaned)
            return True

    def java_choices(self) -> list[str]:
        """下拉框的候选：已知路径 + 当前默认（如果不在列表里）。"""
        choices = list(self.java_paths)
        if self.java_path and _norm(self.java_path) not in {_norm(p) for p in choices}:
            choices.insert(0, self.java_path)
        return choices

    def save(self, path: Path | None = None) -> Path:
        """原子写：先更新 .bak 滚动备份，再写 .tmp 并 os.replace，防止崩溃/误覆盖丢配置。"""
        path = path or config_path()
        with _SAVE_LOCK:
            path.parent.mkdir(parents=True, exist_ok=True)
            if path.is_file():
                try:
                    existing = path.read_bytes()
                    if len(existing) > 2:
                        bak = path.with_name(f"{path.name}.bak")
                        bak_tmp = path.with_name(
                            f".{path.name}.bak.{os.getpid()}.{threading.get_ident()}.tmp"
                        )
                        bak_tmp.write_bytes(existing)
                        os.replace(bak_tmp, bak)
                except OSError:
                    pass
            payload = {key: value for key, value in asdict(self).items()}
            tmp = path.with_name(
                f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp"
            )
            tmp.write_text(
                json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
            )
            os.replace(tmp, path)
        return path

    def game_dir_path(self) -> Path:
        from .core.layout import default_game_dir

        return Path(self.game_dir) if self.game_dir else default_game_dir()

    # ---------------------------------------------------------------- 账号

    def _account_exists(self, name: str, kind: str) -> bool:
        if not name:
            return False
        if kind == "msa":
            return any(entry.get("name") == name for entry in self.msa_accounts)
        return name in self.accounts

    def msa_account(self, name: str) -> dict[str, Any] | None:
        for entry in self.msa_accounts:
            if entry.get("name") == name:
                return entry
        return None

    def account_entries(self) -> list[dict[str, Any]]:
        """给界面用的统一列表：离线在前，微软在后。"""
        entries = [
            {"kind": "offline", "name": name, "uuid": "", "detail": "离线"}
            for name in self.accounts
        ]
        entries.extend(
            {
                "kind": "msa",
                "name": entry.get("name", ""),
                "uuid": entry.get("uuid", ""),
                "detail": "微软",
            }
            for entry in self.msa_accounts
        )
        return entries

    def current_account(self) -> dict[str, Any]:
        if self.selected_account_type == "msa":
            entry = self.msa_account(self.selected_account) or {}
            return {
                "kind": "msa",
                "name": self.selected_account,
                "uuid": entry.get("uuid", ""),
            }
        return {"kind": "offline", "name": self.selected_account, "uuid": ""}

    def add_account(self, name: str) -> bool:
        """添加离线账号，并设为当前。"""
        name = name.strip()
        if not name or name in self.accounts:
            return False
        self.accounts.append(name)
        self.select_account(name, "offline")
        return True

    def add_msa_account(self, record: dict[str, Any]) -> bool:
        """添加/更新微软账号（同名覆盖），并设为当前。"""
        name = str(record.get("name") or "").strip()
        if not name:
            return False
        cleaned = dict(record, type="msa", name=name)
        for index, entry in enumerate(self.msa_accounts):
            if entry.get("name") == name or (
                entry.get("uuid") and entry.get("uuid") == cleaned.get("uuid")
            ):
                self.msa_accounts[index] = cleaned
                break
        else:
            self.msa_accounts.append(cleaned)
        self.select_account(name, "msa")
        return True

    def remove_account(self, name: str) -> bool:
        """删除离线账号（保留旧接口语义）。"""
        if name not in self.accounts:
            return False
        self.accounts.remove(name)
        if not self.accounts:
            self.accounts = ["Player"]
        if self.selected_account == name and self.selected_account_type == "offline":
            self.select_account(self.accounts[0], "offline")
        self.username = self.selected_account
        return True

    def remove_msa_account(self, name: str) -> bool:
        before = len(self.msa_accounts)
        self.msa_accounts = [e for e in self.msa_accounts if e.get("name") != name]
        if len(self.msa_accounts) == before:
            return False
        if self.selected_account == name and self.selected_account_type == "msa":
            self.selected_account_type = "offline"
            self.selected_account = self.accounts[0]
            self.username = self.selected_account
        return True

    def select_account(self, name: str, kind: str = "offline") -> bool:
        kind = "msa" if kind == "msa" else "offline"
        if not self._account_exists(name, kind):
            return False
        self.selected_account = name
        self.selected_account_type = kind
        self.username = name
        return True

    # ---------------------------------------------------------------- 实例

    def instance_key(self, version_id: str, root: str | Path | None = None) -> str:
        """实例设置的键：完整游戏目录（normcase）+ 实例名。

        不同目录里可以存在同名实例，它们的设置必须互不影响。
        """
        base = Path(root) if root is not None else self.game_dir_path()
        try:
            base = base.resolve()
        except OSError:
            pass
        return f"{os.path.normcase(str(base))}|{version_id}"

    def instance(self, version_id: str, root: str | Path | None = None) -> dict[str, Any]:
        """返回该版本"生效的"设置（实例值优先，缺的用全局默认）。"""
        stored = self.instances.get(self.instance_key(version_id, root)) or {}
        merged = dict(DEFAULT_INSTANCE)
        merged.update({k: v for k, v in stored.items() if k in DEFAULT_INSTANCE})
        if merged["max_memory_mb"] in (None, ""):
            merged["max_memory_mb"] = self.max_memory_mb
        if merged["show_log_window"] is None:
            merged["show_log_window"] = self.show_log_window
        if not merged["java_path"]:
            merged["java_path"] = self.java_path
        if merged["width"] in (None, ""):
            merged["width"] = self.width
        if merged["height"] in (None, ""):
            merged["height"] = self.height
        if not merged["jvm_args"]:
            merged["jvm_args"] = self.jvm_args
        if merged["process_priority"] in (None, ""):
            merged["process_priority"] = self.process_priority or "normal"
        return merged

    def update_instance(
        self, version_id: str, root: str | Path | None = None, **values: Any
    ) -> None:
        key = self.instance_key(version_id, root)
        current = dict(self.instances.get(key) or {})
        current.update(values)
        self.instances[key] = current

    def forget_instance(self, version_id: str, root: str | Path | None = None) -> None:
        self.instances.pop(self.instance_key(version_id, root), None)
