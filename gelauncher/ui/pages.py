"""主窗口里的三个一级页面：版本、账号、设置。

版本页是"列表 → 单击进入二级页"的结构（参考 HMCL）：二级页里放这个版本自己的设置，
包括是否启用独立日志窗口。
"""

from __future__ import annotations

import tkinter as tk
from pathlib import Path
import customtkinter as ctk
from tkinter import filedialog, messagebox, ttk

from gelauncher.ui import theme

from gelauncher import __version__
from gelauncher.cli import detect_loader
from gelauncher.core.java import installed_javas
from gelauncher.core.layout import current_env
from gelauncher.core.models import VersionJsonError


def _same_path(left, right) -> bool:
    """Windows 路径比较：忽略大小写和正/反斜杠。"""
    import os

    return os.path.normcase(os.path.normpath(str(left))) == os.path.normcase(
        os.path.normpath(str(right))
    )


class Page(ctk.CTkFrame):
    """页面基类：统一背景和"切到本页时刷新"的入口。"""

    title = "页面"

    def __init__(self, parent: tk.Misc, app) -> None:
        super().__init__(parent, fg_color=theme.BG, corner_radius=0)
        self.app = app

    def on_show(self) -> None:  # pragma: no cover - 子类按需覆盖
        pass


AUTO_JAVA_LABEL = "自动"


