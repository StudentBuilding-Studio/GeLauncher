"""主窗口：左侧一级导航（版本 / 账号 / 设置）+ 内容区 + 状态栏。

相比上一版的变化（按用户要求）：
- 版本列表单击进入二级页，二级页里放该版本自己的设置（参考 HMCL）；
- 主窗口不再有常驻日志区，改成"每个游戏进程一个独立日志窗口"，
  是否自动打开由该版本的设置决定；
- 玩家名从版本设置里挪走，单独做成"账号"页统一管理。
"""

from __future__ import annotations

import queue
import re
import threading
import time
import tkinter as tk
import tkinter.font as tkfont
import traceback
from datetime import datetime
from pathlib import Path
from tkinter import messagebox, ttk

from gelauncher import __version__
from gelauncher.config import (
    Config,
    app_log_path,
    app_logs_dir,
    config_dir,
    meta_cache_dir,
    updates_dir,
)
from gelauncher.core.app_log import AppLogger
from gelauncher.core import microsoft, net, updater
from gelauncher.core.command import Account
from gelauncher.core.install_loader import (  # noqa: F401  （install_forge 仍被旧代码引用）
    LOADER_ORDER,
    LoaderSupportCache,
    install_forge,
)
from gelauncher.core.install_vanilla import install_version
from gelauncher.core.java import installed_javas
from gelauncher.core.launch import (
    LaunchOptions,
    is_expected_legacy_exit,
    prepare,
    redact_command,
    run,
)
from gelauncher.core.layout import GameLayout
from gelauncher.ui.log_window import LogWindow
from gelauncher.ui.pages import AccountsPage, SettingsPage, VersionsPage
from gelauncher.ui import icons, single_instance
from gelauncher.ui.update_dialog import UpdateDialog

NAV_ITEMS = (
    ("versions", "版本"),
    ("accounts", "账号"),
    ("settings", "设置"),
)


