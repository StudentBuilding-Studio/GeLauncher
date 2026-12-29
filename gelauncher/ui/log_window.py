"""独立的日志窗口：一个游戏进程配一个（参考 HMCL）。

主窗口不再常驻日志区；日志窗口由"版本设置 → 启用日志窗口"控制是否自动打开，
也可以在版本详情页里手动打开。窗口关掉不影响游戏继续跑。
"""

from __future__ import annotations

import os
import re
import tkinter as tk
from datetime import datetime
from pathlib import Path
from tkinter import filedialog, messagebox

import customtkinter as ctk

from gelauncher.ui.widgets import Dialog, button

LEVEL_TAGS = {
    "ERROR": "#ff6b6b",
    "WARN": "#ffd166",
    "INFO": "#d4d4d4",
    "LAUNCHER": "#6fb3ff",
}


_TIMESTAMP_RE = re.compile(r"^(?:\[\d{2}:\d{2}:\d{2}\]|\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2}:\d{2})")
_LAUNCHER_PREFIXES = ("[LAUNCHER]", "[ERROR]", "[WARN]", "[INFO]")


class LogWindow(Dialog):
    def __init__(
        self,
        master: tk.Misc,
        version_id: str,
        *,
        log_path: Path | None = None,
        log_dir: Path | None = None,
        task: bool = False,
        on_cancel=None,
        title: str | None = None,
        initial_status: str | None = None,
        save_prefix: str | None = None,
        on_clear=None,
    ) -> None:
        super().__init__(master)
        self.version_id = version_id
        self.log_path = log_path
        self.log_dir = log_dir or (log_path.parent if log_path is not None else None)
        self._handle = None
        self.task = task
        self.on_cancel = on_cancel
        self.on_clear = on_clear
        self._save_prefix = save_prefix if save_prefix is not None else version_id
        self.cancel_button = None
        self.title(
            title
            if title is not None
            else f"{'安装/导入' if task else '日志'} - {version_id}"
        )
        self.geometry("900x480")
        self.minsize(560, 280)

        self.autoscroll = tk.BooleanVar(value=True)
        self.status_var = tk.StringVar(
            value=(
                initial_status
                if initial_status is not None
                else ("安装中…" if task else "等待游戏输出…")
            )
        )

        self._build()

    def _build(self) -> None:
        self.columnconfigure(0, weight=1)
        self.rowconfigure(1, weight=1)

        toolbar = ctk.CTkFrame(self, fg_color="transparent")
        toolbar.grid(row=0, column=0, sticky="ew", padx=10, pady=(10, 6))
        ctk.CTkCheckBox(
            toolbar,
            text="自动滚动",
            variable=self.autoscroll,
            font=ctk.CTkFont(family="Microsoft YaHei UI", size=12),
        ).pack(side="left")
        button(toolbar, "清空", self.clear, width=70, height=30).pack(side="left", padx=(10, 0))
        button(toolbar, "保存到…", self.save_as, width=90, height=30).pack(
            side="left", padx=(6, 0)
        )
        if self.log_dir is not None:
            button(toolbar, "打开日志目录", self.open_log_dir, width=106, height=30).pack(
                side="left", padx=(6, 0)
            )
        ctk.CTkLabel(
            toolbar,
            textvariable=self.status_var,
            anchor="e",
            text_color="#6b7280",
            font=ctk.CTkFont(family="Microsoft YaHei UI", size=12),
        ).pack(side="right", fill="x", expand=True)
        if self.task and self.on_cancel is not None:
            self.cancel_button = button(
                toolbar, "取消", self._do_cancel, width=80, height=30, accent=True
            )
            self.cancel_button.pack(side="right", padx=(8, 0))

        frame = ctk.CTkFrame(self, fg_color="transparent")
        frame.grid(row=1, column=0, sticky="nsew", padx=10, pady=(0, 10))
        frame.columnconfigure(0, weight=1)
        frame.rowconfigure(0, weight=1)

        self.text = tk.Text(
            frame,
            wrap="none",
            state="disabled",
            font="TkFixedFont",
            background="#1e1e1e",
            foreground="#d4d4d4",
            relief="flat",
            borderwidth=0,
            highlightthickness=0,
        )
        self.text.grid(row=0, column=0, sticky="nsew")
        for tag, color in LEVEL_TAGS.items():
            self.text.tag_configure(tag, foreground=color)

        from gelauncher.ui.scrollbar import Scrollbar

        yscroll = Scrollbar(
            frame, orientation="vertical", command=self.text.yview, fixed_bg="#1e1e1e"
        )
        yscroll.grid(row=0, column=1, sticky="ns")
        xscroll = Scrollbar(
            frame, orientation="horizontal", command=self.text.xview, fixed_bg="#1e1e1e"
        )
        xscroll.grid(row=1, column=0, sticky="ew")
        self.text.configure(yscrollcommand=yscroll.set, xscrollcommand=xscroll.set)

    def _do_cancel(self) -> None:
        if self.cancel_button is not None:
            self.cancel_button.configure(state="disabled", text="正在取消…")
        self.status_var.set("正在取消，等当前步骤结束…")
        if self.on_cancel is not None:
            self.on_cancel()

    # ------------------------------------------------------------------

    def start_session(self, label: str) -> None:
        """每次新操作打一条醒目的分隔线。"""
        stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        self.append("")
        self.append("=" * 24 + f" {stamp}  {label} " + "=" * 24)

    def _format_line(self, line: str) -> str:
        stripped = line.strip()
        if not stripped:
            return line
        if stripped.startswith(("====", "——")) or _TIMESTAMP_RE.match(stripped):
            return line
        if self.task or line.startswith(_LAUNCHER_PREFIXES):
            return f"[{datetime.now().strftime('%H:%M:%S')}] {line}"
        return line

    def append(self, line: str) -> None:
        line = self._format_line(line)
        tag = self._line_tag(line)
        self.text.configure(state="normal")
        self.text.insert("end", line + "\n", tag)
        # 长时间运行时限制 Text 里的行数，防止内存一直涨
        try:
            total = int(self.text.index("end-1c").split(".")[0])
            if total > 5000:
                self.text.delete("1.0", f"{total - 4000}.0")
        except (tk.TclError, ValueError):
            pass
        if self.autoscroll.get():
            self.text.see("end")
        self.text.configure(state="disabled")
        self._write_file(line)

    @staticmethod
    def _line_tag(line: str) -> str:
        for name in ("ERROR", "WARN", "LAUNCHER"):
            if f"[{name}" in line or f"/{name}]" in line:
                return name
        return "INFO"

    def load_lines(self, lines) -> None:
        """一次性载入历史日志行（不重复加时间戳，也不重复写文件）。"""
        items = list(lines)
        if not items:
            return
        self.text.configure(state="normal")
        try:
            for line in items:
                text = str(line)
                self.text.insert("end", text + "\n", self._line_tag(text))
            try:
                total = int(self.text.index("end-1c").split(".")[0])
                if total > 5000:
                    self.text.delete("1.0", f"{total - 4000}.0")
            except (tk.TclError, ValueError):
                pass
            if self.autoscroll.get():
                self.text.see("end")
        finally:
            self.text.configure(state="disabled")

    LOG_LIMIT = 20 * 1024 * 1024

    def _write_file(self, line: str) -> None:
        """日志窗口的内容也落盘；超过 20MB 自动轮转成 .1。"""
        if self.log_path is None:
            return
        try:
            if self._handle is None:
                self.log_path.parent.mkdir(parents=True, exist_ok=True)
                self._handle = self.log_path.open("a", encoding="utf-8")
            self._handle.write(line + "\n")
            self._handle.flush()
            if self._handle.tell() > self.LOG_LIMIT:
                self._handle.close()
                backup = self.log_path.with_name(self.log_path.name + ".1")
                try:
                    backup.unlink(missing_ok=True)
                    self.log_path.replace(backup)
                except OSError:
                    pass
                self._handle = self.log_path.open("w", encoding="utf-8")
        except OSError:
            self._handle = None

    def destroy(self) -> None:
        if self._handle is not None:
            try:
                self._handle.close()
            except OSError:
                pass
            self._handle = None
        super().destroy()

    def set_status(self, text: str) -> None:
        self.status_var.set(text)

    def clear(self) -> None:
        self.text.configure(state="normal")
        self.text.delete("1.0", "end")
        self.text.configure(state="disabled")
        if self.on_clear is not None:
            try:
                self.on_clear()
            except Exception:  # noqa: BLE001 - 回调失败不能影响清空按钮
                pass

    def save_as(self) -> None:
        content = self.text.get("1.0", "end").strip()
        if not content:
            messagebox.showinfo("没有内容", "日志还是空的", parent=self)
            return
        default = f"{self._save_prefix}-{datetime.now().strftime('%Y%m%d-%H%M%S')}.log"
        path = filedialog.asksaveasfilename(
            parent=self,
            defaultextension=".log",
            initialfile=default,
            filetypes=[("日志", "*.log")],
        )
        if not path:
            return
        Path(path).write_text(content, encoding="utf-8")
        self.set_status(f"已保存到 {path}")

    def open_log_dir(self) -> None:
        if self.log_dir is None:
            return
        try:
            self.log_dir.mkdir(parents=True, exist_ok=True)
            os.startfile(str(self.log_dir))  # noqa: S606
        except OSError as exc:
            messagebox.showerror("打不开日志目录", f"{self.log_dir}\n{exc}", parent=self)