class VersionsPage(Page):
    #: 下拉框里的"自动"选项
    AUTO_JAVA = AUTO_JAVA_LABEL

    title = "版本"

    def __init__(self, parent: tk.Misc, app) -> None:
        super().__init__(parent, app)
        self.columnconfigure(0, weight=1)
        self.rowconfigure(0, weight=1)
        self.current: str | None = None
        self._current_version = None
        self.filter_var = tk.StringVar()
        self._cached_version_rows: list[tuple[str, str, tuple]] = []
        self._scan_fingerprint = None
        self._dir_fingerprint = None
        self._filter_job = None
        self._last_filter_keyword = ""

        self.list_frame = ctk.CTkFrame(self, fg_color="transparent")
        self.detail_frame = ctk.CTkFrame(self, fg_color="transparent")
        for frame in (self.list_frame, self.detail_frame):
            frame.grid(row=0, column=0, sticky="nsew")
            frame.columnconfigure(0, weight=1)
            frame.rowconfigure(1, weight=1)

        self._build_list()
        self._build_detail()
        self.show_list()

    # ---------------------------------------------------------------- 列表

    def _build_list(self) -> None:
        from gelauncher.ui.instance_list import InstanceList
        from gelauncher.ui.widgets import Card, button, label

        header = ctk.CTkFrame(self.list_frame, fg_color="transparent")
        header.grid(row=0, column=0, sticky="ew", pady=(0, 8))
        header.columnconfigure(1, weight=1)
        ctk.CTkLabel(
            header,
            text="版本",
            anchor="w",
            font=ctk.CTkFont(family="Microsoft YaHei UI", size=16, weight="bold"),
        ).grid(row=0, column=0, sticky="w")
        # 保留属性兼容旧引用，不再在顶部重复展示路径
        self.dir_hint_var = tk.StringVar(value="")

        body = tk.PanedWindow(
            self.list_frame,
            orient="horizontal",
            sashwidth=6,
            sashrelief="flat",
            bd=0,
            bg=theme.bg(),
            opaqueresize=False,
        )
        body.grid(row=1, column=0, sticky="nsew")
        self.list_frame.rowconfigure(1, weight=1)
        self._paned = body
        theme.tag_surface(body, theme.BG)

        scale = getattr(self.app, "scale", 1.0)
        dir_card = self._build_dir_list(body)
        versions = Card(body, "已安装的版本", bg_color=theme.BG)
        body.add(dir_card, minsize=int(260 * scale))
        body.add(versions, minsize=int(360 * scale))
        self._pane_ready = False
        self._pane_job = None
        body.bind("<Configure>", self._on_pane_configure)

        # 过滤 / 安装原版 / 导入整合包 / 刷新
        toolbar = ctk.CTkFrame(versions.body, fg_color="transparent")
        toolbar.grid(row=0, column=0, sticky="ew", pady=(0, 8))
        toolbar.columnconfigure(1, weight=1)
        label(toolbar, "过滤").grid(row=0, column=0, padx=(0, 6))
        filter_entry = ctk.CTkEntry(toolbar, textvariable=self.filter_var, width=180)
        filter_entry.grid(row=0, column=1, sticky="w")
        filter_entry.bind(
            "<KeyRelease>", lambda _e: self._schedule_filter_refresh()
        )
        button(toolbar, "安装原版…", self._install_vanilla).grid(
            row=0, column=2, padx=(10, 0)
        )
        button(toolbar, "导入整合包…", self._import_modpack).grid(
            row=0, column=3, padx=(6, 0)
        )
        button(
            toolbar,
            "↻",
            self.refresh,
            width=38,
            height=32,
            font=ctk.CTkFont(family="Microsoft YaHei UI", size=18),
        ).grid(row=0, column=4, padx=(6, 0))

        versions.body.columnconfigure(0, weight=1)
        versions.body.rowconfigure(1, weight=1)
        self.tree = InstanceList(
            versions.body,
            columns=("version", "loader", "java"),
            headers=("实例", "版本", "加载器", "Java"),
            column_widths=(
                int(240 * scale),
                int(100 * scale),
                int(120 * scale),
                int(70 * scale),
            ),
            show_chevron=True,
            on_row=self.open,
        )
        self.tree.grid(row=1, column=0, sticky="nsew")

    def _on_pane_configure(self, _event=None) -> None:
        """窗口尺寸稳定 250ms 后再定初始分隔位置。"""
        if getattr(self, "_pane_ready", False):
            return
        try:
            if self._paned.winfo_width() > 100:
                self._init_pane()
                if getattr(self, "_pane_ready", False):
                    return
        except tk.TclError:
            pass
        if self._pane_job is not None:
            try:
                self.after_cancel(self._pane_job)
            except tk.TclError:
                pass
        self._pane_job = self.after(250, self._init_pane)

    def _init_pane(self) -> None:
        """目录列表默认占约 29%，之后用户可以拖动分隔条自己调。"""
        self._pane_job = None
        if getattr(self, "_pane_ready", False):
            return
        try:
            width = self._paned.winfo_width()
            if width <= 100:
                return
            target = max(int(width * 0.29), int(260 * getattr(self.app, "scale", 1.0)))
            self._paned.sash_place(0, min(target, int(width * 0.48)), 0)
            self._pane_ready = True
        except tk.TclError:
            pass

    def flush_lists(self) -> None:
        for attr in ("tree", "dir_tree"):
            widget = getattr(self, attr, None)
            flush = getattr(widget, "flush_redraw", None)
            if callable(flush):
                try:
                    flush()
                except Exception:  # noqa: BLE001
                    pass

    def _build_dir_list(self, parent):
        from gelauncher.ui.instance_list import InstanceList
        from gelauncher.ui.widgets import Card, button

        def _dir_header_actions(h):
            box = ctk.CTkFrame(h, fg_color="transparent")
            small_font = ctk.CTkFont(family="Microsoft YaHei UI", size=11)
            button(box, "+ 添加", self._add_dir, width=56, height=26, font=small_font).pack(
                side="left", padx=(0, 4)
            )
            button(
                box, "浏览", self._open_selected_dir, width=44, height=26, font=small_font
            ).pack(side="left", padx=(0, 4))
            button(
                box, "移除", self._remove_dir, width=44, height=26, font=small_font
            ).pack(side="left")
            return box

        card = Card(
            parent,
            "游戏目录",
            header_factory=_dir_header_actions,
            bg_color=theme.BG,
        )
        card.body.columnconfigure(0, weight=1)
        card.body.rowconfigure(0, weight=1)

        self.dir_tree = InstanceList(
            card.body,
            headers=("游戏目录",),
            column_widths=(int(260 * getattr(self.app, "scale", 1.0)),),
            row_height=52,
            radio=True,
            subtitle_mode=True,
            show_header=False,
            on_row=self._on_dir_row,
        )
        self.dir_tree.grid(row=0, column=0, sticky="nsew")
        return card

    def _on_dir_action(self, directory: str, action: str) -> None:
        if action == "open":
            self._open_dir_path(directory)
        elif action == "remove":
            self._remove_dir_path(directory)

    def _open_dir_path(self, path: str) -> None:
        import os

        if not Path(path).is_dir():
            messagebox.showwarning("目录不存在", path)
            return
        try:
            os.startfile(path)  # noqa: S606
        except OSError as exc:
            messagebox.showerror("打不开目录", f"{path}\n{exc}")

    def _remove_dir_path(self, directory: str) -> None:
        if len(self.app.config.game_dirs) <= 1:
            messagebox.showinfo("只有一个目录", "至少保留一个游戏目录")
            return
        self.app.remove_game_dir(directory)

    def refresh_dirs(self, force: bool = False) -> None:
        fingerprint = (
            tuple(self.app.config.game_dirs),
            str(self.app.layout.root),
        )
        if not force and fingerprint == self._dir_fingerprint:
            return
        self._dir_fingerprint = fingerprint
        rows: list[tuple[str, str, tuple[str]]] = []
        for directory in self.app.config.game_dirs:
            label = Path(directory).name or directory
            rows.append((directory, label, (directory,)))
        self.dir_tree.set_rows(rows)
        current = str(self.app.layout.root)
        if current in self.dir_tree.get_children():
            self.dir_tree.selection_set(current)
            self.dir_tree.see(current)

    def _on_dir_selected(self, _event) -> None:
        selection = self.dir_tree.selection()
        if not selection:
            return
        directory = selection[0]
        if _same_path(directory, self.app.layout.root):
            return
        self.app.switch_game_dir(directory)

    def _add_dir(self) -> None:
        chosen = filedialog.askdirectory(
            title="选 .minecraft 目录", initialdir=str(self.app.layout.root)
        )
        if chosen:
            self.app.switch_game_dir(chosen)

    def _remove_dir(self) -> None:
        selection = self.dir_tree.selection()
        if not selection:
            return
        directory = selection[0]
        if len(self.app.config.game_dirs) <= 1:
            messagebox.showinfo("只有一个目录", "至少保留一个游戏目录")
            return
        self.app.remove_game_dir(directory)

    def _open_selected_dir(self) -> None:
        """打开目录列表里选中的游戏目录（没选中就打开当前目录）。"""
        import os

        selection = self.dir_tree.selection()
        path = selection[0] if selection else str(self.app.layout.root)
        if not Path(path).is_dir():
            messagebox.showwarning("目录不存在", path)
            return
        try:
            os.startfile(path)  # noqa: S606
        except OSError as exc:
            messagebox.showerror("打不开目录", f"{path}\n{exc}")

    def _on_click(self, event) -> None:
        # 兼容旧调用；点击已由 InstanceList 的 on_row 回调处理
        row = self.tree.selection()
        if row:
            self.open(row[0])

    def _on_dir_row(self, directory: str) -> None:
        if _same_path(directory, self.app.layout.root):
            return
        self.app.switch_game_dir(directory)

    def _install_vanilla(self) -> None:
        from gelauncher.ui.install_dialog import VanillaInstallDialog

        VanillaInstallDialog(self, self.app, self.app.install_vanilla)

    def _import_modpack(self) -> None:
        from tkinter import filedialog

        from gelauncher.core.modpack import ModpackError, detect
        from gelauncher.ui.import_dialog import ModpackImportDialog

        path = filedialog.askopenfilename(
            title="选整合包",
            filetypes=[("整合包", "*.zip *.mrpack"), ("全部文件", "*.*")],
            parent=self,
        )
        if not path:
            return
        archive = Path(path)
        try:
            info = detect(archive)
        except ModpackError as exc:
            messagebox.showerror("认不出整合包", str(exc), parent=self)
            return
        ModpackImportDialog(self, self.app, archive, info, self.app.import_modpack)

    def refresh(self, select: str | None = None, force: bool = True) -> None:
        layout = self.app.layout
        directories = tuple(layout.installed_versions())
        scan_fingerprint = (str(layout.root), directories)
        self.dir_hint_var.set(f"当前目录：{layout.root}")
        if not layout.root.is_dir():
            self._scan_fingerprint = scan_fingerprint
            self._cached_version_rows = []
            self.tree.set_rows([])
            self._last_filter_keyword = self.filter_var.get().strip().lower()
            self.app.set_status(f"游戏目录不存在：{layout.root}")
            return
        if force or scan_fingerprint != self._scan_fingerprint:
            self._scan_fingerprint = scan_fingerprint
            self._cached_version_rows = []
            from gelauncher.core.install_loader import (
                LOADER_LABELS,
                installed_loaders,
            )

            for version_id in directories:
                try:
                    version = layout.load_json(version_id)
                except VersionJsonError as exc:
                    self._cached_version_rows.append(
                        (
                            version_id,
                            f"{version_id}（JSON 有问题）",
                            ("?", "?", "?"),
                        )
                    )
                    self.app.notify(f"{version_id} 的 JSON 有问题：{exc}")
                    continue
                loaders_map = installed_loaders(layout, version_id)
                if loaders_map:
                    loader_disp = " + ".join(
                        f"{LOADER_LABELS.get(k, k)} {v}".strip()
                        for k, v in loaders_map.items()
                    )
                else:
                    loader_disp = detect_loader(version)
                self._cached_version_rows.append(
                    (
                        version_id,
                        version_id,
                        (
                            layout.actual_version(version_id),
                            loader_disp,
                            version.required_java_version() or "?",
                        ),
                    )
                )
        self._render_version_rows(select=select)

    def _render_version_rows(self, select: str | None = None) -> None:
        keyword = self.filter_var.get().strip().lower()
        self._last_filter_keyword = keyword
        if keyword:
            filtered = [
                row
                for row in self._cached_version_rows
                if keyword in row[0].lower()
            ]
        else:
            filtered = list(self._cached_version_rows)
        self.tree.set_rows(filtered)
        self.app.set_status(f"共 {len(filtered)} 个实例")
        # 刚装完的版本要能一眼看到：选中并滚到它
        if select and select in self.tree.get_children():
            self.tree.selection_set(select)
            self.tree.see(select)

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
        self._render_version_rows()

    def destroy(self) -> None:
        for attr in ("_filter_job", "_pane_job"):
            job = getattr(self, attr, None)
            if job is not None:
                try:
                    self.after_cancel(job)
                except tk.TclError:
                    pass
                setattr(self, attr, None)
        super().destroy()

    # ---------------------------------------------------------------- 二级页

    def _section_row(self, parent, title: str, subtitle: str = "", control_factory=None):
        from gelauncher.ui.widgets import settings_row

        return settings_row(parent, title, subtitle, control_factory)

    def _build_detail(self) -> None:
        from gelauncher.ui.widgets import Card, Combo, NavList, button

        header = ctk.CTkFrame(self.detail_frame, fg_color="transparent")
        header.grid(row=0, column=0, sticky="ew", pady=(0, 10))
        header.columnconfigure(1, weight=1)
        button(header, "← 返回", self.show_list, width=90).grid(row=0, column=0, sticky="w")
        titles = ctk.CTkFrame(header, fg_color="transparent")
        titles.grid(row=0, column=1, sticky="w", padx=12)
        self.title_var = tk.StringVar(value="")
        ctk.CTkLabel(
            titles,
            textvariable=self.title_var,
            anchor="w",
            font=ctk.CTkFont(family="Microsoft YaHei UI", size=18, weight="bold"),
        ).pack(anchor="w")
        self.detail_status = tk.StringVar(value="")
        ctk.CTkLabel(
            titles,
            textvariable=self.detail_status,
            anchor="w",
            text_color=theme.MUTED,
            font=ctk.CTkFont(family="Microsoft YaHei UI", size=12),
        ).pack(anchor="w", pady=(2, 0))
        self.start_button = button(
            header, "▶ 启动游戏", self._start, accent=True, width=140, height=40
        )
        self.start_button.grid(row=0, column=2, sticky="e")

        body = ctk.CTkFrame(self.detail_frame, fg_color="transparent")
        body.grid(row=1, column=0, sticky="nsew")
        body.columnconfigure(1, weight=1)
        body.rowconfigure(0, weight=1)
        self.detail_frame.rowconfigure(1, weight=1)

        nav = ctk.CTkFrame(body, corner_radius=10, fg_color=theme.CARD, width=190)
        nav.grid(row=0, column=0, sticky="ns", padx=(0, 10))
        nav.grid_propagate(False)
        nav.columnconfigure(0, weight=1)
        nav.rowconfigure(1, weight=1)
        self._detail_nav = NavList(
            nav,
            (
                ("instance", "实例设置"),
                ("install", "自动安装"),
                ("browse", "浏览"),
                ("manage", "管理"),
            ),
            self._show_detail_section,
            bg_token=theme.CARD,
            item_height=38,
            item_gap=4,
            pad_x=8,
            pad_y=4,
            radius=8,
        )
        self._detail_nav.grid(row=0, column=0, sticky="ew")
        self._detail_nav_buttons = self._detail_nav.handles

        from gelauncher.ui.widgets import MemoryStatusBar, SmoothScrollFrame

        content = ctk.CTkFrame(body, fg_color="transparent")
        content.grid(row=0, column=1, sticky="nsew")
        content.columnconfigure(0, weight=1)
        content.rowconfigure(0, weight=1)
        self._detail_content = content
        self._detail_sections: dict[str, SmoothScrollFrame] = {}
        for key in ("instance", "install", "browse", "manage"):
            section = SmoothScrollFrame(content)
            section.grid(row=0, column=0, sticky="nsew")
            self._detail_sections[key] = section

        # ---------------- 实例设置：基本设置 ----------------
        instance = self._detail_sections["instance"].body
        basic_card = Card(instance, "基本设置")
        basic_card.pack(fill="x", padx=4, pady=(0, 10))

        self.java_var = tk.StringVar()

        def _java_control(row):
            frame = ctk.CTkFrame(row, fg_color="transparent")
            self.java_combo = Combo(
                frame,
                variable=self.java_var,
                values=[self.AUTO_JAVA, *self.app.java_choices()],
                width=300,
                readonly=True,
                command=lambda _value: self._update_java_hint(),
            )
            self.java_combo.pack(side="left")
            button(frame, "浏览…", self._browse_java, width=68, height=30).pack(
                side="left", padx=(6, 0)
            )
            button(frame, "检测", self._detect_java, width=68, height=30).pack(
                side="left", padx=(6, 0)
            )
            return frame

        self._section_row(basic_card.body, "游戏 Java", "", _java_control)
        self.java_hint_var = tk.StringVar(value="")
        self.java_hint_label = ctk.CTkLabel(
            basic_card.body,
            textvariable=self.java_hint_var,
            anchor="w",
            justify="left",
            wraplength=620,
            text_color=theme.MUTED,
            bg_color=theme.CARD,
            font=ctk.CTkFont(family="Microsoft YaHei UI", size=11),
        )
        self.java_hint_label.pack(fill="x", padx=14, pady=(0, 6))

        self.memory_var = tk.StringVar()

        def _memory_control(row):
            frame = ctk.CTkFrame(row, fg_color="transparent")
            ctk.CTkEntry(frame, textvariable=self.memory_var, width=100).pack(side="left")
            button(frame, "−", lambda: self._step_memory(-512), width=32, height=30).pack(
                side="left", padx=(8, 0)
            )
            button(frame, "+", lambda: self._step_memory(512), width=32, height=30).pack(
                side="left", padx=(4, 0)
            )
            ctk.CTkLabel(
                frame,
                text="MB",
                text_color=theme.MUTED,
                font=ctk.CTkFont(family="Microsoft YaHei UI", size=12),
            ).pack(side="left", padx=(8, 0))
            return frame

        self._section_row(basic_card.body, "游戏内存", "", _memory_control)
        self.memory_bar = MemoryStatusBar(basic_card.body, card_bg=True)
        self.memory_bar.pack(fill="x", padx=14, pady=(0, 8))

        self.width_var = tk.StringVar()
        self.height_var = tk.StringVar()

        def _size_control(row):
            frame = ctk.CTkFrame(row, fg_color="transparent")
            ctk.CTkEntry(frame, textvariable=self.width_var, width=80).pack(side="left")
            ctk.CTkLabel(
                frame,
                text="×",
                text_color=theme.MUTED,
                font=ctk.CTkFont(family="Microsoft YaHei UI", size=12),
            ).pack(side="left", padx=6)
            ctk.CTkEntry(frame, textvariable=self.height_var, width=80).pack(side="left")
            return frame

        self._section_row(basic_card.body, "游戏窗口尺寸", "留空则使用游戏默认值", _size_control)

        self.log_window_var = tk.BooleanVar(value=False)
        self._section_row(
            basic_card.body,
            "启动时打开日志窗口",
            "便于查看启动与崩溃信息",
            lambda row: ctk.CTkSwitch(row, text="", variable=self.log_window_var),
        )

        # ---------------- 高级设置 ----------------
        advanced_card = Card(instance, "高级设置")
        advanced_card.pack(fill="x", padx=4, pady=(0, 10))
        self.jvm_var = tk.StringVar()
        self._section_row(
            advanced_card.body,
            "JVM 参数",
            "追加到 java 命令里，例如 -XX:+UseG1GC -XX:MaxGCPauseMillis=50",
            lambda row: ctk.CTkEntry(
                row,
                textvariable=self.jvm_var,
                width=360,
                placeholder_text="-XX:+UseG1GC …",
                font=ctk.CTkFont(family="Consolas", size=12),
            ),
        )

        from gelauncher.core.process_priority import PRIORITY_LABELS
        from gelauncher.ui.widgets import Combo as _Combo

        self.priority_labels = dict(PRIORITY_LABELS)
        self.priority_var = tk.StringVar(value="正常")
        self._section_row(
            advanced_card.body,
            "进程优先级",
            "高优先级会让游戏更容易抢到 CPU，但可能拖慢系统其它程序",
            lambda row: _Combo(
                row,
                variable=self.priority_var,
                values=list(self.priority_labels),
                width=160,
                readonly=True,
            ),
        )

        self._section_row(
            instance,
            "重置为默认",
            "只重置这个实例在「实例设置」里的项，恢复成「设置」里的默认值",
            lambda row: button(row, "重置", self._reset_instance_settings, width=90),
        )

        # ---------------- 实例信息 ----------------
        info_card = Card(instance, "实例信息")
        info_card.pack(fill="x", padx=4, pady=(0, 10))
        self.info_vars = {
            key: tk.StringVar(value="-")
            for key in (
                "mainClass",
                "实例",
                "版本",
                "加载器",
                "assets",
                "库",
                "隔离目录",
            )
        }
        for text, key in (
            ("实例名", "实例"),
            ("游戏版本", "版本"),
            ("加载器", "加载器"),
            ("资源索引", "assets"),
            ("库数量", "库"),
            ("主类", "mainClass"),
            ("游戏目录", "隔离目录"),
        ):
            self._section_row(
                info_card.body,
                text,
                control_factory=lambda row, key=key: ctk.CTkLabel(
                    row,
                    textvariable=self.info_vars[key],
                    anchor="e",
                    justify="right",
                    wraplength=420,
                    text_color=theme.MUTED,
                    font=ctk.CTkFont(family="Microsoft YaHei UI", size=12),
                ),
            )

        # ---------------- 自动安装（可扩展加载器列表） ----------------
        from gelauncher.core.install_loader import LOADER_LABELS, LOADER_ORDER

        install = self._detail_sections["install"].body
        def _loader_header(header):
            self._loader_refresh_button = button(
                header,
                "↻ 刷新",
                self._refresh_loader_support,
                width=68,
                height=26,
                font=ctk.CTkFont(family="Microsoft YaHei UI", size=11),
                bg_color=theme.CARD,
            )
            return self._loader_refresh_button

        install_card = Card(install, "加载器管理", header_factory=_loader_header)
        install_card.pack(fill="x", padx=4, pady=(0, 10))
        self._loader_status_vars: dict[str, tk.StringVar] = {}
        self._loader_status_labels: dict[str, ctk.CTkLabel] = {}
        self._loader_action_buttons: dict[str, ctk.CTkButton] = {}
        self._loader_support_results: dict[str, object] = {}
        self._loader_support_pending: set[str] = set()
        self._loader_support_req_id: int = 0
        self._loader_support_base_mc: str = ""

        for kind in LOADER_ORDER:
            row = tk.Frame(install_card.body, highlightthickness=0, bd=0)
            row.pack(fill="x", padx=14, pady=7)
            theme.tag_surface(row, theme.CARD)
            left = tk.Frame(row, highlightthickness=0, bd=0)
            left.pack(side="left", fill="x", expand=True)
            theme.tag_surface(left, theme.CARD)
            ctk.CTkLabel(
                left,
                text=LOADER_LABELS[kind],
                anchor="w",
                fg_color="transparent",
                bg_color=theme.CARD,
                font=ctk.CTkFont(family="Microsoft YaHei UI", size=13, weight="bold"),
            ).pack(fill="x")
            st_var = tk.StringVar(value="未安装")
            st_lbl = ctk.CTkLabel(
                left,
                textvariable=st_var,
                anchor="w",
                fg_color="transparent",
                bg_color=theme.CARD,
                text_color=theme.MUTED,
                font=ctk.CTkFont(family="Microsoft YaHei UI", size=11),
            )
            st_lbl.pack(fill="x", pady=(2, 0))
            act_btn = button(
                row,
                "安装",
                lambda k=kind: self._on_loader_row_action(k),
                width=96,
                height=32,
                bg_color=theme.CARD,
            )
            act_btn.pack(side="right", padx=(14, 0))
            self._loader_status_vars[kind] = st_var
            self._loader_status_labels[kind] = st_lbl
            self._loader_action_buttons[kind] = act_btn

        # 保留既有属性名以兼容外部调用/测试
        self.fabric_button = self._loader_action_buttons["fabric"]
        self.forge_button = self._loader_action_buttons["forge"]
        self.neoforge_button = self._loader_action_buttons["neoforge"]

        repair_card = Card(install, "维护")
        repair_card.pack(fill="x", padx=4, pady=(0, 10))

        def _repair_control(row):
            self.repair_button = button(row, "补全文件", self._repair, width=110)
            return self.repair_button

        self._section_row(
            repair_card.body,
            "补全缺失文件",
            "黑屏 / 缺贴图 / 没声音时用，只补缺的文件",
            _repair_control,
        )

        # ---------------- 浏览 ----------------
        browse = self._detail_sections["browse"].body
        browse_card = Card(browse, "打开目录")
        browse_card.pack(fill="x", padx=4, pady=(0, 10))
        browse_items = (
            ("日志窗口", None),
            ("版本目录", None),
            ("世界", "saves"),
            ("模组", "mods"),
            ("资源包", "resourcepacks"),
            ("光影包", "shaderpacks"),
            ("截图", "screenshots"),
        )
        for text, folder in browse_items:
            if folder is None:
                action = self._open_log if text == "日志窗口" else self._open_version_dir
            else:
                action = lambda name=folder: self._browse(name)
            self._section_row(
                browse_card.body,
                text,
                "",
                control_factory=lambda row, action=action: button(
                    row, "打开", action, width=90
                ),
            )

        # ---------------- 管理 ----------------
        manage = self._detail_sections["manage"].body
        manage_card = Card(manage, "危险操作")
        manage_card.pack(fill="x", padx=4, pady=(0, 10))
        self.delete_hint_var = tk.StringVar(
            value="永久删除该实例目录，包含存档与模组"
        )
        self._section_row(
            manage_card.body,
            "删除实例",
            self.delete_hint_var,
            control_factory=lambda row: button(
                row, "删除这个实例", self._delete_version, danger=True, width=140
            ),
        )

        self._show_detail_section("instance")

        # 即时保存 + Java 提示
        self._loading = False
        self._save_job = None
        for variable in (
            self.memory_var,
            self.java_var,
            self.width_var,
            self.height_var,
            self.jvm_var,
        ):
            variable.trace_add("write", lambda *_: self._schedule_save())
        self.java_var.trace_add("write", lambda *_: self._update_java_hint())
        self.memory_var.trace_add("write", lambda *_: self._update_memory_bar())
        self.priority_var.trace_add("write", lambda *_: self._schedule_save())
        self.log_window_var.trace_add("write", lambda *_: self._schedule_save())

    def _parse_memory_mb(self) -> int:
        try:
            text = self.memory_var.get().strip()
            return int(text) if text else int(self.app.config.max_memory_mb)
        except ValueError:
            return int(self.app.config.max_memory_mb)

    def _update_memory_bar(self) -> None:
        if hasattr(self, "memory_bar"):
            self.memory_bar.update_allocated(self._parse_memory_mb())

    def _on_loader_row_action(self, kind: str) -> None:
        if not self.current:
            return
        from gelauncher.core.install_loader import installed_loaders

        installed = installed_loaders(self.app.layout, self.current)
        if kind in installed:
            self._uninstall_loader()
            return
        if kind in self._loader_support_pending:
            return
        result = self._loader_support_results.get(kind)
        if result is not None and getattr(result, "status", None) == "unsupported":
            return
        self._install_loader(kind)

    def _show_detail_section(self, name: str) -> None:
        if name not in self._detail_sections:
            return
        if getattr(self, "_current_detail_section", None) == name:
            return
        self._detail_nav.set_active(name)

        def _apply() -> None:
            self._current_detail_section = name
            section = self._detail_sections[name]
            section.tkraise()
            section.scroll_to_top()

        if self.detail_frame.winfo_ismapped() and hasattr(self.app, "transition"):
            self.app.transition(_apply, target=self._detail_content)
        else:
            _apply()

    def _reset_instance_settings(self) -> None:
        version_id = self.current
        if not version_id:
            return
        from gelauncher.ui.confirm import ask_confirm

        if not ask_confirm(
            self,
            title="重置实例设置",
            message=(
                f"把「{version_id}」的所有设置恢复成「设置」里的默认值？\n\n"
                "会重置：内存、Java、窗口尺寸、日志窗口、JVM 参数、进程优先级。"
            ),
            confirm_text="重置",
        ):
            return
        if self._save_job is not None:
            try:
                self.after_cancel(self._save_job)
            except tk.TclError:
                pass
            self._save_job = None
        self.app.config.forget_instance(version_id, root=self.app.layout.root)
        self.app.config.save()
        self.open(version_id)
        self.app.set_status(f"{version_id} 的设置已重置为默认值")

    def _step_memory(self, delta: int) -> None:
        try:
            current = int(self.memory_var.get().strip() or self.app.config.max_memory_mb)
        except ValueError:
            current = self.app.config.max_memory_mb
        value = max(512, min(32768, current + delta))
        self.memory_var.set(str(value))

    def show_list(self) -> None:
        def _apply() -> None:
            self.list_frame.tkraise()
            self.current = None
            self._loader_support_req_id += 1
            self._loader_support_pending.clear()
            self.refresh()

        if self.current is not None and hasattr(self.app, "transition"):
            self.app.transition(_apply, target=self)
        else:
            _apply()

    def open(self, version_id: str) -> None:
        try:
            version = self.app.layout.load_json(version_id)
        except VersionJsonError as exc:
            messagebox.showerror("读不了版本", str(exc))
            return
        from gelauncher.core.inherit import InheritError, resolve

        try:
            resolved = resolve(self.app.layout, version_id)
        except (InheritError, VersionJsonError):
            resolved = version
        self._current_version = resolved
        self.current = version_id
        self._loading = True
        settings = self.app.config.instance(version_id, root=self.app.layout.root)
        memory = settings.get("max_memory_mb")
        self.memory_var.set("" if memory in (None, "") else str(memory))
        java_path = str(settings.get("java_path") or "")
        self._required_java = resolved.required_java_version()
        self.java_var.set(java_path or self.AUTO_JAVA)
        self.width_var.set("" if settings.get("width") in (None, "") else str(settings["width"]))
        self.height_var.set("" if settings.get("height") in (None, "") else str(settings["height"]))
        self.log_window_var.set(bool(settings.get("show_log_window", False)))
        self.jvm_var.set(str(settings.get("jvm_args") or ""))
        priority_mode = str(settings.get("process_priority") or "normal")
        priority_label = next(
            (text for text, mode in self.priority_labels.items() if mode == priority_mode),
            "正常",
        )
        self.priority_var.set(priority_label)

        self.title_var.set(version_id)
        base = self.app.base_mc_version(version_id)
        self.info_vars["mainClass"].set(version.main_class or "?")
        self.info_vars["实例"].set(version_id)
        self.info_vars["版本"].set(base)
        self.info_vars["assets"].set(
            version.asset_index.id if version.asset_index else (version.assets or "?")
        )
        self.info_vars["库"].set(str(len(version.libraries)))
        version_dir_str = str(self.app.layout.version_dir(version_id))
        self.info_vars["隔离目录"].set(version_dir_str)
        if hasattr(self, "delete_hint_var"):
            self.delete_hint_var.set("永久删除该实例目录，包含存档与模组")
        if self._required_java:
            if resolved.allows_newer_java_soft():
                self.detail_status.set(f"推荐 Java {self._required_java}")
            else:
                self.detail_status.set(f"需要 Java {self._required_java}")
        else:
            self.detail_status.set("未标注 Java 版本")
        # 加载器列表状态：展示精确版本号 + 独立安装/卸载 + 兼容性检测
        from gelauncher.core.install_loader import (
            LOADER_LABELS,
            installed_loaders,
        )

        installed_map = installed_loaders(self.app.layout, version_id)
        if installed_map:
            loader_summary = " + ".join(
                f"{LOADER_LABELS.get(k, k)} {v}".strip() for k, v in installed_map.items()
            )
        else:
            loader_summary = "原版"
        self.info_vars["加载器"].set(loader_summary)
        self._start_loader_support_check(force_refresh=False)

        self.memory_bar.refresh_system(self._parse_memory_mb())
        self.refresh_java_choices()
        self._refresh_running_state()
        self._loading = False

        def _reveal_detail() -> None:
            self.detail_frame.tkraise()
            for sec in self._detail_sections.values():
                sec.scroll_to_top()

        if hasattr(self.app, "transition"):
            self.app.transition(_reveal_detail, text="加载实例详情…", target=self)
        else:
            _reveal_detail()

    # ---------------------------------------------------------------- 加载器兼容性

    def _start_loader_support_check(self, *, force_refresh: bool = False) -> None:
        if not self.current:
            return
        from gelauncher.core.install_loader import LOADER_ORDER, installed_loaders

        base = self.app.base_mc_version(self.current)
        self._loader_support_base_mc = base
        self._loader_support_req_id += 1
        req_id = self._loader_support_req_id
        installed_map = installed_loaders(self.app.layout, self.current)
        source_mode = str(self.app.config.download_source or "auto")
        self._loader_support_results = {}
        self._loader_support_pending = set()
        to_fetch: list[str] = []
        for kind in LOADER_ORDER:
            if kind in installed_map:
                continue
            cached = None
            if not force_refresh:
                cached = self.app.loader_support.peek(source_mode, kind, base)
            if cached is not None:
                self._loader_support_results[kind] = cached
            else:
                self._loader_support_pending.add(kind)
                to_fetch.append(kind)
        self._render_loader_rows()
        if to_fetch:
            self.app.check_loader_support_async(
                self.current,
                base,
                kinds=to_fetch,
                force_refresh=force_refresh,
                request_id=req_id,
            )

    def _refresh_loader_support(self) -> None:
        if self.current:
            self._start_loader_support_check(force_refresh=True)

    def _on_loader_support_result(
        self,
        version_id,
        mc_version,
        kind,
        result,
        request_id,
        *,
        force_refresh: bool = False,
    ) -> None:
        if (
            version_id != self.current
            or request_id != self._loader_support_req_id
            or mc_version != self._loader_support_base_mc
        ):
            return
        self._loader_support_pending.discard(kind)
        self._loader_support_results[kind] = result
        self._render_loader_rows()
        if force_refresh and getattr(result, "stale", False):
            self.app.set_status("刷新兼容列表失败，沿用本地缓存")

    def _on_loader_support_preloaded(self) -> None:
        if not self.current or not self._loader_support_pending:
            return
        from gelauncher.core.install_loader import LOADER_ORDER

        source_mode = str(self.app.config.download_source or "auto")
        changed = False
        for kind in LOADER_ORDER:
            if kind not in self._loader_support_pending:
                continue
            cached = self.app.loader_support.peek(
                source_mode, kind, self._loader_support_base_mc
            )
            if cached is not None:
                self._loader_support_results[kind] = cached
                self._loader_support_pending.discard(kind)
                changed = True
        if changed:
            self._render_loader_rows()

    def _render_loader_rows(self) -> None:
        if not self.current:
            return
        from gelauncher.core.install_loader import (
            LOADER_LABELS,
            LOADER_ORDER,
            installed_loaders,
            loaders_conflict,
        )

        installed_map = installed_loaders(self.app.layout, self.current)
        base = self._loader_support_base_mc or self.app.base_mc_version(self.current)
        disabled_colors = {
            "fg_color": ("#f3f4f6", "#2b2f36"),
            "hover_color": ("#e5e7eb", "#363b43"),
            "text_color": theme.MUTED,
        }
        for kind in LOADER_ORDER:
            btn = self._loader_action_buttons[kind]
            st_var = self._loader_status_vars[kind]
            st_lbl = self._loader_status_labels[kind]
            if kind in installed_map:
                ver = installed_map[kind]
                st_var.set(f"已安装 {ver}" if ver else "已安装")
                st_lbl.configure(text_color=("#16a34a", "#4ade80"))
                btn.configure(
                    state="normal",
                    text="卸载",
                    fg_color="#dc2626",
                    hover_color="#b91c1c",
                    text_color="#ffffff",
                )
                continue
            result = self._loader_support_results.get(kind)
            status = getattr(result, "status", None) if result is not None else None
            if status == "unsupported":
                st_var.set(f"不支持 MC {base}")
                st_lbl.configure(text_color=theme.MUTED)
                btn.configure(state="disabled", text="不支持", **disabled_colors)
                continue
            if kind in self._loader_support_pending:
                st_var.set("正在检测当前版本兼容性…")
                st_lbl.configure(text_color=theme.MUTED)
                btn.configure(state="disabled", text="检测中…", **disabled_colors)
                continue
            conflicts = [
                LOADER_LABELS.get(other, other)
                for other in installed_map
                if loaders_conflict(kind, other)
            ]
            if conflicts:
                st_var.set(
                    f"与已安装的 {' / '.join(conflicts)} 冲突，需先卸载"
                )
                st_lbl.configure(text_color=("#d97706", "#fbbf24"))
                btn.configure(state="disabled", text="冲突", **disabled_colors)
                continue
            if status == "unknown":
                st_var.set("未能获取兼容列表（仍可尝试安装）")
                st_lbl.configure(text_color=("#d97706", "#fbbf24"))
                btn.configure(
                    state="normal",
                    text="安装",
                    fg_color=theme.ACCENT,
                    hover_color=theme.ACCENT_HOVER,
                    text_color="#ffffff",
                )
                continue
            st_var.set("未安装")
            st_lbl.configure(text_color=theme.MUTED)
            btn.configure(
                state="normal",
                text="安装",
                fg_color=theme.ACCENT,
                hover_color=theme.ACCENT_HOVER,
                text_color="#ffffff",
            )
        refresh_btn = getattr(self, "_loader_refresh_button", None)
        if refresh_btn is not None:
            if self._loader_support_pending:
                refresh_btn.configure(state="disabled", text="检测中…")
            else:
                refresh_btn.configure(state="normal", text="↻ 刷新")

    # ---------------------------------------------------------------- 即时保存

    def _schedule_save(self) -> None:
        """改一下就存；用 400ms 防抖，避免每敲一个字符写一次文件。"""
        if getattr(self, "_loading", False) or not self.current:
            return
        if self._save_job is not None:
            try:
                self.after_cancel(self._save_job)
            except tk.TclError:
                pass
        self._save_job = self.after(400, self._save_now)

    def _save_now(self) -> None:
        self._save_job = None
        version_id = self.current
        if not version_id:
            return
        text = self.memory_var.get().strip()
        memory: int | None = None
        if text:
            try:
                memory = int(text)
            except ValueError:
                return  # 还在输入中，先别存
        self.app.config.update_instance(
            version_id,
            root=self.app.layout.root,
            max_memory_mb=memory,
            java_path=(
                ""
                if self.java_var.get().strip() == self.AUTO_JAVA
                else self.java_var.get().strip()
            ),
            width=self._int_or_none(self.width_var.get()),
            height=self._int_or_none(self.height_var.get()),
            show_log_window=bool(self.log_window_var.get()),
            jvm_args=self.jvm_var.get().strip(),
            process_priority=self.priority_labels.get(self.priority_var.get(), "normal"),
        )
        self.app.config.save()

    def save_settings(self) -> None:
        """兼容旧调用点：立即把当前值落盘。"""
        self._save_now()

    @staticmethod
    def _int_or_none(text: str) -> int | None:
        text = text.strip()
        if not text:
            return None
        try:
            return int(text)
        except ValueError:
            return None

    def _browse_java(self) -> None:
        path = filedialog.askopenfilename(
            title="选 java.exe",
            filetypes=[("java", "java.exe"), ("可执行文件", "*.exe"), ("全部", "*.*")],
        )
        if not path:
            return
        self.java_var.set(path)
        self.app.add_java_path(path)
        self.refresh_java_choices()

    def _detect_java(self) -> None:
        self.app.detect_java()

    def _refresh_java_hint_async(self) -> None:
        self._java_warm = False
        self._update_java_hint()

    def refresh_java_choices(self) -> None:
        self.java_combo.configure(values=[self.AUTO_JAVA, *self.app.java_choices()])
        self._update_java_hint()

    def _update_java_hint(self) -> None:
        """在选择框下面显示"自动会选哪个 Java"，不满足版本要求时标红。"""
        import threading

        from gelauncher.core import java as java_core

        required = getattr(self, "_required_java", None)
        value = self.java_var.get().strip()
        paths = list(self.app.java_choices())

        # 第一次点开版本时，别在 UI 线程里跑 java -version（每个要几百毫秒）
        preferred = getattr(self.app.config, "java_path", "")
        if preferred and preferred not in paths:
            paths.append(preferred)
        missing = any(
            java_core.cached_java(item) is java_core._MISSING for item in paths
        )
        if missing:
            self.java_hint_var.set("正在检测 Java…")
            if not getattr(self, "_java_warm", False):
                self._java_warm = True

                def warm() -> None:
                    for item in paths:
                        try:
                            java_core.probe_java_cached(item)
                        except Exception:  # noqa: BLE001
                            pass
                    try:
                        self.app.messages.put(("java_hint", None))
                    except Exception:  # noqa: BLE001 - 窗口已关
                        pass

                threading.Thread(target=warm, daemon=True).start()
            return

        from gelauncher.core.java import (
            choose_java,
            evaluate_java_compatibility,
            java_major_compatible,
            probe_java_cached,
        )

        color = "#666"
        if not value or value == self.AUTO_JAVA:
            runtime, satisfied = choose_java(
                required, self.app.java_choices(), preferred=self.app.config.java_path
            )
            if runtime is None:
                text = "自动选择未找到可用 Java，请点击「检测」或手动指定"
                color = "#b00020"
            elif satisfied:
                text = f"自动选用 Java {runtime.major}\n{runtime.path}"
            else:
                text = (
                    f"未找到 Java {required}，暂退回 Java {runtime.major}"
                    f"（建议安装 Java {required}）\n{runtime.path}"
                )
                color = "#b00020"
        else:
            runtime = probe_java_cached(value)
            if runtime is None:
                text = f"手动指定的 Java 无法运行\n{value}"
                color = "#b00020"
            elif self._current_version is not None:
                compat = evaluate_java_compatibility(
                    self._current_version, runtime.major
                )
                if compat == "ok":
                    text = f"手动指定 Java {runtime.major}\n{value}"
                elif compat == "soft_warn":
                    text = (
                        f"手动指定 Java {runtime.major}"
                        f"（官方推荐 Java {required}）\n{value}"
                    )
                else:
                    if required is not None and required <= 8:
                        text = f"手动指定为 Java {runtime.major}，该版本需要 Java 8，可能启动失败\n{value}"
                    else:
                        text = f"手动指定为 Java {runtime.major}，低于要求的 Java {required}，可能启动失败\n{value}"
                    color = "#b00020"
            else:
                text = f"手动指定 Java {runtime.major}\n{value}"
        self.java_hint_var.set(text)
        try:
            self.java_hint_label.configure(text_color=color)
        except tk.TclError:
            pass

    def _start(self) -> None:
        if self.current:
            if self._save_job is not None:
                try:
                    self.after_cancel(self._save_job)
                except tk.TclError:
                    pass
                self._save_job = None
            self._save_now()
            self.app.launch(self.current)

    def _open_log(self) -> None:
        if self.current:
            self.app.open_log_window(self.current)

    def _open_version_dir(self) -> None:
        self._browse(None)

    def _browse(self, folder: str | None) -> None:
        """在资源管理器里打开版本目录（或其下的世界/模组/资源包…）。"""
        import os

        if not self.current:
            return
        path = self.app.layout.version_dir(self.current)
        if folder:
            path = path / folder
            try:
                path.mkdir(parents=True, exist_ok=True)
            except OSError as exc:
                messagebox.showwarning("建不了目录", f"{path}\n{exc}")
                return
        if path.is_dir():
            os.startfile(str(path))  # noqa: S606
        else:
            messagebox.showwarning("目录不存在", str(path))

    def _install_loader(self, kind: str) -> None:
        from gelauncher.ui.loader_dialog import LoaderInstallDialog

        if self.current:
            LoaderInstallDialog(
                self,
                self.app,
                self.current,
                self.app.base_mc_version(self.current),
                kind,
                self.app.install_loader,
            )

    def _uninstall_loader(self) -> None:
        if self.current:
            self.app.detach_loader(self.current)

    def _repair(self) -> None:
        if self.current:
            self.app.repair_instance(self.current)

    def _delete_version(self) -> None:
        if self.current:
            self.app.delete_version(self.current)

    def _refresh_running_state(self) -> None:
        running = bool(self.current and self.app.is_running(self.current))
        self.start_button.configure(
            state="disabled" if running else "normal",
            text="● 正在运行" if running else "▶ 启动游戏",
        )

    def on_show(self) -> None:
        self.refresh_dirs()
        self.refresh(force=False)


