"""确认框（危险操作/普通确认）。

系统 messagebox 的按钮没法单独染色，所以自绘：
- 危险操作：确认按钮红色
- 普通确认：确认按钮主色蓝

窗口尺寸按内容自适应，并在父窗口（启动器主窗口）居中显示。
"""

from __future__ import annotations

import tkinter as tk

import customtkinter as ctk

from gelauncher.ui.widgets import Dialog, button, close_later


class DangerConfirmDialog(Dialog):
    def __init__(
        self,
        parent: tk.Misc,
        *,
        title: str,
        message: str,
        confirm_text: str = "删除",
        cancel_text: str = "取消",
        danger: bool = True,
    ) -> None:
        # wm transient 的 master 必须是 toplevel；传 Frame 进来会得到一个
        # "附着在 frame 上"的怪窗口（可能一直不显示），这里统一解析到顶层窗口
        master = parent.winfo_toplevel() if hasattr(parent, "winfo_toplevel") else parent
        super().__init__(master)
        self.result = False
        self.title(title)
        self.transient(master)
        self.resizable(False, False)

        try:
            parent_width = parent.winfo_width()
        except tk.TclError:
            parent_width = 900
        wrap = max(min(int(parent_width * 0.55), 620), 360)

        body = ctk.CTkFrame(self, fg_color="transparent")
        body.pack(fill="both", expand=True, padx=24, pady=(20, 12))
        body.columnconfigure(1, weight=1)

        ctk.CTkLabel(
            body,
            text="?",
            width=46,
            height=46,
            corner_radius=23,
            fg_color="#2563eb",
            text_color="#ffffff",
            font=ctk.CTkFont(family="Microsoft YaHei UI", size=24, weight="bold"),
        ).grid(row=0, column=0, sticky="n")
        ctk.CTkLabel(
            body,
            text=message,
            justify="left",
            anchor="w",
            wraplength=wrap,
            font=ctk.CTkFont(family="Microsoft YaHei UI", size=13),
        ).grid(row=0, column=1, sticky="w", padx=(16, 0))

        buttons = ctk.CTkFrame(self, fg_color="transparent")
        buttons.pack(fill="x", padx=24, pady=(0, 20))
        button(buttons, cancel_text, self._cancel, width=110).pack(side="right")
        button(
            buttons, confirm_text, self._confirm, width=110, danger=danger, accent=not danger
        ).pack(side="right", padx=(0, 10))

        self.protocol("WM_DELETE_WINDOW", self._cancel)
        self.bind("<Escape>", lambda _e: self._cancel())
        # 立刻算好尺寸并显示：调用方紧接着会 wait_window，
        # 不能依赖 after_idle，否则窗口可能一直不可见（表现为卡死、没有弹窗）
        self._fit_and_center(master)
        self._grab_after = self.after(120, self._grab)

    def _safe_geometry(self, parent: tk.Misc) -> tuple[int, int, int, int]:
        self.update_idletasks()
        screen_w = self.winfo_screenwidth()
        screen_h = self.winfo_screenheight()
        width = min(
            max(self.winfo_reqwidth(), 480), max(screen_w - 48, 360)
        )
        height = min(
            max(self.winfo_reqheight(), 180), max(screen_h - 96, 180)
        )
        root = parent.winfo_toplevel() if hasattr(parent, "winfo_toplevel") else parent
        try:
            px, py = root.winfo_rootx(), root.winfo_rooty()
            pw, ph = root.winfo_width(), root.winfo_height()
            state = root.state()
            viewable = bool(root.winfo_viewable())
        except Exception:  # noqa: BLE001
            px = py = pw = ph = 0
            state, viewable = "", False
        if (
            state == "iconic"
            or not viewable
            or pw <= 1
            or ph <= 1
            or px < -10000
            or py < -10000
        ):
            self._needs_recenter = True
            px, py, pw, ph = 0, 0, screen_w, screen_h
        x = px + (pw - width) // 2
        y = py + (ph - height) // 2
        x = max(12, min(x, max(screen_w - width - 12, 12)))
        y = max(12, min(y, max(screen_h - height - 48, 12)))
        return int(width), int(height), int(x), int(y)

    def center_on_parent(self) -> None:
        try:
            width, height, x, y = self._safe_geometry(self.master)
            tk.Toplevel.geometry(self, f"{width}x{height}+{x}+{y}")
        except Exception:  # noqa: BLE001
            pass

    def _fit_and_center(self, parent: tk.Misc) -> None:
        try:
            width, height, x, y = self._safe_geometry(parent)
            tk.Toplevel.geometry(self, f"{width}x{height}+{x}+{y}")
        except Exception:  # noqa: BLE001
            pass
        finally:
            try:
                self.lift()
            except tk.TclError:
                pass
        try:
            if not getattr(self, "_revealed", False):
                owner = getattr(self, "_owner", None)
                iconic = False
                try:
                    iconic = owner is not None and owner.state() == "iconic"
                except Exception:  # noqa: BLE001
                    iconic = False
                if not iconic:
                    self._reveal_dialog()
        except Exception:  # noqa: BLE001
            pass

    def _grab(self) -> None:
        if getattr(self, "_closing", False):
            return
        try:
            if not self.winfo_exists():
                return
        except tk.TclError:
            return
        try:
            self.grab_set()
            self.focus_set()
        except tk.TclError:
            pass

    def destroy(self) -> None:
        job = getattr(self, "_grab_after", None)
        if job is not None:
            self._grab_after = None
            try:
                self.after_cancel(job)
            except Exception:  # noqa: BLE001
                pass
        super().destroy()

    def _confirm(self) -> None:
        self.result = True
        close_later(self)

    def _cancel(self) -> None:
        self.result = False
        self.destroy()


def ask_danger(
    parent: tk.Misc,
    *,
    title: str,
    message: str,
    confirm_text: str = "删除",
) -> bool:
    dialog = DangerConfirmDialog(
        parent, title=title, message=message, confirm_text=confirm_text
    )
    try:
        parent.wait_window(dialog)
    except tk.TclError:
        return False
    return bool(dialog.result)


def ask_confirm(
    parent: tk.Misc,
    *,
    title: str,
    message: str,
    confirm_text: str = "确定",
    cancel_text: str = "取消",
) -> bool:
    """普通确认框（确认按钮是主色蓝，不是危险红）。"""
    dialog = DangerConfirmDialog(
        parent,
        title=title,
        message=message,
        confirm_text=confirm_text,
        cancel_text=cancel_text,
        danger=False,
    )
    try:
        parent.wait_window(dialog)
    except tk.TclError:
        return False
    return bool(dialog.result)
