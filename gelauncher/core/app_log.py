"""启动器全局运行日志：内存环形缓冲 + 可选的磁盘追加写入。

纯标准库实现，不依赖 Tk，可在后台线程安全调用。
"""

from __future__ import annotations

import threading
from collections import deque
from datetime import datetime
from pathlib import Path


_LEVELS = ("INFO", "WARN", "ERROR", "LAUNCHER")


class AppLogger:
    def __init__(
        self,
        log_path: Path | None = None,
        *,
        max_lines: int = 2000,
        max_bytes: int = 20 * 1024 * 1024,
    ) -> None:
        self.log_path = Path(log_path) if log_path is not None else None
        self.max_lines = max_lines
        self.max_bytes = max_bytes
        self._lock = threading.RLock()
        self._buffer: deque[tuple[int, str]] = deque(maxlen=max_lines)
        self._seq = 0
        self._handle = None

    @staticmethod
    def _normalize_level(level: str) -> str:
        value = str(level or "").strip().upper()
        return value if value in _LEVELS else "INFO"

    def _rotate_locked(self) -> None:
        if self.log_path is None:
            return
        backup = self.log_path.with_name(self.log_path.name + ".1")
        try:
            if self._handle is not None:
                self._handle.close()
                self._handle = None
        except OSError:
            self._handle = None
        try:
            backup.unlink(missing_ok=True)
            if self.log_path.exists():
                self.log_path.replace(backup)
        except OSError:
            return
        try:
            self._handle = self.log_path.open("w", encoding="utf-8")
        except OSError:
            self._handle = None

    def _write_file_locked(self, lines: list[str]) -> None:
        if self.log_path is None:
            return
        try:
            if self._handle is None:
                self.log_path.parent.mkdir(parents=True, exist_ok=True)
                self._handle = self.log_path.open("a", encoding="utf-8")
            for line in lines:
                self._handle.write(line + "\n")
            self._handle.flush()
            if self._handle.tell() > self.max_bytes:
                self._rotate_locked()
        except OSError:
            try:
                if self._handle is not None:
                    self._handle.close()
            except OSError:
                pass
            self._handle = None

    def log(self, message: str, *, level: str = "INFO", scope: str = "") -> list[tuple[int, str]]:
        lvl = self._normalize_level(level)
        raw_lines = str(message).splitlines()
        if not raw_lines:
            return []
        scope_tag = f" [{scope}]" if scope else ""
        stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        formatted = [f"{stamp} [{lvl}]{scope_tag} {raw_lines[0]}"]
        formatted.extend(raw_lines[1:])
        entries: list[tuple[int, str]] = []
        with self._lock:
            for line in formatted:
                self._seq += 1
                entry = (self._seq, line)
                self._buffer.append(entry)
                entries.append(entry)
            self._write_file_locked(formatted)
        return entries

    def info(self, message: str, *, scope: str = "") -> list[tuple[int, str]]:
        return self.log(message, level="INFO", scope=scope)

    def warn(self, message: str, *, scope: str = "") -> list[tuple[int, str]]:
        return self.log(message, level="WARN", scope=scope)

    def error(self, message: str, *, scope: str = "") -> list[tuple[int, str]]:
        return self.log(message, level="ERROR", scope=scope)

    def launcher(self, message: str, *, scope: str = "") -> list[tuple[int, str]]:
        return self.log(message, level="LAUNCHER", scope=scope)

    def snapshot(self) -> list[tuple[int, str]]:
        with self._lock:
            return list(self._buffer)

    def snapshot_with_seq(self) -> tuple[int, list[tuple[int, str]]]:
        with self._lock:
            return self._seq, list(self._buffer)

    def latest_seq(self) -> int:
        with self._lock:
            return self._seq

    def lines(self) -> list[str]:
        with self._lock:
            return [line for _seq, line in self._buffer]

    def clear_buffer(self) -> None:
        with self._lock:
            self._buffer.clear()

    def close(self) -> None:
        with self._lock:
            if self._handle is not None:
                try:
                    self._handle.close()
                except OSError:
                    pass
                self._handle = None