# --------------------------------------------------------------------------- #
# 账号
# --------------------------------------------------------------------------- #


class AccountsPage(Page):
    title = "账号"

    def __init__(self, parent: tk.Misc, app) -> None:
        import customtkinter as ctk

        from gelauncher.ui.instance_list import InstanceList
        from gelauncher.ui.widgets import Card, DropdownButton, button

        super().__init__(parent, app)
        self.columnconfigure(0, weight=1)
        self.rowconfigure(1, weight=1)
        self._entries: dict[str, dict] = {}
        self._uuids: dict[str, str] = {}
        self._dropdown = None
        self._accounts_fingerprint = None

        from gelauncher.ui import theme

        header = ctk.CTkFrame(self, fg_color=theme.BG)
        header.grid(row=0, column=0, sticky="ew", pady=(0, 8))
        header.columnconfigure(0, weight=1)
        ctk.CTkLabel(
            header,
            text="账号",
            anchor="w",
            font=ctk.CTkFont(family="Microsoft YaHei UI", size=16, weight="bold"),
        ).grid(row=0, column=0, sticky="w")
        # 保留变量兼容测试，不再在右上角冗余显示
        self.current_var = tk.StringVar(value="")
        self.add_button = DropdownButton(
            header,
            "+ 添加账号",
            items=[
                ("微软正版账号…", self.add_microsoft),
                ("离线账号…", self.add_offline),
            ],
            accent=True,
            width=136,
            height=34,
        )
        self.add_button.grid(row=0, column=1, sticky="e")

        list_card = Card(self, "已添加的账号")
        list_card.grid(row=1, column=0, sticky="nsew")
        list_card.body.rowconfigure(0, weight=1)
        list_card.body.columnconfigure(0, weight=1)
        self.tree = InstanceList(
            list_card.body,
            headers=("账号", "类型", "UUID"),
            column_widths=(220, 84, 300),
            row_height=46,
            radio=True,
            mono_columns=(1,),
            actions=(("copy", "复制 UUID", "normal"), ("delete", "删除", "danger")),
            on_row=self._on_account_row,
            on_action=self._on_account_action,
            on_double=lambda _iid: self.use_selected(),
        )
        self.tree.grid(row=0, column=0, sticky="nsew")

    def _popup_add_menu(self) -> None:
        self.add_button.toggle_menu()

    # ------------------------------------------------------------------

    def on_show(self) -> None:
        self.refresh()

    def refresh(self) -> None:
        from gelauncher.core.command import Account

        config = self.app.config
        current = config.current_account()
        entries = config.account_entries()
        fingerprint = (
            (current.get("kind"), current.get("name")),
            tuple(
                (
                    entry.get("kind"),
                    entry.get("name"),
                    str(entry.get("uuid") or ""),
                    str(entry.get("detail") or ""),
                )
                for entry in entries
            ),
        )
        if fingerprint == self._accounts_fingerprint:
            return
        self._accounts_fingerprint = fingerprint
        self._entries.clear()
        self._uuids.clear()

        rows: list[tuple[str, str, tuple[str, str]]] = []
        for entry in entries:
            key = f"{entry['kind']}|{entry['name']}"
            self._entries[key] = entry
            raw_uuid = str(entry.get("uuid") or "").strip()
            if not raw_uuid and entry["kind"] != "msa":
                raw_uuid = Account.offline(entry["name"]).resolved_uuid
            uuid_hex = (raw_uuid or "").replace("-", "")
            self._uuids[key] = uuid_hex
            rows.append(
                (
                    key,
                    entry["name"],
                    (entry["detail"], uuid_hex),
                )
            )
        self.tree.set_rows(rows)
        config_kind = "微软账号" if current["kind"] == "msa" else "离线账号"
        self.current_var.set(f"当前：{current['name']}（{config_kind}）")
        for key, entry in self._entries.items():
            if entry["kind"] == current["kind"] and entry["name"] == current["name"]:
                self.tree.selection_set(key)
                self.tree.see(key)

    def flush_lists(self) -> None:
        widget = getattr(self, "tree", None)
        flush = getattr(widget, "flush_redraw", None)
        if callable(flush):
            try:
                flush()
            except Exception:  # noqa: BLE001
                pass

    def _on_account_row(self, iid: str) -> None:
        entry = self._entries.get(iid)
        if entry is None:
            return
        current = self.app.config.current_account()
        if entry["kind"] == current["kind"] and entry["name"] == current["name"]:
            return
        if not self.app.config.select_account(entry["name"], entry["kind"]):
            return
        self.app.config.save()
        self.refresh()
        self.app.set_status(f"当前账号：{entry['name']}")

    def _on_account_action(self, iid: str, action: str) -> None:
        entry = self._entries.get(iid)
        if entry is None:
            return
        if action == "copy":
            uuid_hex = self._uuids.get(iid, "")
            if uuid_hex:
                try:
                    self.clipboard_clear()
                    self.clipboard_append(uuid_hex)
                except tk.TclError:
                    pass
                self.app.set_status(f"已复制 {entry['name']} 的 UUID")
        elif action == "delete":
            self._remove_entry(entry)

    def _selected_entry(self) -> dict | None:
        selection = self.tree.selection()
        if not selection:
            return None
        return self._entries.get(selection[0])

    # ------------------------------------------------------------------ 添加

    def add_offline(self) -> None:
        from gelauncher.ui.offline_dialog import ask_offline_name

        name = ask_offline_name(self)
        if not name:
            return
        name = name.strip()
        if not self.app.config.add_account(name):
            messagebox.showinfo("重复了", f"离线账号 {name} 已经在列表里")
            return
        self.app.config.save()
        self.refresh()
        self.app.set_status(f"已添加离线账号 {name}")

    def add_microsoft(self) -> None:
        from gelauncher.ui.msa_login import login_microsoft

        record = login_microsoft(
            self,
            self.app.config.msa_client_id,
            self.app.config.msa_authority,
        )
        if not record:
            return
        self.app.config.add_msa_account(record)
        if record.get("authority"):
            self.app.config.msa_authority = record["authority"]
        self.app.config.save()
        self.refresh()
        self.app.set_status(f"已登录微软账号 {record.get('name')}")

    # ------------------------------------------------------------------ 选择 / 删除

    def use_selected(self) -> None:
        entry = self._selected_entry()
        if entry is None:
            return
        if not self.app.config.select_account(entry["name"], entry["kind"]):
            return
        self.app.config.save()
        self.refresh()
        self.app.set_status(f"当前账号：{entry['name']}")

    def _remove_entry(self, entry: dict) -> None:
        name = entry["name"]
        kind = entry["kind"]
        label_text = "微软账号" if kind == "msa" else "离线账号"
        from gelauncher.ui.confirm import ask_danger

        if not ask_danger(
            self,
            title="删除账号",
            message=f"删掉{label_text}「{name}」？",
            confirm_text="删除",
        ):
            return
        if kind == "msa":
            self.app.config.remove_msa_account(name)
        else:
            self.app.config.remove_account(name)
        self.app.config.save()
        self.refresh()
        self.app.set_status(f"已删除{label_text} {name}")

    def remove_selected(self) -> None:
        entry = self._selected_entry()
        if entry is None:
            return
        self._remove_entry(entry)


