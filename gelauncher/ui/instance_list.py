"""实例/目录/账号列表：单 Canvas 自绘。

支持：
- 空心/实心矢量单选圆点（radio=True），用于账号列表、游戏目录列表等单选场景；
- 双行模式（subtitle_mode=True），在主标题下展示浅色小字完整路径等副文本；
- 行内胶囊操作按钮（actions=(("copy", "复制 UUID", "normal"), ...)），支持悬停高亮与精准命中；
- 等宽字体列（mono_columns），方便展示 UUID；
- 右侧箭头提示（show_chevron=True），用于版本列表（单击直进详情页）。
"""

from __future__ import annotations

import tkinter as tk
import tkinter.font as tkfont

from . import theme


def _rounded_rect(canvas, x1, y1, x2, y2, radius, **kwargs):
    """用 smooth 多边形绘制平滑圆角矩形（带 fill 与 outline）。"""
    r = min(radius, (x2 - x1) / 2.0, (y2 - y1) / 2.0)
    r = max(r, 0.0)
    points = [
        x1 + r, y1,
        x2 - r, y1,
        x2, y1,
        x2, y1 + r,
        x2, y2 - r,
        x2, y2,
        x2 - r, y2,
        x1 + r, y2,
        x1, y2,
        x1, y2 - r,
        x1, y1 + r,
        x1, y1,
    ]
    return canvas.create_polygon(points, smooth=True, **kwargs)


