"""发现新版本弹窗：展示更新说明、下载进度与跳过/取消入口。"""

from __future__ import annotations

import re
import threading
import tkinter as tk
import webbrowser

import customtkinter as ctk

from gelauncher import __version__
from gelauncher.config import updates_dir
from gelauncher.core import updater
from gelauncher.core.cancel import CancelToken
from gelauncher.core.updater import UpdateInfo
from gelauncher.ui import theme
from gelauncher.ui.scrollbar import Scrollbar
from gelauncher.ui.widgets import Dialog, button


class UpdateDialog(Dialog):
    """自动更新提示窗：源码模式只引导下载，可自更新模式可下载并应用。"""

    def __init__(
        self,
        master,
        app,
        info: UpdateInfo,
        *,
        can_self_update_fn=None,
    ) -> None:
        self.app = app
        self.info = info
        self._can_self_update_fn = can_self_update_fn or updater.can_self_update
        try:
            can_update, target_exe, _mode = self._can_self_update_fn()
        except Exception:  # noqa: BLE001
            can_update, target_exe = False, None
        self._can_self_update = bool(can_update)
        self._target_exe = target_exe

        self._downloading = False
        self._cancel_token: CancelToken | None = None
        self._download_thread: threading.Thread | None = None
        self._destroyed = False

        super().__init__(master)
        self.title(f"发现新版本 {info.version}")
        self.geometry("560x440")
        self.minsize(480, 360)
        try:
            self.transient(master)
        except Exception:  # noqa: BLE001
            pass

        body = ctk.CTkFrame(self, fg_color="transparent")
        body.pack(fill="both", expand=True, padx=20, pady=(16, 14))
        body.columnconfigure(0, weight=1)
        body.rowconfigure(1, weight=1)

        header = ctk.CTkFrame(body, fg_color="transparent")
        header.grid(row=0, column=0, sticky="ew")
        header.columnconfigure(0, weight=1)
        title_row = ctk.CTkFrame(header, fg_color="transparent")
        title_row.grid(row=0, column=0, sticky="w")
        ctk.CTkLabel(
            title_row,
            text="发现新版本",
            anchor="w",
            font=ctk.CTkFont(family="Microsoft YaHei UI", size=17, weight="bold"),
        ).pack(side="left")
        self.version_badge_label = ctk.CTkLabel(
            title_row,
            text=f"{__version__} → {info.version}",
            corner_radius=6,
            fg_color=("#e6ebf2", "#272c36"),
            text_color=theme.TEXT,
            padx=8,
            pady=2,
            font=ctk.CTkFont(family="Microsoft YaHei UI", size=11),
        )
        self.version_badge_label.pack(side="left", padx=(10, 0))

        source_label = "CNB 国内镜像" if info.source == "cnb" else "GitHub"
        if info.size > 0:
            size_text = f"{info.size / (1024 * 1024):.1f} MB"
        else:
            size_text = "未知大小"
        meta_row = ctk.CTkFrame(header, fg_color="transparent")
        meta_row.grid(row=1, column=0, sticky="ew", pady=(6, 0))
        self.source_meta_label = ctk.CTkLabel(
            meta_row,
            text=f"来源  {source_label}",
            anchor="w",
            text_color=theme.MUTED,
            font=ctk.CTkFont(family="Microsoft YaHei UI", size=11),
        )
        self.source_meta_label.pack(side="left")
        self.size_meta_label = ctk.CTkLabel(
            meta_row,
            text=f"大小  {size_text}",
            anchor="e",
            text_color=theme.MUTED,
            font=ctk.CTkFont(family="Microsoft YaHei UI", size=11),
        )
        self.size_meta_label.pack(side="right")

        card = ctk.CTkFrame(body, corner_radius=12, fg_color=theme.CARD)
        card.grid(row=1, column=0, sticky="nsew", pady=(12, 8))
        card.columnconfigure(0, weight=1)
        card.rowconfigure(0, weight=1)

        self._notes_frame = tk.Frame(card, highlightthickness=0, bd=0)
        theme.tag_surface(self._notes_frame, theme.CARD)
        self._notes_frame.grid(row=0, column=0, sticky="nsew", padx=12, pady=12)
        self._notes_frame.columnconfigure(0, weight=1)
        self._notes_frame.rowconfigure(0, weight=1)

        self.notes_text = tk.Text(
            self._notes_frame,
            wrap="word",
            bd=0,
            relief="flat",
            highlightthickness=0,
            padx=4,
            pady=2,
            font=("Microsoft YaHei UI", 10),
        )
        theme.tag_surface(self.notes_text, theme.CARD, fg_token=theme.TEXT)
        self.notes_text.grid(row=0, column=0, sticky="nsew")
        self._notes_scrollbar = Scrollbar(
            self._notes_frame,
            orientation="vertical",
            command=self.notes_text.yview,
            surface_token=theme.CARD,
        )
        self._notes_scrollbar.grid(row=0, column=1, sticky="ns", padx=(6, 0))
        self.notes_text.configure(yscrollcommand=self._notes_scrollbar.set)
        self._configure_notes_tags()
        self._render_notes(info.notes or "该版本未附带更新说明。")
        self.notes_text.configure(state="disabled")

        progress_area = ctk.CTkFrame(body, fg_color="transparent")
        progress_area.grid(row=2, column=0, sticky="ew", pady=(2, 8))
        progress_area.columnconfigure(0, weight=1)

        self.progress_bar = ctk.CTkProgressBar(progress_area, mode="determinate")
        self.progress_bar.set(0)
        self.progress_bar.grid(row=0, column=0, sticky="ew", pady=(0, 6))
        self.progress_bar.grid_remove()
        self.progress = self.progress_bar

        self.status_var = tk.StringVar(value="")
        self.status_label = ctk.CTkLabel(
            progress_area,
            textvariable=self.status_var,
            anchor="w",
            justify="left",
            wraplength=500,
            text_color=theme.MUTED,
            font=ctk.CTkFont(family="Microsoft YaHei UI", size=11),
        )
        self.status_label.grid(row=1, column=0, sticky="ew")

        self.buttons_frame = ctk.CTkFrame(body, fg_color="transparent")
        self.buttons_frame.grid(row=3, column=0, sticky="ew")

        if self._can_self_update:
            self.status_var.set("点击「立即更新」下载并安装新版本。")
            self.update_button = button(
                self.buttons_frame,
                "立即更新",
                self._start_update,
                accent=True,
                width=110,
            )
            self.skip_button = button(
                self.buttons_frame,
                "跳过此版本",
                self._skip_version,
                width=110,
            )
            self.later_button = button(
                self.buttons_frame,
                "稍后提醒",
                self._on_later_or_cancel,
                width=110,
            )
            self.later_button.pack(side="right")
            self.skip_button.pack(side="right", padx=(0, 8))
            self.update_button.pack(side="right", padx=(0, 8))
        else:
            self.status_var.set(
                "当前为源码或目录版运行，不支持原地更新，请前往发布页手动下载"
            )
            self.open_page_button = button(
                self.buttons_frame,
                "打开下载页",
                self._open_download_page,
                accent=True,
                width=120,
            )
            self.download_button = self.open_page_button
            self.skip_button = button(
                self.buttons_frame,
                "跳过此版本",
                self._skip_version,
                width=110,
            )
            self.later_button = button(
                self.buttons_frame,
                "稍后提醒",
                self._on_later_or_cancel,
                width=110,
            )
            self.later_button.pack(side="right")
            self.skip_button.pack(side="right", padx=(0, 8))
            self.open_page_button.pack(side="right", padx=(0, 8))

        self.protocol("WM_DELETE_WINDOW", self._on_close)
        self.bind("<Escape>", lambda _e: self._on_later_or_cancel())
        theme.on_change(self._sync_native_theme)
        self._sync_native_theme()
        self.after(120, self._grab_self)

    # ------------------------------------------------------------------ 主题与排版

    def _configure_notes_tags(self) -> None:
        self.notes_text.tag_configure(
            "h1", font=("Microsoft YaHei UI", 12, "bold"), spacing3=4
        )
        self.notes_text.tag_configure(
            "h2", font=("Microsoft YaHei UI", 11, "bold"), spacing1=4, spacing3=2
        )
        self.notes_text.tag_configure(
            "h3", font=("Microsoft YaHei UI", 10, "bold"), spacing1=4, spacing3=2
        )
        self.notes_text.tag_configure(
            "bold", font=("Microsoft YaHei UI", 10, "bold")
        )
        self.notes_text.tag_configure(
            "code", font=("Consolas", 10)
        )

    def _insert_inline_formatted(self, line: str, base_tags: tuple[str, ...] = ()) -> None:
        """去掉常见 Markdown 行内符号（反引号、加粗、链接）并套用简洁样式。"""
        cleaned = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", line)
        pattern = re.compile(r"(\*\*[^*]+\*\*|`[^`]+`)")
        pos = 0
        for match in pattern.finditer(cleaned):
            if match.start() > pos:
                self.notes_text.insert("end", cleaned[pos : match.start()], base_tags)
            token = match.group(0)
            if token.startswith("**") and token.endswith("**"):
                self.notes_text.insert("end", token[2:-2], (*base_tags, "bold"))
            elif token.startswith("`") and token.endswith("`"):
                self.notes_text.insert("end", token[1:-1], (*base_tags, "code"))
            pos = match.end()
        if pos < len(cleaned):
            self.notes_text.insert("end", cleaned[pos:], base_tags)

    def _render_notes(self, raw: str) -> None:
        lines = str(raw or "").splitlines()
        for idx, raw_line in enumerate(lines):
            stripped = raw_line.strip()
            if idx > 0:
                self.notes_text.insert("end", "\n")
            if not stripped:
                continue
            heading = re.match(r"^(#{1,3})\s+(.*)$", stripped)
            if heading:
                level = len(heading.group(1))
                self._insert_inline_formatted(heading.group(2).strip(), (f"h{level}",))
                continue
            bullet = re.match(r"^[-*]\s+(.*)$", stripped)
            if bullet:
                self.notes_text.insert("end", "• ")
                self._insert_inline_formatted(bullet.group(1))
                continue
            self._insert_inline_formatted(raw_line)

    def _sync_native_theme(self) -> None:
        if self._destroyed:
            return
        try:
            bg = theme.color(theme.CARD)
            fg = theme.color(theme.TEXT)
            code_bg = "#2b303a" if theme.dark() else "#eef1f5"
            self._notes_frame.configure(bg=bg)
            self.notes_text.configure(
                bg=bg,
                fg=fg,
                selectbackground=theme.ACCENT,
                selectforeground="#ffffff",
                insertbackground=fg,
            )
            self.notes_text.tag_configure("code", background=code_bg, foreground=fg)
        except tk.TclError:
            pass

    def destroy(self) -> None:
        if self._destroyed:
            return
        self._destroyed = True
        token = self._cancel_token
        self._cancel_token = None
        if token is not None:
            try:
                token.cancel()
            except Exception:  # noqa: BLE001
                pass
        theme.off_change(self._sync_native_theme)
        try:
            super().destroy()
        except tk.TclError:
            pass

    # ------------------------------------------------------------------ 交互

    def _grab_self(self) -> None:
        if self._destroyed:
            return
        try:
            if not self.winfo_exists():
                return
            self.grab_set()
            self.focus_set()
        except tk.TclError:
            pass

    def _open_download_page(self) -> None:
        try:
            webbrowser.open(self.info.release_url)
        except Exception as exc:  # noqa: BLE001
            self.status_var.set(f"打不开浏览器：{exc}")

    def _skip_version(self) -> None:
        try:
            self.app.config.skipped_update_version = self.info.version
            self.app.config.save()
        except Exception:  # noqa: BLE001
            pass
        self.destroy()

    def _on_later_or_cancel(self) -> None:
        if self._downloading:
            token = self._cancel_token
            if token is not None:
                try:
                    token.cancel()
                except Exception:  # noqa: BLE001
                    pass
            self.status_var.set("正在取消下载…")
            return
        self.destroy()

    def _on_close(self) -> None:
        token = self._cancel_token
        if token is not None:
            try:
                token.cancel()
            except Exception:  # noqa: BLE001
                pass
        self.destroy()

    def _post_ui(self, callback) -> None:
        if self._destroyed:
            return
        try:
            self.after(0, callback)
        except Exception:  # noqa: BLE001
            pass

    def _restore_buttons(self) -> None:
        self._downloading = False
        self._cancel_token = None
        try:
            self.progress_bar.set(0)
            self.progress_bar.grid_remove()
        except tk.TclError:
            pass
        if not self._can_self_update:
            return
        try:
            self.update_button.configure(state="normal", text="立即更新")
            self.later_button.configure(text="稍后提醒")
        except tk.TclError:
            pass

    def _start_update(self) -> None:
        if self._downloading or not self._can_self_update:
            return
        if self._target_exe is None:
            self.status_var.set("无法确定更新目标路径")
            return
        self._downloading = True
        token = CancelToken()
        self._cancel_token = token
        try:
            self.update_button.configure(state="disabled", text="下载中…")
            self.later_button.configure(text="取消下载")
            self.progress_bar.set(0)
            self.progress_bar.grid()
        except tk.TclError:
            pass
        self.status_var.set("正在下载新版本…")

        info = self.info

        def progress(done: int, total: int, stage: str) -> None:
            self._post_ui(lambda d=done, t=total, s=stage: self._on_progress(d, t, s))

        def work() -> None:
            try:
                path = updater.download_update(
                    info,
                    updates_dir(),
                    progress=progress,
                    cancel=token,
                )
            except updater.UpdateCancelledError as exc:
                self._post_ui(lambda msg=str(exc): self._on_download_cancelled(msg))
            except Exception as exc:  # noqa: BLE001
                self._post_ui(lambda msg=str(exc): self._on_download_failed(msg))
            else:
                self._post_ui(lambda p=path: self._on_download_finished(p))

        self._download_thread = threading.Thread(target=work, daemon=True)
        self._download_thread.start()

    def _on_progress(self, done: int, total: int, stage: str) -> None:
        if self._destroyed:
            return
        if total > 0:
            fraction = max(0.0, min(done / total, 1.0))
        else:
            fraction = 0.0
        try:
            self.progress_bar.set(fraction)
        except tk.TclError:
            pass
        if stage == "done":
            self.status_var.set("下载完成，准备应用更新…")
        elif total > 0:
            self.status_var.set(
                f"正在下载… {done / (1024 * 1024):.1f} / {total / (1024 * 1024):.1f} MB"
            )
        else:
            self.status_var.set(f"正在下载… {done / (1024 * 1024):.1f} MB")

    def _on_download_cancelled(self, message: str) -> None:
        if self._destroyed:
            return
        self._restore_buttons()
        self.status_var.set(message or "已取消下载")

    def _on_download_failed(self, message: str) -> None:
        if self._destroyed:
            return
        self._restore_buttons()
        self.status_var.set(f"下载失败：{message}")

    def _on_download_finished(self, path) -> None:
        if self._destroyed:
            return
        self._downloading = False
        self._cancel_token = None
        try:
            self.progress_bar.set(1)
        except tk.TclError:
            pass
        self.status_var.set("下载完成，正在应用更新…")
        applied = False
        try:
            applied = bool(
                self.app.apply_downloaded_update(path, self._target_exe, self.info)
            )
        except Exception as exc:  # noqa: BLE001
            self._restore_buttons()
            self.status_var.set(f"应用更新失败：{exc}")
            return
        if applied:
            self.destroy()
        else:
            self._restore_buttons()
            self.status_var.set("已取消应用更新。")
