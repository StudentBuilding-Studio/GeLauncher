"""选加载器版本安装的对话框（Fabric / Forge / NeoForge 共用）。"""

from __future__ import annotations

import threading
import tkinter as tk
from tkinter import messagebox

import customtkinter as ctk

from gelauncher.ui import theme
from gelauncher.ui.instance_list import InstanceList
from gelauncher.ui.widgets import Dialog, close_later,  button, label


class LoaderInstallDialog(Dialog):
    """拉取某个实例（对应真实 MC 版本）可用的加载器版本，选一个装进去。"""

    def __init__(self, parent: tk.Misc, app, instance: str, actual: str, kind: str, on_choose) -> None:
        super().__init__(parent)
        from gelauncher.core.install_loader import LOADER_LABELS

        self.app = app
        self.instance = instance
        self.actual = actual
        self.kind = kind
        self.on_choose = on_choose
        self.label = LOADER_LABELS.get(kind, kind)
        self.title(f"安装 {self.label}")
        self.transient(parent)
        self.geometry("520x480")
        self.minsize(420, 380)

        self.versions: list[str] = []
        self.ready = False
        self._pending: tuple[str, object] | None = None
        self._poll_after: str | None = None
        self._fetch_seq = 0
        self._filter_job = None
        self._last_filter_keyword = ""

        header = ctk.CTkFrame(self, fg_color="transparent")
        header.pack(fill="x", padx=14, pady=(14, 6))
        label(
            header,
            f"{self.instance}（MC {self.actual}）可用的 {self.label} 版本",
        ).pack(side="left")

        toolbar = ctk.CTkFrame(self, fg_color="transparent")
        toolbar.pack(fill="x", padx=14, pady=(0, 6))
        label(toolbar, "过滤").pack(side="left")
        self.filter_var = tk.StringVar()
        self.filter_entry = ctk.CTkEntry(toolbar, textvariable=self.filter_var, width=180)
        self.filter_entry.pack(side="left", padx=(6, 0))
        self.filter_entry.bind(
            "<KeyRelease>", lambda _e: self._schedule_filter_refresh()
        )
        button(toolbar, "刷新", lambda: self.fetch(force=True)).pack(side="right")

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
            headers=("版本",),
            column_widths=(380,),
            card_bg=True,
            on_double=lambda _iid: self.install_selected(),
        )
        self.tree.grid(row=0, column=0, sticky="nsew", padx=6, pady=6)

        bottom = ctk.CTkFrame(self, fg_color="transparent")
        bottom.pack(fill="x", padx=14, pady=(8, 14))
        self.status_var = tk.StringVar(value=f"正在拉取 {self.label} 版本列表…")
        label(
            bottom,
            muted=True,
            textvariable=self.status_var,
            wraplength=340,
        ).pack(anchor="w", fill="x", pady=(0, 6))
        buttons = ctk.CTkFrame(bottom, fg_color="transparent")
        buttons.pack(fill="x")
        button(buttons, "取消", self.destroy).pack(side="right")
        self.install_button = button(buttons, "安装", self.install_selected, accent=True)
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
        self.status_var.set(f"正在拉取 {self.label} 版本列表…")
        fetcher = self.app.make_fetcher()
        try:
            from dataclasses import replace

            if force:
                fetcher = replace(fetcher, cache_dir=None)
            elif getattr(fetcher, "cache_dir", None) is None:
                from gelauncher.config import meta_cache_dir

                fetcher = replace(fetcher, cache_dir=meta_cache_dir())
        except TypeError:
            pass
        kind, actual = self.kind, self.actual

        def work() -> None:
            from gelauncher.core import install_loader as core

            try:
                if kind == "fabric":
                    versions = core.fabric_loader_versions(
                        fetcher, actual, include_all=True
                    )
                elif kind == "forge":
                    versions = core.forge_versions(fetcher, actual)
                else:
                    versions = core.neoforge_versions(fetcher, actual)
            except core.LoaderUnsupportedError as exc:
                if seq == self._fetch_seq:
                    self._pending = (seq, "unsupported", str(exc))
                return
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
            seq, state, payload = pending
            if seq == self._fetch_seq:
                if state == "ok":
                    self._loaded(list(payload))  # type: ignore[arg-type]
                elif state == "unsupported":
                    self.status_var.set(str(payload))
                else:
                    self.status_var.set(f"拉取失败：{payload}")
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

    def _loaded(self, versions: list) -> None:
        if not self.winfo_exists():
            return
        from gelauncher.core.install_loader import _version_sort_key

        unique = {str(v) for v in versions if v}
        self.versions = sorted(unique, key=_version_sort_key, reverse=True)
        self.ready = True
        self.status_var.set(f"共 {len(self.versions)} 个版本")
        self.refresh_rows()

    # ------------------------------------------------------------------ 列表

    def refresh_rows(self) -> None:
        if not self.ready:
            return
        keyword = self.filter_var.get().strip().lower()
        self._last_filter_keyword = keyword
        rows: list[tuple[str, str]] = []
        for version in self.versions:
            if keyword and keyword not in version.lower():
                continue
            rows.append((version, version))
        self.tree.set_rows(rows)
        children = self.tree.get_children()
        if children:
            self.tree.selection_set(children[0])
            self.tree.see(children[0])
            self.install_button.configure(state="normal")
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
        version = selection[0]
        self.on_choose(self.instance, self.kind, version)
        close_later(self)