class LauncherApp:
    def __init__(self, root: tk.Tk, config: Config) -> None:
        self.root = root
        self.config = config
        net.set_proxy_mode(config.download_proxy)
        # 保证当前目录一定在"目录列表"里（第一次用 --game-dir 或配置里缺它时）
        self.config.add_game_dir(str(config.game_dir_path()))
        self.layout = GameLayout(config.game_dir_path())
        self.messages: queue.Queue[tuple] = queue.Queue()
        self.app_logger = AppLogger(app_log_path())
        self.app_log_window: LogWindow | None = None
        _exe_path, _run_mode = updater.current_executable()
        self.log_app(
            f"启动 Ge 启动器 {__version__}：运行形态={_run_mode}，"
            f"程序路径={_exe_path or '源码'}，配置目录={config_dir()}，"
            f"游戏目录={self.layout.root}，下载源={config.download_source}，"
            f"代理={config.download_proxy}，"
            f"并发={config.download_threads}，"
            f"分片={'开' if config.download_split else '关'}，"
            f"外观={config.appearance}"
        )
        self.loader_support = LoaderSupportCache()
        self.busy = False
        self.processes: dict[str, object] = {}
        self.log_windows: dict[str, LogWindow] = {}
        self.task_token = None
        self.task_window: LogWindow | None = None
        self.crash_log = self.layout.root / "logs" / "gelauncher-ui-crash.log"
        self.nav_buttons: dict[str, object] = {}
        self._nav_icons: dict[str, tuple] = {}
        self._update_checking = False
        self._update_dialog = None

        self.status_var = tk.StringVar(value="")
        self._transition_job = None
        self._transition_pump_job = None
        self._transition_hide_job = None
        self._needs_reveal_refresh = False
        self.root.report_callback_exception = self._on_callback_exception
        self.root.bind("<Map>", self._on_root_map, add="+")
        from gelauncher.ui import theme
        from gelauncher.ui.dpi import apply_tk_scaling, system_dpi

        theme.register_root(self.root)
        theme.set_initial(config.appearance)
        if theme.is_ctk(self.root):
            self.scale = system_dpi() / 96.0
        else:
            self.scale = apply_tk_scaling(self.root)

        self._setup_fonts()
        self._setup_style()
        self._build()
        self._restore_geometry()
        self.show_page("versions", animate=False)
        self.root.after(300, self._preload)
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)
        self.root.after(80, self._poll)
        if not getattr(self, "_updates_disabled", False):
            self.root.after(1500, self._cleanup_updates_async)
            if self.config.auto_check_update:
                self.root.after(
                    2500, lambda: self.check_for_updates_async(manual=False)
                )

    # ---------------------------------------------------------------- 外观

    def _setup_fonts(self) -> None:
        for name in ("TkDefaultFont", "TkTextFont", "TkMenuFont"):
            try:
                tkfont.nametofont(name).configure(size=10, family="Microsoft YaHei UI")
            except tk.TclError:
                pass
        try:
            tkfont.nametofont("TkFixedFont").configure(size=9)
        except tk.TclError:
            pass

    def _setup_style(self) -> None:
        # 界面已全部换成 CustomTkinter，不再需要 ttk 样式
        return

    # ---------------------------------------------------------------- 布局

    def _build(self) -> None:
        self.root.title(f"Ge 启动器 {__version__}")
        self.root.columnconfigure(1, weight=1)
        self.root.rowconfigure(1, weight=1)
        self.root.rowconfigure(0, weight=0)

        from gelauncher.ui import theme

        scale = getattr(self, "scale", 1.0)
        if theme.is_ctk(self.root):
            try:
                self.root.configure(fg_color=theme.BG)
            except Exception:  # noqa: BLE001
                pass
            self.root.minsize(920, 560)
        else:
            self.root.minsize(int(920 * scale), int(560 * scale))
        import customtkinter as ctk

        from gelauncher.ui.titlebar import TitleBar
        from gelauncher.ui.winframe import hide_native_titlebar

        self.titlebar = TitleBar(
            self.root, title=f"Ge 启动器 {__version__}", on_close=self._on_close
        )
        self.titlebar.grid(row=0, column=0, columnspan=2, sticky="ew")
        # 去掉系统标题栏（保留窗口边框，仍可缩放/贴边分屏）
        self.root.after(30, lambda: hide_native_titlebar(self.root))

        sidebar = ctk.CTkFrame(
            self.root, corner_radius=0, width=150, fg_color=theme.SIDEBAR
        )
        sidebar.grid(row=1, column=0, sticky="ns")
        sidebar.grid_propagate(False)
        sidebar.columnconfigure(0, weight=1)
        for key, _label in NAV_ITEMS:
            normal_img = icons.nav_ctk_image(
                self.root,
                key,
                size=18,
                light_color=theme.TEXT[0],
                dark_color=theme.TEXT[1],
            )
            active_img = icons.nav_ctk_image(
                self.root,
                key,
                size=18,
                light_color="#ffffff",
                dark_color="#ffffff",
            )
            self._nav_icons[key] = (normal_img, active_img)
        from gelauncher.ui.widgets import NavList

        self._sidebar_nav = NavList(
            sidebar,
            NAV_ITEMS,
            self.show_page,
            bg_token=theme.SIDEBAR,
            item_height=36,
            item_gap=4,
            pad_x=8,
            pad_y=4,
            radius=8,
            icons=self._nav_icons,
        )
        self._sidebar_nav.grid(row=0, column=0, sticky="ew", pady=(0, 0))
        self.nav_buttons = self._sidebar_nav.handles
        sidebar.rowconfigure(1, weight=1)
        self.status_label = ctk.CTkLabel(
            sidebar,
            textvariable=self.status_var,
            text_color=theme.MUTED,
            wraplength=130,
            justify="left",
            anchor="sw",
            font=ctk.CTkFont(family="Microsoft YaHei UI", size=12),
        )
        self.status_label.grid(
            row=2, column=0, sticky="ew", padx=10, pady=(0, 10)
        )
        self.content = ctk.CTkFrame(self.root, corner_radius=0, fg_color=theme.BG)

        self.content.grid(row=1, column=1, sticky="nsew")
        self.content.columnconfigure(0, weight=1)
        self.content.rowconfigure(0, weight=1)

        self.pages = {
            "versions": VersionsPage(self.content, self),
            "accounts": AccountsPage(self.content, self),
            "settings": SettingsPage(self.content, self),
        }
        # 全部预排在同一个网格格子里，切页直接 tkraise() + WM_SETREDRAW，不再反复 grid_remove/grid 拆装 HWND
        for page in self.pages.values():
            page.grid(row=0, column=0, sticky="nsew", padx=10, pady=10)

        from gelauncher.ui.widgets import LoadingOverlay

        self._overlay = LoadingOverlay(self.content, text="加载中…")
        self.current_page = ""
        self._launching = False
        self._selected_java: Path | None = None

    def _preload(self) -> None:
        """启动后预热首次点击会用到的东西：Java 探测、jar 内嵌版本号、实例 JSON。"""
        import threading

        paths = list(self.java_choices())
        layout = self.layout

        def work() -> None:
            from gelauncher.core.java import installed_javas, probe_java_cached

            for path in paths:
                try:
                    probe_java_cached(path)
                except Exception:  # noqa: BLE001
                    pass
            try:
                # 顺手扫一遍本机 Java，把探测缓存预热；点启动时的同步检测就能瞬间完成
                installed_javas()
            except Exception:  # noqa: BLE001
                pass
            try:
                versions = list(layout.installed_versions())
            except OSError:
                return
            for version_id in versions:
                try:
                    layout.load_json(version_id)
                    layout.actual_version(version_id)  # 读 jar 里的 version.json（带缓存）
                except Exception:  # noqa: BLE001
                    pass

        threading.Thread(target=work, daemon=True).start()
        self.preload_loader_support()
        self.preload_vanilla_manifest()

    def preload_vanilla_manifest(self) -> None:
        """后台预热原版版本列表的磁盘缓存，失败静默。"""
        def work() -> None:
            try:
                from gelauncher.core.install_vanilla import fetch_manifest

                fetch_manifest(self.make_meta_fetcher(), ttl=600, allow_stale=True)
            except Exception as exc:  # noqa: BLE001 - 预热失败不影响启动
                self.log_app(
                    f"预热原版版本列表失败：{exc}", level="WARN", scope="meta"
                )

        threading.Thread(target=work, daemon=True).start()

    def preload_loader_support(self) -> None:
        """后台预热加载器兼容版本目录（不阻塞界面启动）。"""
        try:
            source_mode = str(self.config.download_source or "auto")
            fetcher = self.make_meta_fetcher()
        except Exception as exc:  # noqa: BLE001
            self.log_app(
                f"预热加载器兼容列表失败：{exc}", level="WARN", scope="loader"
            )
            return

        def work() -> None:
            try:
                self.loader_support.preload(source_mode, fetcher)
            except Exception as exc:  # noqa: BLE001 - 后台预热绝不能让界面崩
                self.log_app(
                    f"预热加载器兼容列表失败：{exc}", level="WARN", scope="loader"
                )
            finally:
                try:
                    self.messages.put(("loader_support_updated", source_mode))
                except Exception:  # noqa: BLE001
                    pass

        threading.Thread(target=work, daemon=True).start()

    # ---------------------------------------------------------------- 自动更新

    def _cleanup_updates_async(self) -> None:
        """后台清理上次更新残留（旧备份、.part、旧 Nuitka 缓存目录）。"""
        import threading

        def work() -> None:
            try:
                exe, _mode = updater.current_executable()
                removed = updater.cleanup_after_update(
                    exe, updates_dir(), __version__
                )
                if removed:
                    summary = "、".join(Path(path).name for path in removed)
                    self.log_app(
                        f"已清理更新残留 {len(removed)} 项：{summary}",
                        level="INFO",
                        scope="update",
                    )
            except Exception as exc:  # noqa: BLE001
                self.log_app(
                    f"清理更新残留失败：{exc}", level="WARN", scope="update"
                )

        threading.Thread(target=work, daemon=True).start()

    def check_for_updates_async(self, *, manual: bool = False) -> None:
        """检查启动器更新；结果通过 messages 队列回到 UI 线程。"""
        if self._update_checking:
            if manual:
                self.set_status("正在检查更新，请稍候…")
            return
        self._update_checking = True
        settings_page = self.pages.get("settings")
        if settings_page is not None and hasattr(settings_page, "set_update_status"):
            settings_page.set_update_status("正在检查更新…", checking=True)
        prefer_official = self.config.download_source == "official"

        def work() -> None:
            info = None
            errors: list[str] = []
            err_msg = ""
            try:
                info, errors = updater.check_for_update(
                    __version__, prefer_official=prefer_official
                )
            except Exception as exc:  # noqa: BLE001
                err_msg = str(exc) or exc.__class__.__name__
            try:
                self.messages.put(
                    ("update_check_result", manual, info, errors, err_msg)
                )
            except Exception:  # noqa: BLE001
                pass

        import threading

        threading.Thread(target=work, daemon=True).start()

    def open_update_dialog(self, info):
        existing = self._update_dialog
        if existing is not None:
            try:
                if existing.winfo_exists():
                    existing.deiconify()
                    existing.lift()
                    return existing
            except Exception:  # noqa: BLE001
                pass
            self._update_dialog = None

        dialog = UpdateDialog(self.root, self, info)
        self._update_dialog = dialog

        def _forget(event=None) -> None:
            if event is not None and getattr(event, "widget", None) is not dialog:
                return
            if self._update_dialog is dialog:
                self._update_dialog = None

        try:
            dialog.bind("<Destroy>", _forget, add="+")
        except Exception:  # noqa: BLE001
            pass
        return dialog

    def apply_downloaded_update(
        self, downloaded_exe: Path, target_exe: Path, info
    ) -> bool:
        """提交已下载的更新包并退出当前启动器（不终止游戏进程）。"""
        import os

        from gelauncher.ui.confirm import ask_confirm

        if any(process.poll() is None for process in self.processes.values()):
            if not ask_confirm(
                self.root,
                title="游戏正在运行",
                message=(
                    "当前有游戏正在运行，更新只会重启启动器，不会强制关闭游戏。\n\n"
                    "确定现在重启并应用更新吗？"
                ),
                confirm_text="立即更新",
            ):
                return False

        needs_uac = not updater.is_dir_writable(Path(target_exe).parent)
        if needs_uac:
            if not ask_confirm(
                self.root,
                title="需要管理员权限",
                message=(
                    f"启动器所在目录需要管理员权限才能写入：\n{Path(target_exe).parent}\n\n"
                    "接下来将弹出 Windows 管理员授权（UAC）提示，是否继续？"
                ),
                confirm_text="继续",
            ):
                return False

        self.config.window_geometry = self.root.geometry()
        self.config.save()
        single_instance.release()
        try:
            updater.launch_update_helper(
                Path(downloaded_exe),
                Path(target_exe),
                old_pid=os.getpid(),
                new_version=info.version,
                old_version=__version__,
                elevate=needs_uac,
            )
        except updater.UpdateCancelledError:
            single_instance.acquire()
            self.log_app("已取消管理员授权", level="WARN", scope="update")
            self.set_status("已取消管理员授权")
            return False
        except Exception as exc:  # noqa: BLE001
            single_instance.acquire()
            self.log_app(
                f"应用更新失败：{exc}", level="ERROR", scope="update"
            )
            messagebox.showerror("应用更新失败", str(exc))
            return False

        self.log_app("正在退出以应用更新…", level="INFO", scope="update")
        for window in list(self.log_windows.values()):
            try:
                window.destroy()
            except tk.TclError:
                pass
        self.log_windows.clear()
        if self.app_log_window is not None:
            try:
                self.app_log_window.destroy()
            except tk.TclError:
                pass
            self.app_log_window = None
        try:
            self.app_logger.close()
        except Exception:  # noqa: BLE001
            pass
        try:
            self.root.destroy()
        except tk.TclError:
            pass
        return True

    def check_loader_support_async(
        self,
        version_id: str,
        mc_version: str,
        *,
        kinds=None,
        force_refresh: bool = False,
        request_id: int = 0,
    ) -> None:
        """并发检测各加载器是否支持该 MC 版本，结果通过 messages 回到 UI。"""
        target_kinds = tuple(kinds) if kinds is not None else LOADER_ORDER
        try:
            source_mode = str(self.config.download_source or "auto")
            fetcher = self.make_meta_fetcher()
        except Exception:  # noqa: BLE001
            return

        for loader_kind in target_kinds:

            def work(kind: str = loader_kind) -> None:
                from gelauncher.core.install_loader import LoaderSupportResult

                try:
                    result = self.loader_support.check(
                        source_mode,
                        fetcher,
                        kind,
                        mc_version,
                        force_refresh=force_refresh,
                    )
                except Exception as exc:  # noqa: BLE001
                    result = LoaderSupportResult(
                        kind, mc_version, "unknown", error=str(exc)
                    )
                try:
                    status = getattr(result, "status", "")
                    if status in ("unknown", "error") or getattr(result, "stale", False):
                        detail = getattr(result, "error", "") or status
                        self.log_app(
                            f"加载器兼容检测异常：{kind} / MC {mc_version}（{detail}）",
                            level="WARN",
                            scope="loader",
                        )
                except Exception:  # noqa: BLE001
                    pass
                try:
                    self.messages.put(
                        (
                            "loader_support",
                            version_id,
                            mc_version,
                            kind,
                            result,
                            request_id,
                            force_refresh,
                        )
                    )
                except Exception:  # noqa: BLE001
                    pass

            threading.Thread(target=work, daemon=True).start()

    def on_download_source_changed(self) -> None:
        """下载源切换后清空兼容列表内存缓存并重新预热。"""
        self.log_app(
            f"下载源已切换：{self.config.download_source}", scope="net"
        )
        self.loader_support.invalidate()
        self.preload_loader_support()
        versions_page = self.pages.get("versions")
        if versions_page is not None and getattr(versions_page, "current", None):
            versions_page._start_loader_support_check(force_refresh=False)

    def on_download_proxy_changed(self) -> None:
        net.set_proxy_mode(self.config.download_proxy)
        self.log_app(f"下载代理已切换：{self.config.download_proxy}", scope="net")

    def _restore_geometry(self) -> None:
        """默认窗口大小按屏幕逻辑分辨率算；CTk 的 geometry/minsize 会自动乘缩放。"""
        from gelauncher.ui import theme

        geometry = self.config.window_geometry or ""
        scale = getattr(self, "scale", 1.0)
        ctk_root = theme.is_ctk(self.root)
        screen_w = self.root.winfo_screenwidth()
        screen_h = self.root.winfo_screenheight()
        # CTk 的 geometry() 接受逻辑像素；普通 Tk 是物理像素
        view_w = screen_w / scale if ctk_root else screen_w
        view_h = screen_h / scale if ctk_root else screen_h
        default_w = min(max(int(view_w * 0.72), 900), 1280)
        default_h = min(max(int(view_h * 0.78), 600), 820)

        def _apply(width: int, height: int) -> None:
            if ctk_root:
                self.root.geometry(f"{width}x{height}")
            else:
                self.root.geometry(f"{int(width * scale)}x{int(height * scale)}")

        if geometry:
            import re

            match = re.match(r"(\d+)x(\d+)", geometry)
            fits = True
            if match:
                saved_w, saved_h = int(match.group(1)), int(match.group(2))
                fits = saved_w <= view_w and saved_h <= view_h - 40
            if fits:
                try:
                    self.root.geometry(geometry)
                    return
                except tk.TclError:
                    pass
        _apply(default_w, default_h)

    # ---------------------------------------------------------------- 导航

    def transition(self, work, *, text: str = "", target=None) -> None:
        """用 Win32 WM_SETREDRAW 冻结窗口重绘，完成布局与数据刷新后一次性同步刷新，消除逐块黑框闪烁。"""
        from gelauncher.ui.winframe import freeze_redraw, unfreeze_redraw

        try:
            minimized = self.root.state() == "iconic"
        except tk.TclError:
            minimized = False
        try:
            visible = bool(self.root.winfo_viewable())
        except tk.TclError:
            visible = False
        if minimized or not visible:
            work()
            self._needs_reveal_refresh = True
            return

        if target is not None:
            hwnd = freeze_redraw(target, child=True)
        else:
            hwnd = freeze_redraw(self.root)
        try:
            work()
            self._flush_page_lists(self.pages.get(self.current_page))
            self.root.update_idletasks()
        finally:
            unfreeze_redraw(hwnd, root=self.root)

    @staticmethod
    def _flush_page_lists(page) -> None:
        if page is None:
            return
        flush = getattr(page, "flush_lists", None)
        if callable(flush):
            try:
                flush()
                return
            except Exception:  # noqa: BLE001
                pass
        try:
            from gelauncher.ui.instance_list import InstanceList

            stack = [page]
            while stack:
                widget = stack.pop()
                if isinstance(widget, InstanceList):
                    try:
                        widget.flush_redraw()
                    except Exception:  # noqa: BLE001
                        pass
                    continue
                try:
                    stack.extend(widget.winfo_children())
                except Exception:  # noqa: BLE001
                    pass
        except Exception:  # noqa: BLE001
            pass

    def _on_root_map(self, event=None) -> None:
        if event is not None and getattr(event, "widget", None) is not self.root:
            return
        if not self._needs_reveal_refresh:
            return
        self._needs_reveal_refresh = False
        for page in self.pages.values():
            self._flush_page_lists(page)
        try:
            self.root.update_idletasks()
        except tk.TclError:
            pass
        try:
            from gelauncher.ui.winframe import hide_native_titlebar

            hide_native_titlebar(self.root)
        except Exception:  # noqa: BLE001
            pass

    def show_page(self, name: str, *, animate: bool = True) -> None:
        if name not in self.pages:
            return
        self._sidebar_nav.set_active(name)

        def _apply() -> None:
            target = self.pages[name]
            target.on_show()
            target.tkraise()
            self.current_page = name

        if animate and self.current_page and self.current_page != name:
            self.transition(_apply, text="切换页面…", target=self.content)
        else:
            _apply()

    def page(self, name: str):
        return self.pages[name]

    # ---------------------------------------------------------------- 状态 / 通知

    def set_status(self, text: str) -> None:
        self.status_var.set(text)

    def notify(self, text: str) -> None:
        """没有常驻日志区了：提示统一进状态栏 + 已打开的日志窗口。"""
        self.set_status(text)
        self.log_app(text, level="LAUNCHER")
        for window in self.log_windows.values():
            try:
                window.append(f"[LAUNCHER] {text}")
            except tk.TclError:
                pass

    def log_app(
        self, message: str, *, level: str = "LAUNCHER", scope: str = ""
    ) -> None:
        entries = self.app_logger.log(message, level=level, scope=scope)
        for seq, line in entries:
            try:
                self.messages.put(("app_log", seq, line))
            except Exception:  # noqa: BLE001
                pass

    def instance_key(self, version_id: str, root=None) -> str:
        """运行状态/日志窗口的键：完整游戏目录 + 实例名（同名实例不同目录互不影响）。"""
        import os

        base = Path(root) if root is not None else self.layout.root
        try:
            base = base.resolve()
        except OSError:
            pass
        return f"{os.path.normcase(str(base))}|{version_id}"

    def log_line(self, target: str, text: str) -> None:
        key = target if "|" in target else self.instance_key(target)
        window = self.log_windows.get(key)
        if window is not None:
            try:
                window.append(text)
            except tk.TclError:
                self.log_windows.pop(key, None)

    # ---------------------------------------------------------------- 日志窗口

    def open_log_window(
        self, version_id: str, *, task: bool = False, on_cancel=None
    ) -> LogWindow:
        key = self.instance_key(version_id)
        existing = self.log_windows.get(key)
        if existing is not None and not task:
            try:
                existing.deiconify()
                existing.lift()
                return existing
            except tk.TclError:
                self.log_windows.pop(key, None)
        if existing is not None and task:
            # 安装/导入要用带取消按钮的窗口，旧日志窗口先关掉
            self.log_windows.pop(key, None)
            try:
                existing.destroy()
            except tk.TclError:
                pass
        window = LogWindow(
            self.root,
            version_id,
            # 游戏日志由 launch.run 的轮转写入器负责；任务窗口没有 run，才自己落盘
            log_path=(
                self.layout.root / "logs" / f"gelauncher-{version_id}.log"
                if task
                else None
            ),
            log_dir=self.layout.root / "logs",
            task=task,
            on_cancel=on_cancel,
        )
        window.instance_key = key

        def forget() -> None:
            if task and callable(on_cancel):
                try:
                    on_cancel()
                except Exception:  # noqa: BLE001
                    pass
            self.log_windows.pop(key, None)
            window.destroy()

        window.protocol("WM_DELETE_WINDOW", forget)
        self.log_windows[key] = window
        return window

    def open_app_log_window(self) -> LogWindow:
        existing = self.app_log_window
        if existing is not None:
            try:
                if existing.winfo_exists():
                    existing.deiconify()
                    existing.lift()
                    return existing
            except tk.TclError:
                pass
            self.app_log_window = None
        def _on_clear() -> None:
            self.app_logger.clear_buffer()
            window._last_app_log_seq = self.app_logger.latest_seq()

        window = LogWindow(
            self.root,
            "gelauncher",
            log_path=None,
            log_dir=app_logs_dir(),
            title="启动器日志 - Ge 启动器",
            initial_status=f"日志文件：{self.app_logger.log_path}",
            save_prefix="gelauncher",
            on_clear=_on_clear,
        )
        last_seq, snap = self.app_logger.snapshot_with_seq()
        window.load_lines([line for _, line in snap])
        window._last_app_log_seq = last_seq

        def forget() -> None:
            if self.app_log_window is window:
                self.app_log_window = None
            window.destroy()

        window.protocol("WM_DELETE_WINDOW", forget)
        self.app_log_window = window
        return window


    # ---------------------------------------------------------------- 任务窗口

    def begin_task(self, instance: str) -> tuple:
        """开一个带"取消"按钮的安装/导入窗口，返回 (cancel_token, window)。"""
        from gelauncher.core.cancel import CancelToken

        token = CancelToken()
        window = self.open_log_window(instance, task=True, on_cancel=token.cancel)
        self.task_token = token
        self.task_window = window
        return token, window

    def finish_task(self, level: str, message: str) -> None:
        """任务收尾：关掉安装窗口，弹结果框。level = ok / cancelled / error。"""
        label = {"ok": "完成", "warning": "警告", "cancelled": "取消"}.get(
            level, "失败"
        )
        log_level = {"warning": "WARN", "error": "ERROR"}.get(level, "LAUNCHER")
        summary = " ".join(str(message).splitlines())
        self.log_app(
            f"任务{label}：{summary}", level=log_level, scope="task"
        )
        window = self.task_window
        self.task_window = None
        self.task_token = None
        key = getattr(window, "instance_key", None)
        if key:
            self.log_windows.pop(key, None)
        if window is not None:
            try:
                if window.winfo_exists():
                    window.destroy()
            except tk.TclError:
                pass
        if level == "ok":
            messagebox.showinfo("完成", message)
        elif level == "warning":
            messagebox.showwarning("导入不完整", message)
        elif level == "cancelled":
            messagebox.showinfo("已取消", message)
        else:
            messagebox.showerror("失败", message)

    def cleanup_partial(self, instance: str, before_versions: set[str], created: bool) -> None:
        """取消/失败时清掉这次新建的实例目录和 installer 生成的临时版本目录。"""
        import shutil

        versions_root = self.layout.versions_dir.resolve()
        targets: list[Path] = []
        if created:
            targets.append(self.layout.version_dir(instance))
        for name in set(self.layout.installed_versions()) - before_versions:
            if name != instance:
                targets.append(self.layout.version_dir(name))
        for target in targets:
            try:
                resolved = target.resolve()
                if resolved.parent != versions_root or not resolved.is_dir():
                    continue
                try:
                    shutil.rmtree(resolved)
                except (OSError, RuntimeError) as exc:
                    self.log_line(
                        instance,
                        f"[WARN] 清理残留目录失败（{resolved.name}）：{exc}",
                    )
                    continue
                self.log_line(instance, f"[LAUNCHER] 已清理残留目录：{resolved.name}")
            except (OSError, RuntimeError):
                pass

    # ---------------------------------------------------------------- 游戏进程

    def is_running(self, version_id: str) -> bool:
        process = self.processes.get(self.instance_key(version_id))
        return bool(process is not None and process.poll() is None)

    # ---------------------------------------------------------------- Java 自动安装

    def _find_compatible_java(self, required: int):
        """先查启动时缓存列表，缺兼容版本时才重扫一次本机 Java。"""
        from gelauncher.core.java import choose_java

        runtime, satisfied = choose_java(
            required, self.java_choices(), preferred=self.config.java_path
        )
        if satisfied and runtime is not None and runtime.path.is_file():
            return runtime
        self.set_status("正在检测本机 Java…")
        try:
            self.root.update_idletasks()
        except tk.TclError:
            pass
        self.scan_installed_javas()
        runtime, satisfied = choose_java(
            required, self.java_choices(), preferred=self.config.java_path
        )
        if satisfied and runtime is not None and runtime.path.is_file():
            return runtime
        return None

    def _ensure_java_for_launch(self, version_id: str) -> bool:
        """检查版本要求的 Java；缺了就提示自动下载。返回 False 表示先别启动。"""
        self._selected_java = None
        from gelauncher.core.inherit import InheritError, resolve
        from gelauncher.core.java import (
            evaluate_java_compatibility,
            probe_java,
            probe_java_cached,
        )
        from gelauncher.core.models import VersionJsonError
        from gelauncher.ui.confirm import ask_confirm

        try:
            try:
                version = resolve(self.layout, version_id)
            except InheritError:
                version = self.layout.load_json(version_id)
        except VersionJsonError:
            return True
        required = version.required_java_version()
        if not required:
            return True

        settings = self.config.instance(version_id, root=self.layout.root)
        manual = str(settings.get("java_path") or "").strip()
        if manual:
            runtime = probe_java_cached(manual) or probe_java(manual)
            if runtime is not None:
                compat = evaluate_java_compatibility(version, runtime.major)
                if compat in ("ok", "soft_warn"):
                    self._selected_java = Path(manual)
                    return True
                if required <= 8:
                    reason = (
                        f"手动指定的 Java {runtime.major} 与该版本不兼容（需要 Java 8）"
                    )
                else:
                    reason = (
                        f"手动指定的 Java {runtime.major} 低于要求的 Java {required}"
                    )
                fallback = self._find_compatible_java(required)
                if fallback is not None:
                    if ask_confirm(
                        self.root,
                        title="Java 版本不兼容",
                        message=(
                            f"{reason}。\n\n本机已检测到可用的 Java {fallback.major}：\n"
                            f"{fallback.path}\n\n是否改用本机 Java {fallback.major} 启动？"
                        ),
                        confirm_text=f"改用 Java {fallback.major}",
                        cancel_text=f"仍用 Java {runtime.major}",
                    ):
                        self._selected_java = fallback.path
                    else:
                        self._selected_java = Path(manual)
                    return True
                if ask_confirm(
                    self.root,
                    title="Java 版本不兼容",
                    message=(
                        f"{reason}，且本机未检测到 Java {required}。\n\n"
                        f"是否自动下载安装 Temurin JDK {required}？（约 190 MB）"
                    ),
                    confirm_text=f"下载 Java {required}",
                    cancel_text=f"仍用 Java {runtime.major}",
                ):
                    return self._start_java_install(required)
                self._selected_java = Path(manual)
                return True

            # 手动路径跑不起来
            fallback = self._find_compatible_java(required)
            if fallback is not None:
                if ask_confirm(
                    self.root,
                    title="Java 版本不兼容",
                    message=(
                        f"手动指定的 Java 无法运行：{manual}\n\n"
                        f"本机已检测到可用的 Java {fallback.major}：\n"
                        f"{fallback.path}\n\n是否改用本机 Java {fallback.major} 启动？"
                    ),
                    confirm_text=f"改用 Java {fallback.major}",
                    cancel_text="取消",
                ):
                    self._selected_java = fallback.path
                    return True
                return False
            if ask_confirm(
                self.root,
                title="Java 版本不兼容",
                message=(
                    f"手动指定的 Java 无法运行：{manual}\n\n"
                    f"本机未检测到可用的 Java {required}。\n\n"
                    f"是否自动下载安装 Temurin JDK {required}？（约 190 MB）"
                ),
                confirm_text=f"下载 Java {required}",
                cancel_text="取消",
            ):
                return self._start_java_install(required)
            return False

        # 自动选择：缓存优先，缺时才重扫
        found = self._find_compatible_java(required)
        if found is not None:
            self._selected_java = found.path
            return True
        detected = []
        for item in self.java_choices():
            probed = probe_java_cached(item)
            if probed is not None:
                detected.append(f"Java {probed.major}")
        have = "、".join(sorted(set(detected))) or "无"
        if required <= 8 and not version.allows_newer_java_soft():
            have = f"{have}（这个版本需要 Java 8，更高版本不兼容）"
        if ask_confirm(
            self.root,
            title="缺少 Java",
            message=(
                f"「{version_id}」需要 Java {required}，本机检测到：{have}。\n\n"
                f"是否自动下载安装 Temurin JDK {required}？（约 190 MB）"
            ),
            confirm_text=f"下载 Java {required}",
            cancel_text="仍尝试启动",
        ):
            return self._start_java_install(required)
        return True

    def ensure_java(self, version_id: str) -> bool:
        return self._ensure_java_for_launch(version_id)

    def _start_java_install(self, required: int) -> bool:
        """下载 Java（带取消按钮），装完提示用户重新启动。返回 False（先别启动游戏）。"""
        from gelauncher.core.java_install import install_java

        instance = f"Java {required}"
        token, window = self.begin_task(instance)
        window.start_session(f"安装 Temurin JDK {required}")
        from gelauncher.config import managed_java_dir

        window.append(f"[LAUNCHER] 安装位置：{managed_java_dir()}")
        window.set_status(f"下载 Java {required}…")
        fetcher = self.make_fetcher()

        def progress(stage: str, message: str) -> None:
            if stage == "java" and message.startswith("下载 Java"):
                # 进度只更新标题栏状态，避免每 1% 刷一行日志
                self.messages.put(("log_status", instance, message))
                return
            self.messages.put(("log", instance, f"[{stage}] {message}"))

        def work() -> None:
            from gelauncher.core.cancel import Cancelled

            try:
                runtime = install_java(
                    managed_java_dir(),
                    required,
                    fetcher=fetcher,
                    progress=progress,
                    cancel=token,
                )
                self.config.add_java_path(str(runtime.path))
                self.config.save()
                self.messages.put(
                    ("log", instance, f"[LAUNCHER] Java {runtime.major} 已加入候选：{runtime.path}")
                )
                self.messages.put(("refresh_java", None))
                self.messages.put(
                    ("task_done", ("ok", f"Java {runtime.major} 已安装，现在可以启动了"))
                )
            except Cancelled:
                self.messages.put(("log", instance, "[LAUNCHER] 已取消"))
                self.messages.put(("task_done", ("cancelled", f"已取消安装 Java {required}")))
            except Exception as exc:  # noqa: BLE001
                self.messages.put(("log", instance, f"[ERROR] Java 安装失败：{exc}"))
                self.messages.put(("task_done", ("error", f"Java {required} 安装失败：{exc}")))
            finally:
                self.messages.put(("idle", None))

        self._start_job(work)
        return False

    def launch(self, version_id: str) -> None:
        # 防止连点：ensure_java 会同步扫描 Java，期间再点一次会重复启动
        if self._launching:
            return
        self._launching = True
        try:
            self._launch_impl(version_id)
        finally:
            self._launching = False

    def _launch_impl(self, version_id: str) -> None:
        if self.busy:
            messagebox.showinfo("等一下", "上一个任务还没结束")
            return
        if self.is_running(version_id):
            messagebox.showinfo("已经在跑了", f"{version_id} 已在运行")
            return
        if not self.ensure_java(version_id):
            return
        self.log_app(f"开始启动实例：{version_id}", scope="launch")

        settings = self.config.instance(version_id, root=self.layout.root)
        window = self.open_log_window(version_id) if settings.get("show_log_window", False) else None
        if window is not None:
            window.start_session(f"启动 {version_id}")
            window.set_status("准备启动…")

        def build_options(account) -> LaunchOptions:
            return LaunchOptions(
                layout=self.layout,
                version_id=version_id,
                account=account,
                java_path=(
                    Path(settings["java_path"])
                    if settings.get("java_path")
                    else self._selected_java
                ),
                max_memory_mb=int(settings["max_memory_mb"]),
                width=settings.get("width"),
                height=settings.get("height"),
                extra_jvm_args=self._split_jvm_args(settings),
            )

        key = self.instance_key(version_id)

        def work() -> None:
            log_path = self.layout.root / "logs" / f"gelauncher-{version_id}.log"
            try:
                self.messages.put(("log", key, f"[LAUNCHER] 账号：{self.config.selected_account}"))
                account = self.designated_account()
                plan = prepare(build_options(account))
                for warning in plan.warnings:
                    self.messages.put(("log", key, f"[WARN] {warning}"))
                self.messages.put(("log", key, f"[LAUNCHER] 日志文件：{log_path}"))
                started_at = time.monotonic()
                process = run(
                    plan,
                    log_path=log_path,
                    on_line=lambda line: self.messages.put(("log", key, line)),
                    wait=False,
                )
                self.processes[key] = process
                priority = str(settings.get("process_priority") or "normal")
                if priority != "normal":
                    from gelauncher.core.process_priority import apply_priority

                    apply_priority(process.pid, priority)
                    self.messages.put(("log", key, f"[LAUNCHER] 进程优先级：{priority}"))
                self.messages.put(("status", f"{version_id} 运行中（Java {plan.java.major}）"))
                self.messages.put(("running", key))
                if window is not None:
                    self.messages.put(("log_status", key, "游戏运行中…"))
            except Exception as exc:  # noqa: BLE001 - 启动失败要显示出来
                self.log_app(
                    f"启动实例失败：{version_id}：{str(exc).splitlines()[0] if str(exc).splitlines() else exc}",
                    level="ERROR",
                    scope="launch",
                )
                self.messages.put(("log", key, f"[ERROR] 启动失败：{exc}"))
                if window is not None:
                    self.messages.put(("log_status", key, "启动失败"))
                self.messages.put(("status", f"启动 {version_id} 失败"))
                self.messages.put(("error", f"启动失败：{exc}"))
                if window is None:
                    self.messages.put(
                        ("launch_failed", version_id, str(exc), str(log_path))
                    )
                self.messages.put(("stopped", key))
                return

            # 等待游戏退出放到另一个线程：游戏跑着的时候界面不能被 busy 锁住
            def waiter() -> None:
                code = process.wait()
                elapsed_s = time.monotonic() - started_at
                pump = getattr(process, "_log_pump", None)
                if pump is not None:
                    try:
                        pump.join(timeout=0.5)
                    except Exception:  # noqa: BLE001
                        pass
                expected_legacy = is_expected_legacy_exit(
                    plan, code, elapsed_s=elapsed_s, log_path=log_path
                )
                if code == 0 or expected_legacy:
                    if expected_legacy:
                        self.messages.put(
                            (
                                "log",
                                key,
                                f"[LAUNCHER] 游戏已退出（退出码 {code}，兼容层正常退出）",
                            )
                        )
                    else:
                        self.messages.put(
                            ("log", key, f"[LAUNCHER] 游戏已退出（退出码 {code}）")
                        )
                    self.messages.put(("log_status", key, "已退出"))
                    self.messages.put(("status", f"{version_id} 已退出"))
                    self.messages.put(("stopped", key))
                    if expected_legacy:
                        self.log_app(
                            f"实例按兼容层正常退出：{version_id}（退出码 {code}）",
                            level="INFO",
                            scope="launch",
                        )
                else:
                    self.messages.put(
                        ("log", key, f"[LAUNCHER] 游戏退出，退出码 {code}")
                    )
                    self.messages.put(
                        ("log_status", key, f"已退出（退出码 {code}）")
                    )
                    self.messages.put(
                        ("status", f"{version_id} 已退出（退出码 {code}）")
                    )
                    self.log_app(
                        f"实例异常退出：{version_id}（退出码 {code}）",
                        level="WARN",
                        scope="launch",
                    )
                    self.messages.put(("stopped", key))
                    self.messages.put(
                        ("launch_crashed", version_id, code, str(log_path))
                    )

            threading.Thread(target=waiter, daemon=True).start()

        self._start_job(work)

    def stop(self, target: str) -> None:
        key = target if "|" in target else self.instance_key(target)
        process = self.processes.get(key)
        if process is not None and process.poll() is None:
            process.terminate()
            name = key.split("|", 1)[-1]
            self.set_status(f"正在结束 {name}…")

    # ---------------------------------------------------------------- 安装 / 命令

    def base_mc_version(self, version_id: str) -> str:
        """实例对应的真实游戏版本（实例名可以和版本号不同）。"""
        return self.layout.actual_version(version_id)

    def _split_jvm_args(self, settings: dict) -> tuple[str, ...]:
        """把实例设置里的 JVM 参数字符串拆成 argv（引号不配对时按空格兜底）。"""
        import shlex

        text = str(settings.get("jvm_args") or "").strip()
        if not text:
            return ()
        try:
            return tuple(shlex.split(text))
        except ValueError:
            return tuple(text.split())

    def designated_account(self) -> Account:
        """本次启动用的账号（微软账号会自动刷新 token）。"""
        from gelauncher.core.accounts import resolve_account

        return resolve_account(self.config)

    def print_command(self, version_id: str) -> None:
        settings = self.config.instance(version_id, root=self.layout.root)
        try:
            account = self.designated_account()
        except Exception:  # noqa: BLE001 - 只是打印命令，别因为登录拦住
            account = Account.offline(self.config.selected_account or "Player")
        options = LaunchOptions(
            layout=self.layout,
            version_id=version_id,
            account=account,
            java_path=(
                Path(settings["java_path"])
                if settings.get("java_path")
                else self._selected_java
            ),
            max_memory_mb=int(settings["max_memory_mb"]),
            extra_jvm_args=self._split_jvm_args(settings),
            dry_run=True,
        )
        try:
            plan = prepare(options)
        except Exception as exc:  # noqa: BLE001
            messagebox.showerror("拼不出命令", str(exc))
            return
        window = self.open_log_window(version_id)
        window.start_session(f"启动 {version_id}")
        window.append("=" * 70)
        window.append(redact_command(plan.printable_command()))
        window.append("=" * 70)
        window.set_status("已打印启动命令")

    def make_fetcher(self):
        """按设置里的「下载源」造下载器（auto / official / mirror）。"""
        from gelauncher.core.net import Fetcher, sources_for

        return Fetcher(
            sources=sources_for(self.config.download_source),
            threads=self.config.download_threads,
            split_download=self.config.download_split,
            proxy_mode=self.config.download_proxy,
        )

    def make_meta_fetcher(self) -> Fetcher:
        """元数据走配置目录下的共享磁盘缓存，短超时、少重试。"""
        from gelauncher.core.net import Fetcher, sources_for

        return Fetcher(
            sources=sources_for(self.config.download_source),
            cache_dir=meta_cache_dir(),
            timeout=8.0,
            retries=1,
            proxy_mode=self.config.download_proxy,
        )

    def import_modpack(self, archive, info, instance: str, game_version: str) -> str | None:
        """导入整合包；返回错误文案（None 表示已经开装）。"""
        from gelauncher.core.install_vanilla import (
            InstallError,
            validate_instance_name,
        )

        try:
            instance = validate_instance_name(instance)
        except InstallError as exc:
            return str(exc)
        if not re.fullmatch(r"[0-9A-Za-z._+\-]+", str(game_version or "")):
            return f"整合包里的游戏版本不合法：{game_version!r}"
        if self.layout.instance_exists(instance) or self.layout.version_dir(instance).exists():
            return f"实例「{instance}」已经存在，换个名字"
        if self.busy:
            return "上一个任务还没结束，请等它完成后再导入"

        token, window = self.begin_task(instance)
        window.start_session(f"导入整合包 {info.name}")
        window.append(f"[LAUNCHER] 游戏目录：{self.layout.root}")
        window.append(f"[LAUNCHER] 来源：{archive}")
        window.append(f"[LAUNCHER] {info.summary()}")
        window.set_status("导入整合包…")
        fetcher = self.make_fetcher()
        before_versions = set(self.layout.installed_versions())

        def progress(stage: str, message: str) -> None:
            if stage == "files_status" or (
                stage == "java" and message.startswith("下载 Java")
            ):
                # 实时进度只更新日志窗口顶部状态栏，不写入日志正文和日志文件
                self.messages.put(("log_status", instance, message))
                return
            self.messages.put(("log", instance, f"[{stage}] {message}"))

        def work() -> None:
            from gelauncher.core import modpack
            from gelauncher.core.cancel import Cancelled

            try:
                report = modpack.install_modpack(
                    self.layout,
                    Path(archive),
                    instance_name=instance,
                    info=info,
                    game_version=game_version,
                    curse_api_key=modpack.effective_curse_api_key(self.config.curse_api_key),
                    fetcher=fetcher,
                    progress=progress,
                    cancel=token,
                )
                self.messages.put(
                    (
                        "log",
                        instance,
                        f"[LAUNCHER] 导入完成：下载 {report.downloads.downloaded} 个文件，"
                        f"已存在 {report.downloads.skipped} 个",
                    )
                )
                for note in info.notes:
                    self.messages.put(("log", instance, f"[LAUNCHER] {note}"))
                self.messages.put(("log_status", instance, "导入完成"))
                self.messages.put(("status", f"{instance} 导入完成"))
                self.messages.put(("refresh", report.instance))
                self.messages.put(("open_version", report.instance))
                if getattr(report, "complete", True):
                    self.messages.put(("task_done", ("ok", f"整合包「{instance}」导入完成")))
                else:
                    missing = getattr(report, "unresolved", 0) + len(report.downloads.failures)
                    self.messages.put(
                        (
                            "task_done",
                            (
                                "warning",
                                f"整合包「{instance}」导入完成，但有 {missing} 个文件没装上，"
                                "游戏可能起不来。\n\n详见日志窗口里的 [files]/[curse] 记录。",
                            ),
                        )
                    )
            except Cancelled:
                self.cleanup_partial(instance, before_versions, created=True)
                self.messages.put(("log", instance, "[LAUNCHER] 已取消，清理残留文件"))
                self.messages.put(("refresh", None))
                self.messages.put(
                    ("task_done", ("cancelled", f"已取消导入「{instance}」，本次产生的文件已清理"))
                )
            except Exception as exc:  # noqa: BLE001
                self.cleanup_partial(instance, before_versions, created=True)
                self.messages.put(("log", instance, f"[ERROR] 导入失败：{exc}"))
                self.messages.put(("refresh", None))
                self.messages.put(("task_done", ("error", f"导入「{instance}」失败：{exc}")))

        self._start_job(work)
        return None

    def install_loader(self, instance: str, kind: str, loader_version: str | None = None) -> None:
        from gelauncher.core.install_loader import LOADER_LABELS, loader_of

        if kind not in LOADER_LABELS:
            messagebox.showerror("未知加载器", f"不认识的加载器：{kind}")
            return
        if not self.layout.instance_exists(instance):
            messagebox.showerror(
                "没有这个实例", f"实例「{instance}」不存在，先用「安装原版…」建一个。"
            )
            return
        name = LOADER_LABELS[kind]
        current = loader_of(self.layout, instance)
        if current == kind:
            return
        if current is not None:
            messagebox.showwarning(
                "已经有加载器", f"{instance} 现在装的是 {LOADER_LABELS[current]}，先卸载它。"
            )
            return
        if self.busy:
            messagebox.showinfo("等一下", "上一个任务还没结束")
            return
        token, log_window = self.begin_task(instance)
        log_window.start_session(f"给 {instance} 安装 {name}")
        log_window.append(f"[LAUNCHER] 安装目标目录：{self.layout.root}")
        log_window.append(f"[LAUNCHER] 下载源：{self.config.download_source}")
        log_window.set_status(f"安装 {name}…")
        fetcher = self.make_fetcher()
        before_versions = set(self.layout.installed_versions())

        def progress(stage: str, message: str) -> None:
            if stage == "files_status" or (
                stage == "java" and message.startswith("下载 Java")
            ):
                # 实时进度只更新日志窗口顶部状态栏，不写入日志正文和日志文件
                self.messages.put(("log_status", instance, message))
                return
            self.messages.put(("log", instance, f"[{stage}] {message}"))

        def work() -> None:
            from gelauncher.core import install_loader as loaders
            from gelauncher.core.cancel import Cancelled

            try:
                if kind == "fabric":
                    report = loaders.attach_fabric(
                        self.layout,
                        instance,
                        loader_version=loader_version,
                        progress=progress,
                        fetcher=fetcher,
                        cancel=token,
                    )
                elif kind == "neoforge":
                    report = loaders.install_neoforge(
                        self.layout,
                        instance,
                        neoforge_version=loader_version,
                        progress=progress,
                        fetcher=fetcher,
                        cancel=token,
                    )
                else:
                    report = loaders.install_forge(
                        self.layout,
                        instance,
                        forge_version=loader_version,
                        progress=progress,
                        fetcher=fetcher,
                        cancel=token,
                    )
                self.messages.put(("log", instance, f"[LAUNCHER] 装好了：{report.version_id}"))
                self.messages.put(
                    ("status", f"{name} 已装进 {report.version_id}（{self.layout.root}）")
                )
                self.messages.put(("refresh", report.version_id))
                self.messages.put(("open_version", report.version_id))
                self.messages.put(("task_done", ("ok", f"{name} 已装进「{instance}」")))
            except Cancelled:
                self.cleanup_partial(instance, before_versions, created=False)
                self.messages.put(("log", instance, "[LAUNCHER] 已取消，清理残留文件"))
                self.messages.put(
                    ("task_done", ("cancelled", f"已取消安装 {name}，本次产生的临时文件已清理"))
                )
            except Exception as exc:  # noqa: BLE001
                self.cleanup_partial(instance, before_versions, created=False)
                self.messages.put(("log", instance, f"[ERROR] {name} 安装失败：{exc}"))
                self.messages.put(("task_done", ("error", f"{name} 安装失败：{exc}")))
            finally:
                self.messages.put(("idle", None))

        self._start_job(work)

    def detach_loader(self, version_id: str) -> None:
        from gelauncher.core.install_loader import LOADER_LABELS, detach_loader, loader_of

        current = loader_of(self.layout, version_id)
        if current is None:
            return
        if not messagebox.askyesno(
            "卸载加载器", f"把 {version_id} 还原成原版（卸载 {LOADER_LABELS[current]}）？"
        ):
            return
        if detach_loader(self.layout, version_id):
            self.set_status(f"{version_id} 已还原成原版")
            self.messages.put(("refresh", version_id))
            self.messages.put(("open_version", version_id))
        else:
            messagebox.showinfo("没有备份", "这个版本没有加载器安装记录，可能不是 Ge 装的")

    # 兼容旧调用点
    def detach_fabric(self, version_id: str) -> None:
        self.detach_loader(version_id)

    def delete_version(self, version_id: str) -> None:
        """删除版本目录（只删 versions/<id>，不碰 libraries/assets）。"""
        import shutil

        if self.is_running(version_id):
            messagebox.showwarning("游戏还在运行", f"{version_id} 正在运行，先关掉游戏再删。")
            return
        target = self.layout.version_dir(version_id)
        if not target.is_dir():
            messagebox.showinfo("找不到版本目录", str(target))
            return
        from gelauncher.ui.confirm import ask_danger

        if not ask_danger(
            self.root,
            title="删除版本",
            message=(
                f"确定删除 {version_id}？\n\n"
                f"永久删除整个版本目录：\n{target}\n\n"
                "包括存档、模组、资源包、截图…（真的很久！）"
            ),
            confirm_text="删除",
            countdown=3,
        ):
            return
        try:
            resolved = target.resolve()
            versions_root = self.layout.versions_dir.resolve()
            if resolved.parent != versions_root:
                messagebox.showerror("拒绝删除", f"路径不在 versions 目录下：\n{resolved}")
                return
            shutil.rmtree(resolved)
        except OSError as exc:
            messagebox.showerror("删除失败", str(exc))
            return
        self.set_status(f"已删除 {version_id}")
        page = self.pages.get("versions")
        if page is not None:
            page.show_list()
            page.refresh()

    def install_vanilla(self, version_id: str, instance_name: str | None = None) -> str | None:
        """装原版到指定实例；返回错误文案（None 表示已经开装）。"""
        from gelauncher.core.install_vanilla import (
            InstallError,
            validate_instance_name,
        )

        try:
            instance = validate_instance_name(instance_name or version_id)
        except InstallError as exc:
            return str(exc)
        if self.layout.instance_exists(instance) or self.layout.version_dir(instance).exists():
            return f"实例「{instance}」已经存在，换个名字"
        if self.busy:
            return "上一个任务还没结束，请等它完成后再安装"

        token, window = self.begin_task(instance)
        window.start_session(f"安装 {version_id} 到实例「{instance}」")
        window.append(f"[LAUNCHER] 安装目标目录：{self.layout.root}")
        window.append(f"[LAUNCHER] 下载源：{self.config.download_source}")
        window.set_status(f"安装 {version_id}…")
        fetcher = self.make_fetcher()
        before_versions = set(self.layout.installed_versions())

        def progress(stage: str, done: int, total: int, message: str) -> None:
            self.messages.put(("log", instance, f"[{stage}] {message}"))
            self.messages.put(("progress", done, total))

        def work() -> None:
            from gelauncher.core.cancel import Cancelled

            try:
                report = install_version(
                    self.layout,
                    version_id,
                    instance_name=instance,
                    progress=progress,
                    fetcher=fetcher,
                    cancel=token,
                )
                if report.version is None:
                    self.cleanup_partial(instance, before_versions, created=True)
                    detail = report.messages[-1] if report.messages else "版本 JSON 下载失败"
                    self.messages.put(("log", instance, f"[ERROR] 安装失败：{detail}"))
                    self.messages.put(
                        ("task_done", ("error", f"安装「{instance}」失败：版本 JSON 下载失败"))
                    )
                    return
                if report.downloads.failures:
                    self.messages.put(
                        ("log", instance, f"[ERROR] {len(report.downloads.failures)} 个文件失败")
                    )
                self.messages.put(
                    ("log", instance, f"[LAUNCHER] 安装完成：下载 {report.downloads.downloaded} 个文件")
                )
                self.messages.put(("status", f"{instance} 安装完成"))
                self.messages.put(("refresh", report.version_id))
                self.messages.put(("open_version", report.version_id))
                if report.downloads.failures:
                    self.messages.put(
                        (
                            "task_done",
                            (
                                "warning",
                                f"「{instance}」安装完成，但有 {len(report.downloads.failures)} "
                                "个文件下载失败，可稍后用「补全缺失文件」补齐",
                            ),
                        )
                    )
                else:
                    self.messages.put(
                        ("task_done", ("ok", f"「{instance}」安装完成"))
                    )
            except Cancelled:
                self.cleanup_partial(instance, before_versions, created=True)
                self.messages.put(("log", instance, "[LAUNCHER] 已取消，清理残留文件"))
                self.messages.put(
                    ("task_done", ("cancelled", f"已取消安装「{instance}」，本次产生的文件已清理"))
                )
            except Exception as exc:  # noqa: BLE001
                self.cleanup_partial(instance, before_versions, created=True)
                self.messages.put(("log", instance, f"[ERROR] 安装失败：{exc}"))
                self.messages.put(("task_done", ("error", f"安装「{instance}」失败：{exc}")))
            finally:
                self.messages.put(("idle", None))

        self._start_job(work)
        return None

    def repair_instance(self, instance: str) -> None:
        """补全实例缺的文件（黑屏/缺贴图/没声音基本都是这个原因）。"""
        import os

        from gelauncher.core.repair import RepairError, repair_instance

        window = self.open_log_window(instance)
        window.start_session(f"补全 {instance} 缺的文件")
        window.append(f"[LAUNCHER] 游戏目录：{self.layout.root}")
        window.set_status("检查缺什么…")
        fetcher = self.make_fetcher()

        stage_names = {"repair": "补全文件", "modpack": "补全整合包"}

        def progress(stage: str, done: int, total: int, label: str) -> None:
            stage_text = stage_names.get(stage, stage)
            if total > 0:
                self.messages.put(
                    ("log_status", instance, f"{stage_text} {done}/{total}")
                )
                self.messages.put(
                    ("log", instance, f"[{stage}] ({done}/{total}) {label}")
                )
            else:
                self.messages.put(("log_status", instance, stage_text))
                self.messages.put(("log", instance, f"[{stage}] {label}"))

        def work() -> None:
            try:
                report = repair_instance(
                    self.layout,
                    instance,
                    fetcher=fetcher,
                    progress=progress,
                    curse_api_key=self.config.curse_api_key
                    or os.environ.get("GE_CURSE_API_KEY", ""),
                )
                for note in report.notes[:20]:
                    self.messages.put(("log", instance, f"[LAUNCHER] {note}"))
                    self.log_app(
                        f"{instance} 补全提示：{note}", level="WARN", scope="repair"
                    )
                for label, reason in report.downloads.failures[:20]:
                    self.messages.put(
                        ("log", instance, f"[ERROR] 补全失败 {label}：{reason}")
                    )
                    self.log_app(
                        f"{instance} 补全失败 {label}：{reason}",
                        level="WARN",
                        scope="repair",
                    )
                if len(report.downloads.failures) > 20:
                    self.messages.put(
                        (
                            "log",
                            instance,
                            f"[ERROR] … 另有 {len(report.downloads.failures) - 20} 个失败项未展开",
                        )
                    )
                for item in report.unresolved[:20]:
                    self.messages.put(("log", instance, f"[WARN] 未解析：{item}"))
                    self.log_app(
                        f"{instance} 未解析：{item}", level="WARN", scope="repair"
                    )
                if len(report.unresolved) > 20:
                    self.messages.put(
                        (
                            "log",
                            instance,
                            f"[WARN] … 另有 {len(report.unresolved) - 20} 个未解析项未展开",
                        )
                    )
                if report.ok:
                    summary = (
                        f"[LAUNCHER] 补全完成：下载 {report.downloads.downloaded} 个，"
                        f"已存在 {report.downloads.skipped} 个"
                    )
                    self.messages.put(("log", instance, summary))
                    self.log_app(
                        f"{instance} 补全完成：下载 {report.downloads.downloaded} 个，"
                        f"已存在 {report.downloads.skipped} 个",
                        scope="repair",
                    )
                    self.messages.put(("status", f"{instance} 文件已补全"))
                else:
                    parts: list[str] = []
                    if report.downloads.failures:
                        parts.append(f"{len(report.downloads.failures)} 个下载失败")
                    if report.unresolved:
                        parts.append(f"{len(report.unresolved)} 个未解析")
                    detail = "，".join(parts)
                    self.messages.put(
                        ("log", instance, f"[LAUNCHER] 补全未完成：{detail}")
                    )
                    self.messages.put(
                        ("status", f"{instance} 补全未完成：{detail}")
                    )
            except RepairError as exc:
                self.messages.put(("log", instance, f"[LAUNCHER] {exc}"))
                self.log_app(
                    f"{instance} 补全失败：{exc}", level="ERROR", scope="repair"
                )
                self.messages.put(("status", str(exc)))
            except Exception as exc:  # noqa: BLE001
                self.messages.put(("log", instance, f"[ERROR] 补全失败：{exc}"))
                self.log_app(
                    f"{instance} 补全失败：{exc}", level="ERROR", scope="repair"
                )
                self.messages.put(("error", f"补全失败：{exc}"))
            finally:
                self.messages.put(("idle", None))

        self._start_job(work)

    def switch_game_dir(self, path: str) -> None:
        """切换/添加游戏目录（版本页左侧目录列表也走这里）。"""
        self.log_app(f"切换游戏目录：{path}", scope="dir")
        self.config.add_game_dir(path)
        self.config.save()
        self.layout = GameLayout(Path(path))
        self.crash_log = self.layout.root / "logs" / "gelauncher-ui-crash.log"
        self.show_page("versions", animate=False)
        self.pages["versions"].refresh_dirs()
        self.pages["versions"].refresh()
        self.set_status(f"已切换：{Path(path).name or path}")

    # 兼容旧调用点
    def change_game_dir(self, path: str) -> None:
        self.switch_game_dir(path)

    def remove_game_dir(self, path: str) -> None:
        self.log_app(f"移除游戏目录：{path}", scope="dir")
        self.config.forget_game_dir(path)
        self.config.save()
        self.layout = GameLayout(self.config.game_dir_path())
        self.crash_log = self.layout.root / "logs" / "gelauncher-ui-crash.log"
        self.show_page("versions", animate=False)
        self.pages["versions"].refresh_dirs()
        self.pages["versions"].refresh()
        self.set_status(f"已移除目录：{Path(path).name or path}")

    # ---------------------------------------------------------------- Java 列表

    def java_choices(self) -> list[str]:
        return self.config.java_choices()

    def add_java_path(self, path: str) -> None:
        if self.config.add_java_path(path):
            self.config.save()

    def _apply_java_scan(self, runtimes) -> list[tuple[int, str]]:
        """把一次扫描结果落盘：清理失效路径、去重、同步候选列表和界面列表。"""
        from pathlib import Path

        from gelauncher.core.java import probe_java_cached

        combined = list(runtimes)
        known_paths = {str(item.path).lower() for item in combined}
        known_versions = {
            (item.major, getattr(item, "version", "")) for item in combined
        }
        # 用户手动加的、但仍存在的 Java 也要保留；
        # 但如果只是同一版本的别名（javapath）或 JDK 自带 jre，就不要重复加回来
        from gelauncher.core.java_scan import is_under_jre

        for path in list(self.config.java_paths):
            try:
                candidate = Path(path)
                if not candidate.is_file():
                    continue
            except OSError:
                continue
            if path.lower() in known_paths or is_under_jre(candidate):
                continue
            probed = probe_java_cached(path)
            if probed is None:
                continue
            key = (probed.major, getattr(probed, "version", ""))
            if key in known_versions:
                continue
            known_paths.add(path.lower())
            known_versions.add(key)
            combined.append(probed)

        seen: set[str] = set()
        pairs: list[tuple[int, str]] = []
        for runtime in sorted(combined, key=lambda item: (-item.major, str(item.path).lower())):
            key = str(runtime.path).lower()
            if key in seen:
                continue
            seen.add(key)
            pairs.append((runtime.major, str(runtime.path)))

        self.config.java_paths = [path for _major, path in pairs]
        if self.config.java_path and self.config.java_path not in self.config.java_paths:
            # 旧别名（javapath / jre）不在去重后的列表里，就别再当默认值插回去
            self.config.java_path = ""
        self.config.save()
        self.detected_javas = list(pairs)
        if pairs:
            self.log_app(
                f"Java 检测完成：找到 {len(pairs)} 个，主版本 Java {pairs[0][0]}",
                scope="java",
            )
        else:
            self.log_app("Java 检测完成：找到 0 个", scope="java")
        self.messages.put(("java_choices", pairs))
        return pairs

    def scan_installed_javas(self) -> list[tuple[int, str]]:
        """同步扫一遍本机 Java（探测有缓存），结果并入下拉候选。

        启动游戏前调用，保证"装过但没点检测"的 Java 也能被用上。
        """
        from gelauncher.config import managed_java_dir
        from gelauncher.core.java_scan import collect_java_runtimes

        runtimes = collect_java_runtimes(self.layout.root, managed_java_dir())
        return self._apply_java_scan(runtimes)

    def detect_java(self) -> None:
        """后台扫一遍本机 Java（含启动器自己管理的目录），把结果同步到界面。"""

        def work() -> None:
            try:
                from gelauncher.config import managed_java_dir
                from gelauncher.core.java_scan import collect_java_runtimes

                runtimes = collect_java_runtimes(self.layout.root, managed_java_dir())
                pairs = self._apply_java_scan(runtimes)
                if not pairs:
                    self.messages.put(("status", "没找到可用的 Java"))
            except Exception as exc:  # noqa: BLE001
                self.log_app(
                    f"检测 Java 失败：{exc}", level="WARN", scope="java"
                )
                self.messages.put(("status", f"检测 Java 失败：{exc}"))

        self._start_job(work)

    # ---------------------------------------------------------------- 任务与消息

    def _start_job(self, target) -> None:
        if self.busy:
            messagebox.showinfo("等一下", "上一个任务还没结束")
            return
        self.busy = True

        def wrapper() -> None:
            try:
                target()
            finally:
                self.messages.put(("idle", None))

        threading.Thread(target=wrapper, daemon=True).start()

    def _on_callback_exception(self, exc, value, tb) -> None:
        text = "".join(traceback.format_exception(exc, value, tb))
        self._write_crash_log(text)
        # 关窗时 CTk 的悬停动画可能回调已销毁的控件，这类 TclError 无害，不弹框
        if isinstance(value, tk.TclError) and "invalid command name" in str(value):
            return
        messagebox.showerror("界面出错了", f"{value}\n\n详细信息已写入：\n{self.crash_log}")

    def _write_crash_log(self, text: str) -> None:
        try:
            self.crash_log.parent.mkdir(parents=True, exist_ok=True)
            with self.crash_log.open("a", encoding="utf-8") as handle:
                handle.write(f"\n===== {datetime.now().isoformat(timespec='seconds')} =====\n")
                handle.write(text)
        except OSError:
            pass
        self.log_app(
            f"界面未捕获异常（已写入 {self.crash_log}）：\n{text.rstrip()}",
            level="ERROR",
            scope="ui",
        )

    def _on_close(self) -> None:
        running = [
            key for key in list(self.processes) if self.processes[key].poll() is None
        ]
        if running and not messagebox.askyesno("游戏还在运行", "有游戏在跑，要一起结束吗？"):
            return
        for key in running:
            self.stop(key)
        self.config.window_geometry = self.root.geometry()
        self.config.save()
        for window in list(self.log_windows.values()):
            try:
                window.destroy()
            except tk.TclError:
                pass
        if self.app_log_window is not None:
            try:
                self.app_log_window.destroy()
            except tk.TclError:
                pass
            self.app_log_window = None
        self.app_logger.close()
        single_instance.release()
        self.root.destroy()

    def _show_launch_failure(
        self, version_id: str, detail: str, log_path: str, *, crashed: bool, code: int = 0
    ) -> None:
        """没开日志窗口时，启动失败/异常退出也要让用户看到，并能一键看日志。"""
        from pathlib import Path

        from gelauncher.ui.confirm import ask_confirm

        if self.log_windows.get(self.instance_key(version_id)) is not None:
            # 日志窗口本来就开着，错误已经能看到了，不再打断用户
            return

        tail = ""
        try:
            path = Path(log_path)
            if path.is_file():
                lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
                tail = "\n".join(lines[-12:])
        except OSError:
            tail = ""

        if crashed:
            title = "游戏异常退出"
            head = f"「{version_id}」启动后异常退出（退出码 {code}）。"
        else:
            title = "启动失败"
            head = f"「{version_id}」启动失败：\n{detail}"
        message = head
        if tail:
            message += f"\n\n最后日志：\n{tail}"
        elif log_path:
            message += f"\n\n日志文件：{log_path}"

        if ask_confirm(
            self.root,
            title=title,
            message=message,
            confirm_text="查看日志",
            cancel_text="关闭",
        ):
            self.open_log_window(version_id)
            if tail:
                try:
                    self.log_line(version_id, "—— 日志文件最后 12 行 ——")
                    for line in tail.splitlines():
                        self.log_line(version_id, line)
                except tk.TclError:
                    pass

    def _poll(self) -> None:
        deferred: list[tuple] = []
        try:
            processed = 0
            while processed < 200:
                try:
                    message = self.messages.get_nowait()
                except queue.Empty:
                    break
                processed += 1
                kind = message[0]
                if kind == "log":
                    _, version_id, text = message
                    self.log_line(version_id, text)
                elif kind == "log_status":
                    _, version_id, text = message
                    window = self.log_windows.get(version_id) or self.log_windows.get(
                        self.instance_key(version_id)
                    )
                    if window is not None:
                        try:
                            window.set_status(text)
                        except tk.TclError:
                            pass
                elif kind == "app_log":
                    _, seq, text = message
                    window = self.app_log_window
                    if window is not None and seq > getattr(
                        window, "_last_app_log_seq", 0
                    ):
                        try:
                            window.append(text)
                            window._last_app_log_seq = seq
                        except tk.TclError:
                            self.app_log_window = None
                elif kind == "task_done":
                    level, text = message[1]
                    self.finish_task(level, text)
                elif kind == "status":
                    self.set_status(message[1])
                elif kind == "progress":
                    page = self.pages.get("versions")
                    if isinstance(page, VersionsPage):
                        page.detail_status.set(f"下载中 {message[1]}/{message[2]}")
                elif kind == "running":
                    page = self.pages.get("versions")
                    name = str(message[1]).split("|", 1)[-1]
                    if isinstance(page, VersionsPage) and page.current == name:
                        page._refresh_running_state()
                elif kind == "stopped":
                    page = self.pages.get("versions")
                    name = str(message[1]).split("|", 1)[-1]
                    if isinstance(page, VersionsPage) and page.current == name:
                        page._refresh_running_state()
                    self.processes.pop(message[1], None)
                elif kind == "refresh":
                    target = message[1] if len(message) > 1 else None
                    self.pages["versions"].refresh(target)
                elif kind == "open_version":
                    self.show_page("versions")
                    self.pages["versions"].open(message[1])
                elif kind == "java_choices":
                    self.detected_javas = list(message[1])
                    for page in self.pages.values():
                        refresh = getattr(page, "refresh_java_choices", None)
                        if callable(refresh):
                            try:
                                refresh()
                            except tk.TclError:
                                pass
                elif kind == "java_hint":
                    page = self.pages.get("versions")
                    if page is not None:
                        refresh = getattr(page, "_refresh_java_hint_async", None)
                        if callable(refresh):
                            refresh()
                elif kind == "loader_support":
                    (
                        _,
                        version_id,
                        mc_version,
                        loader_kind,
                        result,
                        request_id,
                        force_refresh,
                    ) = message
                    page = self.pages.get("versions")
                    handler = getattr(page, "_on_loader_support_result", None)
                    if callable(handler):
                        handler(
                            version_id,
                            mc_version,
                            loader_kind,
                            result,
                            request_id,
                            force_refresh=force_refresh,
                        )
                elif kind == "loader_support_updated":
                    page = self.pages.get("versions")
                    handler = getattr(page, "_on_loader_support_preloaded", None)
                    if callable(handler):
                        handler()
                elif kind == "refresh_java":
                    page = self.pages.get("versions")
                    if page is not None:
                        refresh = getattr(page, "refresh_java_choices", None)
                        if callable(refresh):
                            try:
                                refresh()
                            except tk.TclError:
                                pass
                elif kind == "update_check_result":
                    _, manual, info, errors, err_msg = message
                    self._update_checking = False
                    settings_page = self.pages.get("settings")
                    for error in errors or []:
                        self.log_app(
                            f"更新检查源告警：{error}",
                            level="WARN",
                            scope="update",
                        )
                    if err_msg:
                        self.log_app(
                            f"检查更新失败：{err_msg}",
                            level="WARN",
                            scope="update",
                        )
                        if settings_page is not None and hasattr(
                            settings_page, "set_update_status"
                        ):
                            settings_page.set_update_status("检查更新失败")
                        if manual:
                            messagebox.showerror("检查更新失败", err_msg)
                    elif info is None:
                        self.log_app(
                            f"已是最新版本：{__version__}",
                            level="INFO",
                            scope="update",
                        )
                        if settings_page is not None and hasattr(
                            settings_page, "set_update_status"
                        ):
                            settings_page.set_update_status(
                                f"已是最新版本（{__version__}）"
                            )
                        if manual:
                            messagebox.showinfo(
                                "已是最新版本",
                                f"当前 Ge 启动器 {__version__} 已是最新版本。",
                            )
                    else:
                        if settings_page is not None and hasattr(
                            settings_page, "set_update_status"
                        ):
                            settings_page.set_update_status(
                                f"发现新版本 {info.version}"
                            )
                        if (
                            not manual
                            and self.config.skipped_update_version == info.version
                        ):
                            self.log_app(
                                f"已跳过新版本 {info.version}",
                                level="INFO",
                                scope="update",
                            )
                        else:
                            self.log_app(
                                f"发现新版本 {info.version}",
                                level="INFO",
                                scope="update",
                            )
                            self.open_update_dialog(info)
                elif kind == "launch_failed":
                    deferred.append(
                        ("launch_failed", message[1], message[2], message[3])
                    )
                elif kind == "launch_crashed":
                    deferred.append(
                        ("launch_crashed", message[1], message[2], message[3])
                    )
                elif kind == "error":
                    self.set_status(message[1])
                elif kind == "idle":
                    self.busy = False
        finally:
            try:
                if self.root.winfo_exists():
                    remaining = not self.messages.empty()
                    self.root.after(16 if remaining else 80, self._poll)
            except tk.TclError:
                pass
            except Exception:  # noqa: BLE001
                pass
        if deferred:

            def _show_deferred() -> None:
                try:
                    for item in deferred:
                        if item[0] == "launch_failed":
                            self._show_launch_failure(
                                item[1], item[2], item[3], crashed=False
                            )
                        else:
                            self._show_launch_failure(
                                item[1], "", item[3], crashed=True, code=item[2]
                            )
                except tk.TclError:
                    pass

            try:
                if self.root.winfo_exists():
                    self.root.after_idle(_show_deferred)
            except tk.TclError:
                pass


