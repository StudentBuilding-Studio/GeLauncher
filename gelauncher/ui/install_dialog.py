"""选版本安装的对话框：从官方版本列表里挑，而不是手打版本号。"""

from __future__ import annotations

import threading
import tkinter as tk
from tkinter import messagebox

import customtkinter as ctk

from gelauncher.ui import theme
from gelauncher.ui.instance_list import InstanceList
from gelauncher.ui.widgets import Dialog, close_later, Combo, button, label


def version_type_label(value) -> str:
    text = str(value or "")
    if text == "release":
        return "正式版"
    if text == "snapshot":
        return "快照"
    if text.startswith("old_"):
        return "远古版"
    return text


def format_release_time(value) -> str:
    text = str(value or "")
    if len(text) >= 10:
        head = text[:10]
        if (
            head[4] == "-"
            and head[7] == "-"
            and head[:4].isdigit()
            and head[5:7].isdigit()
            and head[8:10].isdigit()
        ):
            return head
    return ""


_type_label = version_type_label
_format_release_time = format_release_time


class VanillaInstallDialog(Dialog):
    """列出官方所有版本（正式版 / 快照），选中一个交给启动器安装。"""

    MODES = (
        ("正式版", "release"),
        ("快照", "snapshot"),
        ("远古版", "old"),
        ("全部", None),
    )

    def __init__(self, parent: tk.Misc, app, on_choose) -> None:
        super().__init__(parent)
        self.app = app
        self.on_choose = on_choose
        self.title("安装原版")
        self.transient(parent)
        self.geometry("760x580")
        self.minsize(520, 420)

        self.all_versions: list = []
        self.ready = False
        self._poll_after: str | None = None
        self._pending: tuple[str, object] | None = None
        self._fetch_seq = 0
        self._filter_job = None
        self._last_filter_keyword = ""

        toolbar = ctk.CTkFrame(self, fg_color="transparent")
        toolbar.pack(fill="x", padx=14, pady=(14, 6))
        label(toolbar, "类型").pack(side="left")
        self.mode_var = tk.StringVar(value=self.MODES[0][0])
        self.mode_combo = Combo(
            toolbar,
            variable=self.mode_var,
            values=[text for text, _ in self.MODES],
            width=110,
            command=lambda _value: self.refresh_rows(),
        )
        self.mode_combo.pack(side="left", padx=(6, 14))

        label(toolbar, "过滤").pack(side="left")
        self.filter_var = tk.StringVar()
        ctk.CTkEntry(toolbar, textvariable=self.filter_var, width=160).pack(
            side="left", padx=(6, 0)
        )
        self.filter_entry = toolbar.winfo_children()[-1]
        self.filter_entry.bind(
            "<KeyRelease>", lambda _e: self._schedule_filter_refresh()
        )
        button(toolbar, "刷新列表", lambda: self.fetch(force=True)).pack(side="right")

        body = ctk.CTkFrame(self, fg_color="transparent")
        body.pack(fill="both", expand=True, padx=14)
        body.rowconfigure(0, weight=1)
        body.columnconfigure(0, weight=1)
        list_card = ctk.CTkFrame(
            body,
            corner_radius=10,
            fg_color=theme.CARD,
            border_width=1,
            border_color=theme.BORDER,
        )
        list_card.grid(row=0, column=0, sticky="nsew")
        list_card.rowconfigure(0, weight=1)
        list_card.columnconfigure(0, weight=1)
        self.tree = InstanceList(
            list_card,
            headers=("版本", "类型", "发布时间"),
            column_widths=(300, 90, 170),
            card_bg=True,
            on_double=lambda _iid: self.install_selected(),
            on_row=lambda _iid: self._sync_instance_name(),
        )
        self.tree.grid(row=0, column=0, sticky="nsew", padx=6, pady=6)
        self.tree.bind("<<TreeviewSelect>>", lambda _e: self._sync_instance_name())

        form = ctk.CTkFrame(self, fg_color="transparent")
        form.pack(fill="x", padx=14, pady=(8, 0))
        label(form, "实例名").pack(side="left")
        self.instance_var = tk.StringVar()
        self.instance_entry = ctk.CTkEntry(form, textvariable=self.instance_var, width=280)
        self.instance_entry.pack(side="left", padx=(6, 0))
        self.instance_edited = False
        self.instance_entry.bind("<KeyRelease>", lambda _e: self._mark_edited())

        bottom = ctk.CTkFrame(self, fg_color="transparent")
        bottom.pack(fill="x", padx=14, pady=(8, 14))
        self.status_var = tk.StringVar(value="正在拉取版本列表…")
        label(bottom, muted=True, textvariable=self.status_var).pack(side="left")
        button(bottom, "取消", self.destroy).pack(side="right")
        self.install_button = button(bottom, "安装", self.install_selected, accent=True)
        self.install_button.pack(side="right", padx=(0, 8))
        self.install_button.configure(state="disabled")

        self.protocol("WM_DELETE_WINDOW", self.destroy)
        self.fetch()
        self.after(120, self._focus_self)

    def _focus_self(self) -> None:
        try:
            self.grab_set()
            self.focus_set()
        except tk.TclError:
            pass

    # ------------------------------------------------------------------ 拉取

    def fetch(self, *, force: bool = False) -> None:
        self._fetch_seq += 1
        seq = self._fetch_seq
        self._pending = None
        self.ready = False
        self.install_button.configure(state="disabled")
        self.status_var.set("正在拉取版本列表…")
        maker = getattr(self.app, "make_meta_fetcher", None)
        fetcher = maker() if callable(maker) else self.app.make_fetcher()
        ttl = 0 if force else 600

        def work() -> None:
            from gelauncher.core.install_vanilla import remote_versions

            try:
                versions = remote_versions(
                    fetcher, ttl=ttl, allow_stale=True
                )
            except Exception as exc:  # noqa: BLE001
                if seq == self._fetch_seq:
                    self._pending = (seq, "error", str(exc))
                return
            if seq == self._fetch_seq:
                self._pending = (seq, "ok", versions)

        threading.Thread(target=work, daemon=True).start()
        if self._poll_after is None:
            self._poll_after = self.after(80, self._poll)

    def _poll(self) -> None:
        self._poll_after = None
        if not self.winfo_exists():
            return
        pending, self._pending = self._pending, None
        if pending is not None:
            seq, kind, payload = pending
            if seq == self._fetch_seq:
                if kind == "ok":
                    self._loaded(payload)  # type: ignore[arg-type]
                else:
                    self._failed(str(payload))
        self._poll_after = self.after(80, self._poll)

    def destroy(self) -> None:
        if self._filter_job is not None:
            try:
                self.after_cancel(self._filter_job)
            except tk.TclError:
                pass
            self._filter_job = None
        if self._poll_after is not None:
            try:
                self.after_cancel(self._poll_after)
            except tk.TclError:
                pass
            self._poll_after = None
        super().destroy()

    def _failed(self, message: str) -> None:
        if not self.winfo_exists():
            return
        self.status_var.set(f"拉取失败：{message}")

    def _loaded(self, versions: list) -> None:
        if not self.winfo_exists():
            return
        self.all_versions = versions
        self.ready = True
        self.refresh_rows()
        release_count = sum(1 for item in versions if item.type == "release")
        self.status_var.set(f"共 {len(versions)} 个版本（正式版 {release_count} 个）")

    # ------------------------------------------------------------------ 列表

    def _current_kind(self) -> str | None:
        for label_text, kind in self.MODES:
            if label_text == self.mode_var.get():
                return kind
        return None

    def _mark_edited(self) -> None:
        self.instance_edited = bool(self.instance_var.get().strip())

    def _sync_instance_name(self) -> None:
        """没手动改过实例名时，跟着选中的版本号自动填。"""
        if self.instance_edited:
            return
        selection = self.tree.selection()
        if selection:
            self.instance_var.set(selection[0])

    def refresh_rows(self) -> None:
        if not self.ready:
            return
        kind = self._current_kind()
        keyword = self.filter_var.get().strip().lower()
        self._last_filter_keyword = keyword
        rows: list[tuple[str, str, tuple[str, str]]] = []
        for item in self.all_versions:
            item_type = str(item.type or "")
            if kind == "release" and item.type != "release":
                continue
            if kind == "snapshot" and item.type != "snapshot":
                continue
            if kind == "old" and not (
                item.type in ("old_alpha", "old_beta") or item_type.startswith("old_")
            ):
                continue
            if keyword and keyword not in item.id.lower():
                continue
            rows.append(
                (
                    item.id,
                    item.id,
                    (
                        version_type_label(item.type),
                        format_release_time(item.release_time),
                    ),
                )
            )
        self.tree.set_rows(rows)
        children = self.tree.get_children()
        if children:
            self.tree.selection_set(children[0])
            self.tree.see(children[0])
            self.install_button.configure(state="normal")
            self._sync_instance_name()
        else:
            self.install_button.configure(state="disabled")

    def _schedule_filter_refresh(self) -> None:
        keyword = self.filter_var.get().strip().lower()
        if keyword == self._last_filter_keyword:
            return
        if self._filter_job is not None:
            try:
                self.after_cancel(self._filter_job)
            except tk.TclError:
                pass
        self._last_filter_keyword = keyword
        try:
            self._filter_job = self.after(120, self._run_filter_refresh)
        except tk.TclError:
            self._filter_job = None

    def _run_filter_refresh(self) -> None:
        self._filter_job = None
        self.refresh_rows()

    def install_selected(self) -> None:
        if not self.ready:
            return
        selection = self.tree.selection()
        if not selection:
            messagebox.showinfo("还没选版本", "先在列表里点一个版本", parent=self)
            return
        version_id = selection[0]
        instance = self.instance_var.get().strip() or version_id
        error = self.on_choose(version_id, instance)
        if error:
            messagebox.showerror("装不了", error, parent=self)
            return
        close_later(self)