class InstanceList(tk.Frame):
    """行为上兼容 Treeview，绘制上是一块轻量 Canvas。"""

    def __init__(
        self,
        master: tk.Misc,
        *,
        columns: tuple[str, ...] = (),
        headers: tuple[str, ...] = (),
        on_row=None,
        on_double=None,
        on_action=None,
        column_widths: tuple[int, ...] | None = None,
        row_height: int = 42,
        radio: bool = False,
        subtitle_mode: bool = False,
        actions: tuple[tuple[str, str, str], ...] = (),
        mono_columns: tuple[int, ...] = (),
        show_chevron: bool = False,
        show_header: bool = True,
        card_bg: bool = True,
        **kwargs,
    ) -> None:
        kwargs.pop("fg_color", None)
        kwargs.pop("corner_radius", None)
        self.card_bg = card_bg
        self._surface_token = theme.CARD if card_bg else theme.BG
        super().__init__(
            master,
            bg=theme.color(self._surface_token),
            highlightthickness=0,
            bd=0,
            **kwargs,
        )
        theme.tag_surface(self, self._surface_token)
        self.columns = tuple(columns)
        self.headers = tuple(headers) or ("",)
        self.on_row = on_row
        self.on_double = on_double
        self.on_action = on_action
        self.column_widths = column_widths or (260, 110, 100, 80)
        self.radio = radio
        self.subtitle_mode = subtitle_mode
        self.actions = tuple(actions)
        self.mono_columns = set(mono_columns)
        self.show_chevron = show_chevron
        self.show_header = show_header

        self.scale = theme.scale_factor()
        self.row_height = max(int(row_height * self.scale), 30)
        self._items: dict[str, dict] = {}
        self._selected: str | None = None
        self._hover: str | None = None
        self._hover_action: tuple[str, str] | None = None
        # 行内按钮命中区：iid -> [(action_key, x1, y1, x2, y2), ...]
        self._action_boxes: dict[str, list[tuple[str, int, int, int, int]]] = {}
        self._select_callbacks: list = []

        self._font_name = tkfont.Font(family="Microsoft YaHei UI", size=11)
        self._font_sub = tkfont.Font(family="Microsoft YaHei UI", size=9)
        self._font_value = tkfont.Font(family="Microsoft YaHei UI", size=10)
        self._font_mono = tkfont.Font(family="Consolas", size=10)
        self._font_header = tkfont.Font(family="Microsoft YaHei UI", size=10)
        self._font_btn = tkfont.Font(family="Microsoft YaHei UI", size=9)
        self._redraw_job = None

        self.columnconfigure(0, weight=1)
        self.rowconfigure(1 if show_header else 0, weight=1)

        if show_header:
            self._header = tk.Canvas(
                self,
                width=10,
                height=int(32 * self.scale),
                bg=theme.color(self._surface_token),
                highlightthickness=0,
                bd=0,
            )
            theme.tag_surface(self._header, self._surface_token)
            self._header.grid(row=0, column=0, columnspan=2, sticky="ew")
            self._header.bind("<Configure>", lambda _e: self.after(60, self._draw_header))
        else:
            self._header = None

        body_row = 1 if show_header else 0
        self._body = tk.Canvas(
            self,
            width=10,
            bg=theme.color(self._surface_token),
            highlightthickness=0,
            bd=0,
            yscrollincrement=1,
        )
        theme.tag_surface(self._body, self._surface_token)
        self._body.grid(row=body_row, column=0, sticky="nsew")

        from gelauncher.ui.scrollbar import Scrollbar

        self._scrollbar = Scrollbar(
            self,
            orientation="vertical",
            command=self._body.yview,
            surface_token=self._surface_token,
        )
        self._scrollbar.grid(row=body_row, column=1, sticky="ns")
        self._body.configure(yscrollcommand=self._scrollbar.set)

        self._last_width = 0
        self._body.bind("<Configure>", self._on_body_configure)
        self._body.bind("<MouseWheel>", self._on_wheel)
        self._body.bind("<Button-4>", lambda _e: self._scroll_rows(-3))
        self._body.bind("<Button-5>", lambda _e: self._scroll_rows(3))
        self._body.bind("<Motion>", self._on_motion)
        self._body.bind("<Leave>", self._on_leave)
        self._body.bind("<Button-1>", self._on_click)
        self._body.bind("<Double-1>", self._on_double)
        self._theme_callback = self._on_theme_change
        theme.on_change(self._theme_callback)

    def destroy(self) -> None:
        theme.off_change(getattr(self, "_theme_callback", None))
        super().destroy()

    def _on_theme_change(self) -> None:
        try:
            bg = theme.color(self._surface_token)
            self.configure(bg=bg)
            if self._header is not None:
                self._header.configure(bg=bg)
            self._body.configure(bg=bg)
        except tk.TclError:
            return
        self._last_signature = None
        self._schedule_redraw()

    # ------------------------------------------------------------------ Treeview 兼容 API

    def heading(self, *_args, **_kwargs) -> None:
        return None

    def column(self, *_args, **_kwargs) -> None:
        return None

    def configure(self, *_args, **_kwargs):
        try:
            return super().configure(*_args, **_kwargs)
        except tk.TclError:
            return None

    def get_children(self, *_args) -> tuple[str, ...]:
        return tuple(self._items)

    def item(self, iid: str, option: str | None = None):
        data = self._items.get(iid, {"text": "", "values": []})
        if option is None:
            return {"text": data["text"], "values": list(data["values"])}
        return data["text"] if option == "text" else list(data["values"])

    def selection(self) -> tuple[str, ...]:
        return (self._selected,) if self._selected else ()

    def selection_set(self, iid: str) -> None:
        if iid in self._items:
            self._apply_selection(iid)

    def see(self, iid: str) -> None:
        self.selection_set(iid)
        try:
            index = list(self._items).index(iid)
        except ValueError:
            return
        total = max(len(self._items) * self.row_height, 1)
        self._body.yview_moveto(max(0.0, (index * self.row_height) / total))

    def bind(self, sequence: str, func, add=None) -> None:  # noqa: A003
        if sequence == "<<TreeviewSelect>>":
            self._select_callbacks.append(func)
        return None

    def yview(self, *_args) -> None:
        return None

    # ------------------------------------------------------------------ 数据

    def insert(self, _parent, _index, *, iid: str, text: str = "", values=(), **_kw) -> None:
        self._items[iid] = {
            "text": text,
            "values": list(values) if values else [],
        }
        self._last_signature = None
        self._schedule_redraw()

    def delete(self, *iids: str) -> None:
        for iid in iids:
            self._items.pop(iid, None)
            self._action_boxes.pop(iid, None)
            if self._selected == iid:
                self._selected = None
            if self._hover == iid:
                self._hover = None
            if self._hover_action and self._hover_action[0] == iid:
                self._hover_action = None
        self._last_signature = None
        self._schedule_redraw()

    # ------------------------------------------------------------------ 绘制

    def _schedule_redraw(self) -> None:
        if self._redraw_job is not None:
            self.after_cancel(self._redraw_job)
        self._redraw_job = self.after(16, self._redraw)

    def flush_redraw(self) -> None:
        """取消挂起的重绘任务并立即同步绘制（供切页/启动遮罩时序使用）。"""
        if self._redraw_job is not None:
            try:
                self.after_cancel(self._redraw_job)
            except tk.TclError:
                pass
            self._redraw_job = None
        try:
            self._redraw()
        except tk.TclError:
            pass

    def _on_body_configure(self, event) -> None:
        if abs(event.width - self._last_width) < 10:
            return
        self._last_width = event.width
        self._last_signature = None
        self._schedule_redraw()

    def _actions_total_width(self) -> int:
        if not self.actions:
            return 22 if self.show_chevron else 0
        total = 12
        for _key, label_text, _style in self.actions:
            btn_w = max(self._font_btn.measure(label_text) + 20, int(44 * self.scale))
            total += btn_w + 6
        return total

    def _paint_row(self, index: int, iid: str, data: dict, width: int) -> None:
        canvas = self._body
        y = index * self.row_height
        is_selected = iid == self._selected
        is_hover = iid == self._hover
        bg = theme.color(theme.ROW_BG if index % 2 == 0 else theme.ROW_ALT)
        outline = theme.border()
        if is_selected and self.radio:
            bg = theme.color(theme.ROW_SELECTED)
            outline = theme.ACCENT
        elif is_selected and not self.radio and not self.show_chevron:
            bg = theme.color(theme.ROW_SELECTED)
        elif is_hover:
            bg = theme.color(theme.ROW_HOVER)

        tag = f"row:{iid}"
        _rounded_rect(
            canvas,
            4,
            y + 3,
            width - 4,
            y + self.row_height - 3,
            radius=max(int(8 * self.scale), 6),
            fill=bg,
            outline=outline,
            tags=("row", tag),
        )

        text_x = 14
        if self.radio:
            from . import icons

            r = max(int(8 * self.scale), 7)
            cx = max(int(18 * self.scale), 16) + r // 2
            cy = y + self.row_height // 2
            color_hex = theme.ACCENT if is_selected else theme.muted()
            img = icons.radio_icon(
                canvas,
                r * 2,
                selected=is_selected,
                color_hex=color_hex,
            )
            canvas.create_image(cx, cy, image=img, anchor="center", tags=("row", tag))
            text_x = cx + r + int(10 * self.scale)

        right_reserved = self._paint_actions(iid, y, width, tag)
        self._draw_row_text(data, text_x, y, width - right_reserved, tag)

    def _paint_actions(self, iid: str, y: int, width: int, tag: str) -> int:
        canvas = self._body
        middle = y + self.row_height // 2
        if not self.actions:
            self._action_boxes.pop(iid, None)
            if self.show_chevron:
                color = theme.text_color() if iid == self._hover else theme.muted()
                canvas.create_text(
                    width - 16,
                    middle,
                    text="›",
                    anchor="center",
                    fill=color,
                    font=self._font_name,
                    tags=("row", tag),
                )
                return 26
            return 0

        boxes: list[tuple[str, int, int, int, int]] = []
        btn_h = max(int(24 * self.scale), 22)
        y1 = middle - btn_h // 2
        y2 = y1 + btn_h
        right = width - 12
        for key, label_text, style in reversed(self.actions):
            btn_w = max(self._font_btn.measure(label_text) + 18, int(44 * self.scale))
            x2 = right
            x1 = x2 - btn_w
            hovered = self._hover_action == (iid, key)
            if style == "danger":
                fill = "#b91c1c" if hovered else ("#3a2226" if theme.dark() else "#fee2e2")
                outline = "#dc2626" if hovered else ("#5c2b30" if theme.dark() else "#fca5a5")
                fg = "#ffffff" if hovered else ("#f87171" if theme.dark() else "#b91c1c")
            else:
                fill = ("#3b4250" if theme.dark() else "#e5e7eb") if hovered else (
                    "#262b33" if theme.dark() else "#f3f4f6"
                )
                outline = theme.border()
                fg = theme.text_color()
            _rounded_rect(
                canvas,
                x1,
                y1,
                x2,
                y2,
                radius=max(int(6 * self.scale), 5),
                fill=fill,
                outline=outline,
                tags=("row", tag),
            )
            canvas.create_text(
                (x1 + x2) // 2,
                middle,
                text=label_text,
                anchor="center",
                fill=fg,
                font=self._font_btn,
                tags=("row", tag),
            )
            boxes.append((key, x1, y1, x2, y2))
            right = x1 - 6
        boxes.reverse()
        self._action_boxes[iid] = boxes
        return (width - right) + 4

    def _refresh_row(self, iid: str) -> None:
        canvas = self._body
        if iid not in self._items:
            return
        try:
            canvas.delete(f"row:{iid}")
        except tk.TclError:
            return
        index = list(self._items).index(iid)
        width = max(canvas.winfo_width(), 10)
        self._paint_row(index, iid, self._items[iid], width)

    def _redraw(self) -> None:
        self._redraw_job = None
        canvas = self._body
        width = max(canvas.winfo_width(), 10)
        signature = (width, len(self._items), theme.dark())
        if signature == getattr(self, "_last_signature", None):
            for iid in {self._selected, self._hover}:
                if iid:
                    self._refresh_row(iid)
            return
        self._last_signature = signature
        canvas.delete("row")
        self._action_boxes.clear()
        for index, (iid, data) in enumerate(self._items.items()):
            self._paint_row(index, iid, data, width)
        visible = max(canvas.winfo_height(), self.row_height)
        canvas.configure(scrollregion=(0, 0, width, max(len(self._items) * self.row_height, visible)))
        if self._header is not None:
            self._draw_header(width)

    def _column_layout(self, avail_width: int, slots: int) -> list[tuple[int, int]]:
        if slots <= 0 or self.subtitle_mode:
            return []
        base = list(self.column_widths[1:])[:slots]
        needed = []
        for index in range(slots):
            font = self._font_mono if index in self.mono_columns else self._font_value
            longest = 0
            for data in self._items.values():
                values = data["values"]
                if index < len(values):
                    longest = max(longest, font.measure(str(values[index])))
            needed.append(longest + 24)
        widths = [max(b, n) for b, n in zip(base, needed)]
        available = max(avail_width - 170, 120)
        total = sum(widths)
        if total > available:
            factor = available / total
            widths = [max(52, int(item * factor)) for item in widths]
        layout: list[tuple[int, int]] = []
        right = avail_width - 8
        for slot_width in reversed(widths):
            right -= slot_width // 2
            layout.append((right, slot_width))
            right -= slot_width // 2
        layout.reverse()
        return layout

    def _fit_text(self, text: str, font, limit: int) -> str:
        original = text
        while text and font.measure(text) > limit:
            text = text[:-1]
        if text != original:
            text = (text[:-1] + "…") if len(text) > 1 else "…"
        return text

    def _draw_row_text(self, data: dict, x: int, y: int, avail_width: int, tag: str = "row") -> None:
        canvas = self._body
        values = data["values"]
        if self.subtitle_mode:
            limit = max(avail_width - x - 6, 40)
            y_top = y + int(self.row_height * 0.34)
            y_bot = y + int(self.row_height * 0.72)
            canvas.create_text(
                x,
                y_top,
                text=self._fit_text(str(data["text"]), self._font_name, limit),
                anchor="w",
                fill=theme.text_color(),
                font=self._font_name,
                tags=("row", tag),
            )
            sub = str(values[0]) if values else ""
            if sub:
                canvas.create_text(
                    x,
                    y_bot,
                    text=self._fit_text(sub, self._font_sub, limit),
                    anchor="w",
                    fill=theme.muted(),
                    font=self._font_sub,
                    tags=("row", tag),
                )
            return

        middle = y + self.row_height // 2
        slots = max(len(self.column_widths) - 1, 0)
        layout = self._column_layout(avail_width, slots)
        name_limit = (layout[0][0] - layout[0][1] // 2 - x - 10) if layout else avail_width - x - 10
        canvas.create_text(
            x,
            middle,
            text=self._fit_text(str(data["text"]), self._font_name, max(name_limit, 40)),
            anchor="w",
            fill=theme.text_color(),
            font=self._font_name,
            tags=("row", tag),
        )
        for index, value in enumerate(values[:slots]):
            center, slot_width = layout[index]
            font = self._font_mono if index in self.mono_columns else self._font_value
            canvas.create_text(
                center,
                middle,
                text=self._fit_text(str(value), font, max(slot_width - 10, 30)),
                anchor="center",
                fill=theme.muted(),
                font=font,
                tags=("row", tag),
            )

    def _draw_header(self, width: int | None = None) -> None:
        if self._header is None:
            return
        canvas = self._header
        width = width or max(canvas.winfo_width(), 10)
        canvas.delete("all")
        bg = theme.color(self._surface_token)
        canvas.create_rectangle(
            0, 0, width, canvas.winfo_height(), fill=bg, outline=bg
        )
        middle = canvas.winfo_height() // 2
        if self.radio:
            r = max(int(8 * self.scale), 7)
            cx = max(int(18 * self.scale), 16) + r // 2
            text_x = cx + r + int(10 * self.scale)
        else:
            text_x = 14
        canvas.create_text(
            text_x,
            middle,
            text=self.headers[0] if self.headers else "",
            anchor="w",
            fill=theme.muted(),
            font=self._font_header,
        )
        if self.subtitle_mode:
            return
        avail_width = width - self._actions_total_width()
        slots = max(len(self.column_widths) - 1, 0)
        layout = self._column_layout(avail_width, slots)
        for index, title in enumerate(self.headers[1 : slots + 1]):
            center, slot_width = layout[index]
            canvas.create_text(
                center,
                middle,
                text=self._fit_text(title, self._font_header, max(slot_width - 8, 30)),
                anchor="center",
                fill=theme.muted(),
                font=self._font_header,
            )

    # ------------------------------------------------------------------ 交互

    def _row_at(self, event_y: int) -> str | None:
        if self.row_height <= 0:
            return None
        y = self._body.canvasy(event_y)
        index = int(y // self.row_height)
        items = list(self._items)
        if 0 <= index < len(items):
            return items[index]
        return None

    def _action_at(self, iid: str | None, event_x: int, event_y: int) -> str | None:
        if iid is None:
            return None
        cx = self._body.canvasx(event_x)
        cy = self._body.canvasy(event_y)
        for key, x1, y1, x2, y2 in self._action_boxes.get(iid, ()):
            if x1 <= cx <= x2 and y1 <= cy <= y2:
                return key
        return None

    def _on_click(self, event) -> None:
        iid = self._row_at(event.y)
        if iid is None:
            return
        action = self._action_at(iid, event.x, event.y)
        if action is not None and self.on_action is not None:
            self.on_action(iid, action)
            return
        self.selection_set(iid)
        if self.on_row is not None:
            self.on_row(iid)

    def _on_double(self, event) -> None:
        iid = self._row_at(event.y)
        if iid is None:
            return
        if self._action_at(iid, event.x, event.y) is not None:
            return
        if self.on_double is not None:
            self.on_double(iid)

    def _on_motion(self, event) -> None:
        iid = self._row_at(event.y)
        action = self._action_at(iid, event.x, event.y)
        new_act = (iid, action) if (iid and action) else None
        changed_rows: set[str] = set()
        if iid != self._hover:
            if self._hover:
                changed_rows.add(self._hover)
            self._hover = iid
            if iid:
                changed_rows.add(iid)
        if new_act != self._hover_action:
            if self._hover_action:
                changed_rows.add(self._hover_action[0])
            self._hover_action = new_act
            if new_act:
                changed_rows.add(new_act[0])
        try:
            self._body.configure(cursor="hand2" if (new_act or iid) else "")
        except tk.TclError:
            pass
        for target in changed_rows:
            self._refresh_row(target)

    def _on_leave(self, _event=None) -> None:
        changed: set[str] = set()
        if self._hover:
            changed.add(self._hover)
            self._hover = None
        if self._hover_action:
            changed.add(self._hover_action[0])
            self._hover_action = None
        try:
            self._body.configure(cursor="")
        except tk.TclError:
            pass
        for target in changed:
            self._refresh_row(target)

    def _scroll_rows(self, rows: int) -> None:
        self._body.yview_scroll(rows * self.row_height, "units")

    def _on_wheel(self, event) -> None:
        if not event.delta:
            return
        notches = -1 if event.delta > 0 else 1
        self._scroll_rows(notches * 3)

    def _apply_selection(self, iid: str) -> None:
        previous = self._selected
        self._selected = iid
        for target in (previous, iid):
            if target:
                self._refresh_row(target)
        for callback in list(self._select_callbacks):
            try:
                callback(None)
            except Exception:  # noqa: BLE001 - 回调出错不影响选择
                pass