def _make_splash(root: tk.Misc) -> tk.Toplevel | None:
    """启动阶段的小巧加载窗：掩盖主窗口离屏构建与排布过程。"""
    try:
        from gelauncher.ui import theme
        from gelauncher.ui.dpi import system_dpi
        from gelauncher.ui.titlebar import _icon_image

        scale = max(system_dpi() / 96.0, 1.0)
        bg = theme.bg()
        border = theme.border()
        splash = tk.Toplevel(root)
        splash.withdraw()
        splash.overrideredirect(True)
        splash.configure(bg=border)

        inner = tk.Frame(splash, bg=bg, highlightthickness=0, bd=0)
        inner.pack(fill="both", expand=True, padx=1, pady=1)

        icon_img = _icon_image(int(48 * scale))
        if icon_img is not None:
            lbl = tk.Label(inner, image=icon_img, bg=bg, bd=0)
            lbl._img_ref = icon_img  # 防止被 GC
            lbl.pack(pady=(int(22 * scale), int(8 * scale)))
        tk.Label(
            inner,
            text=f"Ge 启动器 {__version__}",
            bg=bg,
            fg=theme.text_color(),
            font=("Microsoft YaHei UI", 13, "bold"),
        ).pack(padx=int(24 * scale), pady=(0, int(4 * scale)))
        tk.Label(
            inner,
            text="正在初始化界面…",
            bg=bg,
            fg=theme.muted(),
            font=("Microsoft YaHei UI", 9),
        ).pack(padx=int(24 * scale), pady=(0, int(22 * scale)))

        splash.update_idletasks()
        w = max(splash.winfo_reqwidth() + int(48 * scale), int(260 * scale))
        h = splash.winfo_reqheight() + 2
        sw, sh = splash.winfo_screenwidth(), splash.winfo_screenheight()
        x = max((sw - w) // 2, 0)
        y = max((sh - h) // 2, 0)
        splash.geometry(f"{w}x{h}+{x}+{y}")
        splash.deiconify()
        splash.lift()
        splash.update_idletasks()
        try:
            from gelauncher.ui.winframe import apply_popup_rounded_corners

            if apply_popup_rounded_corners(splash, border):
                inner.pack_configure(padx=0, pady=0)
                splash.configure(bg=bg)
        except Exception:  # noqa: BLE001
            pass
        splash.update()
        return splash
    except Exception:  # noqa: BLE001 - Splash 只是视觉优化，失败不影响主流程
        return None


def run_ui(config: Config | None = None) -> int:
    from gelauncher.ui import theme
    from gelauncher.ui.dpi import enable_dpi_awareness
    from gelauncher.ui.single_instance import acquire, notify_already_running
    from gelauncher.ui.winframe import hide_native_titlebar

    enable_dpi_awareness()
    if not acquire(retry_ms=400):
        notify_already_running()
        return 1
    config = config or Config.load()
    theme.set_initial(config.appearance)
    root = theme.make_root()
    # 注意：不能直接调 root.withdraw()，否则 CustomTkinter 会置位
    # _withdraw_called_before_window_exists=True 并在 mainloop() 里永久隐藏主窗口！
    # CTk 在 mainloop() 前本身处于未映射隐藏态，这里只展示独立 Splash 掩盖构建过程。
    splash = _make_splash(root)
    app = LauncherApp(root, config)
    app.pages["versions"].refresh_dirs()
    app.pages["versions"].refresh()
    root.update_idletasks()

    def _reveal_main() -> None:
        minimized = False
        try:
            minimized = root.state() == "iconic"
            if root.state() == "withdrawn":
                root.deiconify()
        except tk.TclError:
            pass
        try:
            app.pages["versions"]._init_pane()
        except Exception:  # noqa: BLE001
            pass
        for page in app.pages.values():
            app._flush_page_lists(page)
        try:
            root.update_idletasks()
        except tk.TclError:
            pass
        try:
            hide_native_titlebar(root)
        except Exception:  # noqa: BLE001
            pass
        if splash is not None:
            try:
                splash.destroy()
            except tk.TclError:
                pass
        if minimized:
            app._needs_reveal_refresh = True
        else:
            try:
                root.lift()
                root.focus_force()
            except tk.TclError:
                pass

    root.after(120, _reveal_main)
    try:
        root.mainloop()
    except Exception:  # noqa: BLE001
        app._write_crash_log(traceback.format_exc())
        raise
    return 0


def main(argv: list[str] | None = None) -> int:
    return run_ui()


if __name__ == "__main__":
    raise SystemExit(main())