# --------------------------------------------------------------------------- #
# 设置
# --------------------------------------------------------------------------- #


class SettingsPage(Page):
    #: 全局 Java 默认值里的“自动”选项
    AUTO_JAVA = AUTO_JAVA_LABEL

    title = "设置"

    def _row(self, parent, title: str, subtitle: str = "", control_factory=None):
        from gelauncher.ui.widgets import settings_row

        return settings_row(parent, title, subtitle, control_factory)

    def _build_shell(self) -> None:
        from gelauncher.ui.widgets import Card, NavList

        body = ctk.CTkFrame(self, fg_color="transparent")
        body.grid(row=0, column=0, sticky="nsew")
        self.columnconfigure(0, weight=1)
        self.rowconfigure(0, weight=1)
        body.columnconfigure(1, weight=1)
        body.rowconfigure(0, weight=1)

        nav = ctk.CTkFrame(body, corner_radius=10, fg_color=theme.CARD, width=170)
        nav.grid(row=0, column=0, sticky="ns", padx=(0, 10))
        nav.grid_propagate(False)
        nav.columnconfigure(0, weight=1)
        nav.rowconfigure(1, weight=1)
        self._setting_nav = NavList(
            nav,
            (
                ("general", "常规"),
                ("appearance", "外观"),
                ("env", "环境"),
                ("about", "关于"),
            ),
            self._show_section,
            bg_token=theme.CARD,
            item_height=38,
            item_gap=4,
            pad_x=8,
            pad_y=4,
            radius=8,
        )
        self._setting_nav.grid(row=0, column=0, sticky="ew")
        self._setting_nav_buttons = self._setting_nav.handles

        from gelauncher.ui.widgets import Card, MemoryStatusBar, SmoothScrollFrame

        content = ctk.CTkFrame(body, fg_color="transparent")
        content.grid(row=0, column=1, sticky="nsew")
        content.columnconfigure(0, weight=1)
        content.rowconfigure(0, weight=1)
        self._setting_content = content
        self._setting_sections: dict[str, SmoothScrollFrame] = {}
        for key in ("general", "appearance", "env", "about"):
            section = SmoothScrollFrame(content)
            section.grid(row=0, column=0, sticky="nsew")
            self._setting_sections[key] = section

        # 常规
        general = self._setting_sections["general"].body
        basic_card = Card(general, "基本设置（默认值）")
        basic_card.pack(fill="x", padx=4, pady=(0, 10))

        self.java_var = tk.StringVar()

        def _java_control(row):
            from gelauncher.ui.widgets import Combo, button

            frame = ctk.CTkFrame(row, fg_color="transparent")
            self.java_combo = Combo(
                frame,
                variable=self.java_var,
                values=[self.AUTO_JAVA, *self.app.java_choices()],
                width=300,
                readonly=True,
            )
            self.java_combo.pack(side="left")
            button(frame, "浏览…", self.browse_java, width=68, height=30).pack(
                side="left", padx=(6, 0)
            )
            button(frame, "检测", self.detect_java, width=68, height=30).pack(
                side="left", padx=(6, 0)
            )
            return frame

        self._row(basic_card.body, "游戏 Java", "", _java_control)

        self.java_list_var = tk.StringVar(value="")
        self.java_list_label = ctk.CTkLabel(
            basic_card.body,
            textvariable=self.java_list_var,
            anchor="w",
            justify="left",
            text_color=theme.MUTED,
            bg_color=theme.CARD,
            wraplength=620,
            font=ctk.CTkFont(family="Microsoft YaHei UI", size=11),
        )
        self.java_list_label.pack(fill="x", padx=14, pady=(0, 8))

        def _refit_java_list(event) -> None:
            from gelauncher.ui import theme as theme_mod

            self.java_list_label.configure(
                wraplength=max(int(event.width / theme_mod.scale_factor()) - 28, 260)
            )

        basic_card.body.bind("<Configure>", _refit_java_list, add="+")

        self.memory_var = tk.StringVar()

        def _memory_control(row):
            from gelauncher.ui.widgets import button

            frame = ctk.CTkFrame(row, fg_color="transparent")
            ctk.CTkEntry(frame, textvariable=self.memory_var, width=100).pack(side="left")
            button(frame, "−", lambda: self._step_memory(-512), width=32, height=30).pack(
                side="left", padx=(8, 0)
            )
            button(frame, "+", lambda: self._step_memory(512), width=32, height=30).pack(
                side="left", padx=(4, 0)
            )
            ctk.CTkLabel(
                frame,
                text="MB",
                text_color=theme.MUTED,
                font=ctk.CTkFont(family="Microsoft YaHei UI", size=12),
            ).pack(side="left", padx=(8, 0))
            return frame

        self._row(basic_card.body, "游戏内存", "", _memory_control)
        self.memory_bar = MemoryStatusBar(basic_card.body, card_bg=True)
        self.memory_bar.pack(fill="x", padx=14, pady=(0, 8))

        self.default_width_var = tk.StringVar()
        self.default_height_var = tk.StringVar()

        def _size_control(row):
            frame = ctk.CTkFrame(row, fg_color="transparent")
            ctk.CTkEntry(frame, textvariable=self.default_width_var, width=80).pack(side="left")
            ctk.CTkLabel(
                frame,
                text="×",
                text_color=theme.MUTED,
                font=ctk.CTkFont(family="Microsoft YaHei UI", size=12),
            ).pack(side="left", padx=6)
            ctk.CTkEntry(frame, textvariable=self.default_height_var, width=80).pack(side="left")
            return frame

        self._row(basic_card.body, "游戏窗口尺寸", "留空则使用游戏默认值", _size_control)

        self.log_window_var = tk.BooleanVar(value=False)
        self._row(
            basic_card.body,
            "启动时打开日志窗口",
            "便于查看启动与崩溃信息",
            lambda row: ctk.CTkSwitch(row, text="", variable=self.log_window_var),
        )

        advanced_card = Card(general, "高级设置（默认值）")
        advanced_card.pack(fill="x", padx=4, pady=(0, 10))

        self.default_jvm_var = tk.StringVar()
        self._row(
            advanced_card.body,
            "JVM 参数",
            "追加到 java 命令里，例如 -XX:+UseG1GC -XX:MaxGCPauseMillis=50",
            lambda row: ctk.CTkEntry(
                row,
                textvariable=self.default_jvm_var,
                width=360,
                font=ctk.CTkFont(family="Consolas", size=12),
            ),
        )

        from gelauncher.core.process_priority import PRIORITY_LABELS

        self.priority_labels = dict(PRIORITY_LABELS)
        self.default_priority_var = tk.StringVar(value="正常")

        def _priority_control(row):
            from gelauncher.ui.widgets import Combo

            return Combo(
                row,
                variable=self.default_priority_var,
                values=list(self.priority_labels),
                width=160,
                readonly=True,
            )

        self._row(
            advanced_card.body,
            "进程优先级",
            "高优先级会让游戏更容易抢到 CPU，但可能拖慢系统其它程序",
            _priority_control,
        )

        other_card = Card(general, "其它")
        other_card.pack(fill="x", padx=4, pady=(0, 10))
        self.source_labels = {
            "自动（官方优先 + 镜像兜底）": "auto",
            "仅官方（Mojang）": "official",
            "仅镜像（BMCLAPI）": "mirror",
        }
        self.source_var = tk.StringVar()

        def _source_control(row):
            from gelauncher.ui.widgets import Combo

            self.source_combo = Combo(
                row,
                variable=self.source_var,
                values=list(self.source_labels),
                width=260,
                readonly=True,
            )
            return self.source_combo

        self._row(other_card.body, "下载源", "", _source_control)

        self.proxy_labels = {
            "自动（国内镜像直连）": "auto",
            "强制直连（不走代理）": "direct",
            "全部跟随系统代理": "system",
        }
        self.download_proxy_var = tk.StringVar()

        def _download_proxy_control(row):
            from gelauncher.ui.widgets import Combo

            self.download_proxy_combo = Combo(
                row,
                variable=self.download_proxy_var,
                values=list(self.proxy_labels),
                width=220,
                readonly=True,
            )
            return self.download_proxy_combo

        self._row(
            other_card.body,
            "下载代理",
            "仅作用于启动器下载，不影响游戏内网络",
            _download_proxy_control,
        )

        self.download_threads_values = ["4", "8", "16（推荐）", "32", "64"]
        self.download_threads_var = tk.StringVar()

        def _download_threads_control(row):
            from gelauncher.ui.widgets import Combo

            self.download_threads_combo = Combo(
                row,
                variable=self.download_threads_var,
                values=self.download_threads_values,
                width=160,
                readonly=True,
            )
            return self.download_threads_combo

        self._row(
            other_card.body,
            "下载并发数",
            "同时下载的文件数",
            _download_threads_control,
        )

        self.download_split_var = tk.BooleanVar(
            value=bool(self.app.config.download_split)
        )
        self._row(
            other_card.body,
            "大文件分片加速",
            "4 MB 以上文件分段并行下载",
            lambda row: ctk.CTkSwitch(
                row, text="", variable=self.download_split_var
            ),
        )

        def _reset_control(row):
            from gelauncher.ui.widgets import button

            return button(row, "恢复默认", self._reset_defaults, width=100)

        self._row(
            other_card.body,
            "恢复默认设置",
            "不影响账号、游戏目录与实例",
            _reset_control,
        )

        # 外观
        appearance = self._setting_sections["appearance"].body
        appearance_card = Card(appearance, "主题")
        appearance_card.pack(fill="x", padx=4, pady=(0, 10))
        from gelauncher.ui import theme as theme_module

        self.appearance_labels = dict(theme_module.MODE_LABELS)
        self.appearance_var = tk.StringVar(
            value=next(
                text
                for text, mode in self.appearance_labels.items()
                if mode == self.app.config.appearance
            )
        )

        def _appearance_control(row):
            from gelauncher.ui.widgets import Combo

            self.appearance_combo = Combo(
                row,
                variable=self.appearance_var,
                values=list(self.appearance_labels),
                width=180,
                readonly=True,
                command=self._apply_appearance,
            )
            return self.appearance_combo

        self._row(appearance_card.body, "主题色", "", _appearance_control)

        # 环境
        env = self._setting_sections["env"].body
        env_card = Card(env, "环境")
        env_card.pack(fill="x", padx=4, pady=(0, 10))

        self.env_system_var = tk.StringVar(value="")
        self._row(
            env_card.body,
            "系统",
            "",
            lambda row: ctk.CTkLabel(
                row,
                textvariable=self.env_system_var,
                anchor="e",
                text_color=theme.MUTED,
                font=ctk.CTkFont(family="Microsoft YaHei UI", size=12),
            ),
        )
        self.env_dir_var = tk.StringVar(value="")
        self._row(
            env_card.body,
            "游戏目录",
            "",
            lambda row: ctk.CTkLabel(
                row,
                textvariable=self.env_dir_var,
                anchor="e",
                justify="right",
                wraplength=420,
                text_color=theme.MUTED,
                font=ctk.CTkFont(family="Microsoft YaHei UI", size=12),
            ),
        )

        def _detect_control(row):
            from gelauncher.ui.widgets import button

            return button(row, "检测", self.detect_java, width=80)

        self._row(
            env_card.body,
            "本机 Java",
            "",
            _detect_control,
        )

        self.env_java_list_label = ctk.CTkLabel(
            env_card.body,
            textvariable=self.java_list_var,
            anchor="w",
            justify="left",
            text_color=theme.MUTED,
            bg_color=theme.CARD,
            wraplength=760,
            font=ctk.CTkFont(family="Microsoft YaHei UI", size=12),
        )
        self.env_java_list_label.pack(fill="x", padx=14, pady=(0, 10))

        def _refit_env(event) -> None:
            from gelauncher.ui import theme as theme_mod

            wrap = max(int(event.width / theme_mod.scale_factor()) - 28, 260)
            self.env_java_list_label.configure(wraplength=wrap)

        env_card.body.bind("<Configure>", _refit_env, add="+")

        from gelauncher.config import config_dir
        from gelauncher.ui.widgets import button as _btn

        diag_card = Card(env, "诊断与目录")
        diag_card.pack(fill="x", padx=4, pady=(0, 10))
        app_log_file = getattr(
            getattr(self.app, "app_logger", None), "path", None
        ) or (config_dir() / "logs" / "gelauncher.log")
        self.env_app_log_var = tk.StringVar(value=str(app_log_file))
        self.env_logs_dir_var = tk.StringVar(value=str(self.app.layout.root / "logs"))
        self.env_config_dir_var = tk.StringVar(value=str(config_dir()))

        def _open_app_log_control(row):
            self.open_app_log_button = _btn(
                row, "打开", self._open_app_log, width=80
            )
            return self.open_app_log_button

        self._row(
            diag_card.body,
            "启动器日志",
            self.env_app_log_var,
            _open_app_log_control,
        )
        self._row(
            diag_card.body,
            "日志目录",
            self.env_logs_dir_var,
            lambda row: _btn(row, "浏览", self._open_logs_dir, width=80),
        )
        self._row(
            diag_card.body,
            "配置目录",
            self.env_config_dir_var,
            lambda row: _btn(row, "浏览", self._open_config_dir, width=80),
        )

        # 关于
        about = self._setting_sections["about"].body
        about_card = Card(about, "关于")
        about_card.pack(fill="x", padx=4, pady=(0, 10))
        self._row(
            about_card.body,
            "启动器版本",
            "",
            lambda row: ctk.CTkLabel(
                row,
                text=f"Ge 启动器 {__version__}",
                anchor="e",
                font=ctk.CTkFont(family="Microsoft YaHei UI", size=12, weight="bold"),
            ),
        )
        self.auto_check_update_var = tk.BooleanVar(
            value=bool(self.app.config.auto_check_update)
        )
        self._row(
            about_card.body,
            "自动检查更新",
            "",
            lambda row: ctk.CTkSwitch(
                row, text="", variable=self.auto_check_update_var
            ),
        )
        self.update_status_var = tk.StringVar(
            value="点击右侧检查最新正式版"
        )

        def _check_update_control(row):
            self.check_update_button = _btn(
                row, "检查更新", self._check_update, width=100
            )
            return self.check_update_button

        self._row(
            about_card.body,
            "软件更新",
            self.update_status_var,
            _check_update_control,
        )

        def _cnb_repo_control(row):
            return _btn(
                row, "打开 CNB 仓库", self._open_cnb_repo, width=130
            )

        self._row(
            about_card.body,
            "CNB 国内镜像",
            "https://cnb.cool/studentbuilding-studio/GeLauncher",
            _cnb_repo_control,
        )
        from pathlib import Path as _Path
        from gelauncher.core import updater as _updater

        _exe, _mode = _updater.current_executable()
        program = _exe if _exe is not None else _Path.cwd()
        self._row(
            about_card.body,
            "程序位置",
            "",
            lambda row: ctk.CTkLabel(
                row,
                text=str(program),
                anchor="e",
                justify="right",
                wraplength=320,
                text_color=theme.MUTED,
                font=ctk.CTkFont(family="Microsoft YaHei UI", size=11),
            ),
        )
        self._row(
            about_card.body,
            "GitHub 仓库",
            "https://github.com/StudentBuilding-Studio/GeLauncher",
            lambda row: ctk.CTkButton(
                row,
                text="打开 GitHub 仓库",
                width=170,
                height=32,
                corner_radius=8,
                fg_color=theme.ACCENT,
                hover_color=theme.ACCENT_HOVER,
                text_color="#ffffff",
                command=self._open_repo,
            ),
        )

        self._show_section("general")

        # 即时保存
        self._loading = False
        self._save_job = None
        for variable in (
            self.memory_var,
            self.java_var,
            self.default_width_var,
            self.default_height_var,
            self.default_jvm_var,
            self.default_priority_var,
        ):
            variable.trace_add("write", lambda *_: self._schedule_save())
        self.memory_var.trace_add("write", lambda *_: self._update_memory_bar())
        self.log_window_var.trace_add("write", lambda *_: self._schedule_save())
        self.source_var.trace_add("write", lambda *_: self._schedule_save())
        self.download_proxy_var.trace_add("write", lambda *_: self._schedule_save())
        self.download_threads_var.trace_add("write", lambda *_: self._schedule_save())
        self.download_split_var.trace_add("write", lambda *_: self._schedule_save())
        self.auto_check_update_var.trace_add(
            "write", lambda *_: self._schedule_save()
        )

    def _update_memory_bar(self) -> None:
        if not hasattr(self, "memory_bar"):
            return
        try:
            mb = int(self.memory_var.get().strip() or self.app.config.max_memory_mb)
        except ValueError:
            mb = int(self.app.config.max_memory_mb)
        self.memory_bar.update_allocated(mb)

    def _show_section(self, name: str) -> None:
        if name not in self._setting_sections:
            return
        if getattr(self, "_current_setting_section", None) == name:
            return
        self._setting_nav.set_active(name)

        def _apply() -> None:
            self._current_setting_section = name
            section = self._setting_sections[name]
            section.tkraise()
            section.scroll_to_top()

        if self.winfo_ismapped() and hasattr(self.app, "transition"):
            self.app.transition(_apply, target=self._setting_content)
        else:
            _apply()

    def __init__(self, parent: tk.Misc, app) -> None:
        super().__init__(parent, app)
        self._build_shell()

    @staticmethod
    def _set_if_changed(var, value) -> bool:
        try:
            if var.get() == value:
                return False
        except Exception:  # noqa: BLE001
            pass
        var.set(value)
        return True

    def on_show(self) -> None:
        config = self.app.config
        self._loading = True
        memory_changed = self._set_if_changed(
            self.memory_var, str(config.max_memory_mb)
        )
        self._set_if_changed(self.java_var, config.java_path or self.AUTO_JAVA)
        self._set_if_changed(self.log_window_var, bool(config.show_log_window))
        self._set_if_changed(
            self.auto_check_update_var, bool(config.auto_check_update)
        )
        source = next(
            (text for text, mode in self.source_labels.items() if mode == config.download_source),
            next(iter(self.source_labels)),
        )
        self._set_if_changed(self.source_var, source)
        proxy = next(
            (
                text
                for text, mode in self.proxy_labels.items()
                if mode == config.download_proxy
            ),
            next(iter(self.proxy_labels)),
        )
        self._set_if_changed(self.download_proxy_var, proxy)
        threads_value = int(getattr(config, "download_threads", 16))
        self._set_if_changed(
            self.download_threads_var,
            "16（推荐）" if threads_value == 16 else str(threads_value)
        )
        self._set_if_changed(self.download_split_var, bool(config.download_split))
        appearance = next(
            (
                text
                for text, mode in self.appearance_labels.items()
                if mode == config.appearance
            ),
            next(iter(self.appearance_labels)),
        )
        self._set_if_changed(self.appearance_var, appearance)
        self._set_if_changed(
            self.default_width_var,
            "" if config.width in (None, "") else str(config.width),
        )
        self._set_if_changed(
            self.default_height_var,
            "" if config.height in (None, "") else str(config.height),
        )
        self._set_if_changed(self.default_jvm_var, config.jvm_args or "")
        priority_label = next(
            (
                text
                for text, mode in self.priority_labels.items()
                if mode == (config.process_priority or "normal")
            ),
            "正常",
        )
        self._set_if_changed(self.default_priority_var, priority_label)
        self._loading = False
        if memory_changed or not getattr(self, "_memory_bar_ready", False):
            self.memory_bar.refresh_system(int(config.max_memory_mb))
            self._memory_bar_ready = True
        self.refresh_java_choices()
        env = current_env()
        self._set_if_changed(self.env_system_var, f"{env.os_name} / {env.arch}")
        self._set_if_changed(self.env_dir_var, str(self.app.layout.root))
        if hasattr(self, "env_logs_dir_var"):
            self._set_if_changed(
                self.env_logs_dir_var, str(self.app.layout.root / "logs")
            )
        if not getattr(self.app, "detected_javas", []) and not self.app.busy:
            self.app.detect_java()

    def _open_folder_ensure(self, folder: Path, title: str) -> None:
        import os

        try:
            folder.mkdir(parents=True, exist_ok=True)
            os.startfile(str(folder))  # noqa: S606
        except OSError as exc:
            messagebox.showerror(f"打不开{title}", f"{folder}\n{exc}")

    def _open_logs_dir(self) -> None:
        self._open_folder_ensure(self.app.layout.root / "logs", "日志目录")

    def _open_config_dir(self) -> None:
        from gelauncher.config import config_dir

        self._open_folder_ensure(config_dir(), "配置目录")

    def _open_app_log(self) -> None:
        self.app.open_app_log_window()

    def _step_memory(self, delta: int) -> None:
        try:
            current = int(self.memory_var.get().strip() or self.app.config.max_memory_mb)
        except ValueError:
            current = self.app.config.max_memory_mb
        value = max(512, min(32768, current + delta))
        self.memory_var.set(str(value))

    def browse_java(self) -> None:
        path = filedialog.askopenfilename(
            title="选 java.exe", filetypes=[("java", "java.exe"), ("全部", "*.*")]
        )
        if not path:
            return
        self.java_var.set(path)
        self.app.add_java_path(path)
        self.refresh_java_choices()

    def detect_java(self) -> None:
        self.app.detect_java()

    def refresh_java_choices(self) -> None:
        self.java_combo.configure(values=[self.AUTO_JAVA, *self.app.java_choices()])
        runtimes = getattr(self.app, "detected_javas", [])
        if runtimes:
            self.java_list_var.set(
                # 用不换行空格，避免窗口变窄时把 "Java 8" 断成两行
                "\n".join(f"Java\u00a0{major}（{path}）" for major, path in runtimes)
            )
        else:
            self.java_list_var.set("还没有检测到 Java，启动游戏时会自动扫描")

    def _reset_defaults(self) -> None:
        from gelauncher.config import Config as ConfigClass
        from gelauncher.ui import theme
        from gelauncher.ui.confirm import ask_confirm

        if not ask_confirm(
            self,
            title="恢复默认设置",
            message=(
                "把「设置」里的默认值恢复成启动器初始状态？\n\n"
                "不影响账号、游戏目录，也不影响各实例自己的设置。"
            ),
            confirm_text="恢复",
        ):
            return
        defaults = ConfigClass()
        config = self.app.config
        prev_source = config.download_source
        prev_proxy = config.download_proxy
        for field in (
            "max_memory_mb",
            "java_path",
            "show_log_window",
            "download_source",
            "download_proxy",
            "download_threads",
            "download_split",
            "appearance",
            "width",
            "height",
            "jvm_args",
            "process_priority",
            "auto_check_update",
        ):
            setattr(config, field, getattr(defaults, field))
        config.save()
        if (
            config.download_source != prev_source
            and hasattr(self.app, "on_download_source_changed")
        ):
            self.app.on_download_source_changed()
        if (
            config.download_proxy != prev_proxy
            and hasattr(self.app, "on_download_proxy_changed")
        ):
            self.app.on_download_proxy_changed()
        theme.set_mode(config.appearance)
        self.on_show()
        self.app.set_status("默认设置已恢复")

    def _open_repo(self) -> None:
        import webbrowser

        url = "https://github.com/StudentBuilding-Studio/GeLauncher"
        try:
            webbrowser.open(url)
        except Exception as exc:  # noqa: BLE001
            messagebox.showerror("打不开浏览器", f"{url}\n{exc}")

    def _open_cnb_repo(self) -> None:
        import webbrowser

        url = "https://cnb.cool/studentbuilding-studio/GeLauncher"
        try:
            webbrowser.open(url)
        except Exception as exc:  # noqa: BLE001
            messagebox.showerror("打不开浏览器", f"{url}\n{exc}")

    def _check_update(self) -> None:
        check = getattr(self.app, "check_for_updates_async", None)
        if callable(check):
            check(manual=True)

    def set_update_status(self, text: str, *, checking: bool = False) -> None:
        self.update_status_var.set(text)
        button = getattr(self, "check_update_button", None)
        if button is not None:
            try:
                button.configure(
                    state="disabled" if checking else "normal",
                    text="检查中…" if checking else "检查更新",
                )
            except Exception:  # noqa: BLE001
                pass

    def _apply_appearance(self, _value=None) -> None:
        from gelauncher.ui import theme

        mode = self.appearance_labels.get(self.appearance_var.get(), "system")
        theme.set_mode(mode)
        self.app.config.appearance = mode
        self._schedule_save()

    def _schedule_save(self) -> None:
        if getattr(self, "_loading", False):
            return
        if self._save_job is not None:
            try:
                self.after_cancel(self._save_job)
            except tk.TclError:
                pass
        self._save_job = self.after(400, self.save)

    def save(self) -> None:
        """全局默认值：改了立刻存，没有保存按钮。"""
        self._save_job = None
        config = self.app.config
        text = self.memory_var.get().strip()
        if text:
            try:
                config.max_memory_mb = int(text)
            except ValueError:
                return  # 正在输入，先别存
        java_value = self.java_var.get().strip()
        if java_value == self.AUTO_JAVA:
            config.java_path = ""
        elif java_value or config.java_path:
            config.java_path = java_value
        config.show_log_window = bool(self.log_window_var.get())
        config.auto_check_update = bool(self.auto_check_update_var.get())
        config.download_split = bool(self.download_split_var.get())
        prev_source = config.download_source
        config.download_source = self.source_labels.get(self.source_var.get(), "auto")
        prev_proxy = config.download_proxy
        config.download_proxy = self.proxy_labels.get(
            self.download_proxy_var.get(), "auto"
        )
        from gelauncher.core.net import (
            DEFAULT_DOWNLOAD_THREADS,
            MAX_DOWNLOAD_THREADS,
            MIN_DOWNLOAD_THREADS,
        )

        raw_threads = self.download_threads_var.get().strip()
        try:
            threads = int(raw_threads.split("（", 1)[0])
        except (ValueError, AttributeError):
            threads = DEFAULT_DOWNLOAD_THREADS
        config.download_threads = max(
            MIN_DOWNLOAD_THREADS, min(MAX_DOWNLOAD_THREADS, threads)
        )
        config.appearance = self.appearance_labels.get(
            self.appearance_var.get(), config.appearance
        )
        try:
            width = int(self.default_width_var.get().strip())
            config.width = width if width > 0 else None
        except ValueError:
            config.width = None
        try:
            height = int(self.default_height_var.get().strip())
            config.height = height if height > 0 else None
        except ValueError:
            config.height = None
        config.jvm_args = self.default_jvm_var.get().strip()
        config.process_priority = self.priority_labels.get(
            self.default_priority_var.get(), "normal"
        )
        config.save()
        if (
            config.download_source != prev_source
            and hasattr(self.app, "on_download_source_changed")
        ):
            self.app.on_download_source_changed()
        if (
            config.download_proxy != prev_proxy
            and hasattr(self.app, "on_download_proxy_changed")
        ):
            self.app.on_download_proxy_changed()
