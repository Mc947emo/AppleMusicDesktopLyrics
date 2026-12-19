# -*- coding: utf-8 -*-
"""桌面歌词悬浮窗：透明、无边框、置顶、可拖动、可鼠标穿透。"""
import bisect
import ctypes
import time

from PySide6.QtCore import Qt, QTimer, QRectF, QPointF, Signal
from PySide6.QtGui import (QColor, QCursor, QFont, QFontMetrics, QFontMetricsF, QPainter,
                           QPainterPath, QPen)
from PySide6.QtWidgets import QApplication, QWidget

FONT_FAMILY = "Microsoft YaHei UI"

C_BASE = QColor(255, 255, 255, 130)      # 当前行：还没唱到的字
C_HILITE = QColor(255, 255, 255, 255)    # 当前行：已经唱到的字
C_NEXT = QColor(255, 255, 255, 172)      # 下一行
C_TRANS = QColor(255, 255, 255, 215)     # 翻译
C_DIM = QColor(255, 255, 255, 195)       # 提示文字
C_HEADER = QColor(255, 255, 255, 230)    # 顶部「歌名 · 歌手」
C_PILL_BG = QColor(18, 18, 22, 178)      # 悬停控制条底色
C_PILL_HOVER = QColor(255, 255, 255, 46)
C_ICON = QColor(255, 255, 255, 242)

GWL_EXSTYLE = -20
WS_EX_TRANSPARENT = 0x00000020
WS_EX_LAYERED = 0x00080000

MODE_TEXT = {
    "idle": "♪ 等待 Apple Music 播放…",
    "loading": "♪ 正在加载歌词…",
    "notfound": "♪ 暂无歌词",
    "error": "♪ 歌词获取失败（网络）",
}


class LyricsWindow(QWidget):
    track_changed = Signal(str, str, int)   # 歌名, 歌手, 时长(ms)
    menu_requested = Signal()
    settings_dirty = Signal()
    lock_toggled = Signal(bool)
    font_step = Signal(int)
    control_clicked = Signal(str)   # "prev" / "toggle" / "next"（鼠标悬停迷你控制条）

    def __init__(self, settings: dict, parent=None):
        super().__init__(parent)
        self.settings = settings
        self._locked = bool(settings.get("locked", False))

        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
        self.setWindowTitle("Apple Music 桌面歌词")

        self._found = False
        self._status = "none"
        self._title = ""
        self._artist = ""
        self._duration_ms = 0.0
        self._anchor_ms = 0.0
        self._anchor_t = time.monotonic()
        self._offset_ms = 0
        self._clock = None   # InternalClock；提供 get_position_ms()，None 时回退 SMTC 估计

        self._mode = "idle"      # idle / loading / notfound / error / ready
        # 每行: [start_ms, end_ms, text, trans, words_or_None]
        # words: [[word_start_ms, word_end_ms, 文本], ...]（QRC 逐字时间轴；逐行 LRC 源为 None）
        self._lines: list[list] = []
        self._times: list[int] = []

        self._drag_offset = None
        self._moved = False

        # 悬停迷你控制条状态
        self._hover = False
        self._hover_btn = -1
        self._pressed_btn = None
        self.setMouseTracking(True)

        self._apply_flags()
        self._relayout()

        self._timer = QTimer(self)
        self._timer.setInterval(40)   # 25 fps
        self._timer.timeout.connect(self._tick)
        self._timer.start()

        # 悬停检测不能靠 enter/leave：分层窗口的透明像素不接收鼠标事件，指针从文字移向底部控制条
        # 穿过空白区域时会触发 leave 导致控制条消失。改为定时用全局光标位置判断是否在窗口矩形内。
        self._hover_timer = QTimer(self)
        self._hover_timer.setInterval(40)
        self._hover_timer.timeout.connect(self._poll_hover)
        self._hover_timer.start()

    # ------------------------------------------------------------ 窗口标志 / 穿透

    def _apply_flags(self):
        flags = (Qt.WindowType.FramelessWindowHint
                 | Qt.WindowType.WindowStaysOnTopHint
                 | Qt.WindowType.Tool
                 | Qt.WindowType.WindowDoesNotAcceptFocus)
        if self._locked:
            flags |= Qt.WindowType.WindowTransparentForInput
        self.setWindowFlags(flags)

    def _apply_click_through(self, locked: bool):
        """双保险：直接给 HWND 设 WS_EX_TRANSPARENT，确保鼠标真正穿透到下层窗口。"""
        try:
            hwnd = int(self.winId())
            user32 = ctypes.windll.user32
            ex = user32.GetWindowLongW(hwnd, GWL_EXSTYLE)
            if locked:
                ex |= WS_EX_TRANSPARENT | WS_EX_LAYERED
            else:
                ex &= ~WS_EX_TRANSPARENT
            user32.SetWindowLongW(hwnd, GWL_EXSTYLE, ex)
        except Exception:
            pass

    def set_locked(self, locked: bool):
        locked = bool(locked)
        if locked:
            self._hover = False
            self._hover_btn = -1
            self._pressed_btn = None
            try:
                self.unsetCursor()
            except Exception:
                pass
        if locked == self._locked:
            self._apply_click_through(locked)
            return
        self._locked = locked
        self.settings["locked"] = locked
        was_visible = self.isVisible()
        self._apply_flags()
        if was_visible:
            self.show()
        self._apply_click_through(locked)

    # ------------------------------------------------------------ 尺寸 / 位置

    def _fs(self) -> int:
        return int(self.settings.get("font_size", 36))

    def _calc_size(self):
        scr = self.screen() or QApplication.primaryScreen()
        avail = scr.availableGeometry()
        w = max(640, min(1400, avail.width() - 160))
        fs = self._fs()
        cur_h = int(fs * 1.42)
        trans_h = int(fs * 0.50 * 1.5)
        next_h = int(fs * 0.62 * 1.42)
        gap1 = int(fs * 0.24)
        gap2 = int(fs * 0.26)
        header_block = 0
        if self.settings.get("show_header", True):
            hdr_px = max(13, int(fs * 0.50))
            header_block = int(hdr_px * 1.5) + int(fs * 0.22)
        h = 26 + header_block + cur_h + gap1 + trans_h + gap2 + next_h + 26
        return w, h

    def _relayout(self):
        w, h = self._calc_size()
        if self.width() != w or self.height() != h:
            self.setFixedSize(w, h)
            self._clamp_to_screen()

    def _clamp_to_screen(self):
        """窗口变高（加歌名行/调字号）后别把底部顶出屏幕。"""
        try:
            if not self.isVisible():
                return
            g = self.frameGeometry()
            scr = self.screen() or QApplication.primaryScreen()
            a = scr.availableGeometry()
            nx, ny = g.x(), g.y()
            if ny + g.height() > a.bottom() + 1:
                ny = a.bottom() + 1 - g.height()
            if ny < a.top():
                ny = a.top()
            if nx + g.width() > a.right() + 1:
                nx = a.right() + 1 - g.width()
            if nx < a.left():
                nx = a.left()
            if (nx, ny) != (g.x(), g.y()):
                self.move(nx, ny)
                self.settings["x"] = nx
                self.settings["y"] = ny
        except Exception:
            pass

    def relayout(self):
        self._relayout()
        self.update()

    def _pos_on_some_screen(self, x: int, y: int, w: int, h: int) -> bool:
        for scr in QApplication.screens():
            g = scr.availableGeometry()
            if g.intersects(QRectF(x, y, w, h).toRect()):
                return True
        return False

    def place_initial(self, force_default: bool = False):
        w, h = self._calc_size()
        ag = QApplication.primaryScreen().availableGeometry()
        x = self.settings.get("x")
        y = self.settings.get("y")
        if (force_default or x is None or y is None
                or not self._pos_on_some_screen(int(x), int(y), w, h)):
            x = ag.x() + (ag.width() - w) // 2
            y = ag.bottom() - h - 36
        self.move(int(x), int(y))
        # 新版本界面变高后，别让窗口底部落到屏幕外
        g = self.frameGeometry()
        scr = self.screen() or QApplication.primaryScreen()
        a = scr.availableGeometry()
        nx, ny = g.x(), g.y()
        if ny + g.height() > a.bottom() + 1:
            ny = a.bottom() + 1 - g.height()
        if ny < a.top():
            ny = a.top()
        if nx + g.width() > a.right() + 1:
            nx = a.right() + 1 - g.width()
        if nx < a.left():
            nx = a.left()
        if (nx, ny) != (g.x(), g.y()):
            self.move(nx, ny)
        g = self.frameGeometry()
        self.settings["x"] = g.x()
        self.settings["y"] = g.y()

    def reset_position(self):
        self.place_initial(force_default=True)
        self.settings_dirty.emit()

    # ------------------------------------------------------------ 状态输入

    def current_key(self):
        return self._title, self._artist

    def duration_ms(self) -> float:
        return self._duration_ms

    def set_offset_ms(self, ms) -> None:
        """当前歌曲的歌词偏移（毫秒，正数=歌词提前）。"""
        try:
            self._offset_ms = int(ms)
        except Exception:
            self._offset_ms = 0
        self.update()

    def offset_ms(self) -> int:
        return int(self._offset_ms)

    def set_loading(self):
        self._lines = []
        self._times = []
        self._mode = "loading"
        self.update()

    @staticmethod
    def _normalize_lines(raw_lines):
        """兼容两种格式：
        - 新版 dict：{"t", "e", "text", "tr", "w"}
        - 旧版 list：[start_ms, text, trans]
        统一成 [start_ms, end_ms, text, trans, words_or_None]。"""
        out: list[list] = []
        for item in raw_lines or []:
            if isinstance(item, dict):
                try:
                    t = int(item.get("t", 0) or 0)
                    e = int(item.get("e", 0) or 0)
                except Exception:
                    continue
                text = str(item.get("text", "") or "")
                tr = str(item.get("tr", "") or "")
                words = None
                raw_w = item.get("w")
                if isinstance(raw_w, list) and raw_w:
                    words = []
                    for w in raw_w:
                        if isinstance(w, (list, tuple)) and len(w) >= 3 and str(w[2]):
                            try:
                                words.append([int(w[0]), int(w[1]), str(w[2])])
                            except Exception:
                                continue
                    words.sort(key=lambda x: (x[0], x[1]))
                    if not words:
                        words = None
            elif isinstance(item, (list, tuple)) and len(item) >= 2:
                try:
                    t = int(item[0])
                except Exception:
                    continue
                e = 0
                text = str(item[1])
                tr = str(item[2]) if len(item) > 2 and item[2] else ""
                words = None
            else:
                continue
            if not text and not words:
                continue
            out.append([t, e, text, tr, words])

        for i, ln in enumerate(out):
            if ln[1] <= ln[0]:
                nxt_t = out[i + 1][0] if i + 1 < len(out) else 0
                ln[1] = nxt_t if nxt_t > ln[0] else ln[0] + 4000
        return out

    def set_lyrics(self, data):
        if not isinstance(data, dict) or data.get("error"):
            self._lines = []
            self._times = []
            self._mode = "error"
        elif data.get("lines"):
            lines = self._normalize_lines(data["lines"])
            if lines:
                self._lines = lines
                self._times = [x[0] for x in lines]
                self._mode = "ready"
            else:
                self._lines = []
                self._times = []
                self._mode = "notfound"
        else:
            self._lines = []
            self._times = []
            self._mode = "notfound"
        self.update()

    def apply_state(self, st: dict):
        if not st.get("found"):
            if self._found or self._title or self._mode != "idle":
                self._found = False
                self._status = "none"
                self._title = ""
                self._artist = ""
                self._lines = []
                self._times = []
                self._mode = "idle"
                self._relayout()
                self.update()
            return

        title = (st.get("title", "") or "").strip()
        artist = (st.get("artist", "") or "").strip()
        status = st.get("status", "")

        # Apple Music 开着但没在放歌时，SMTC 可能只给出空标题
        if not title:
            if self._found or self._title or self._mode != "idle":
                self._found = False
                self._status = "none"
                self._title = ""
                self._artist = ""
                self._lines = []
                self._times = []
                self._mode = "idle"
                self._relayout()
                self.update()
            return

        if (title, artist) != (self._title, self._artist) or not self._found:
            self._found = True
            self._title, self._artist = title, artist
            self._status = status
            self._duration_ms = float(st.get("duration_ms", 0.0) or 0.0)
            self._anchor_ms = float(st.get("position_ms", 0.0))
            self._anchor_t = float(st.get("ts", time.monotonic()))
            self._lines = []
            self._times = []
            self._mode = "loading"
            self.update()
            self.track_changed.emit(title, artist, int(self._duration_ms))
            return

        self._status = status
        dur = float(st.get("duration_ms", 0.0) or 0.0)
        if dur > 0:
            self._duration_ms = dur
        self._anchor_ms = float(st.get("position_ms", 0.0))
        self._anchor_t = float(st.get("ts", time.monotonic()))
        self.update()

    # ------------------------------------------------------------ 时间同步

    def set_clock_source(self, clock):
        """设置 Apple Music 内部时钟源（amclock.InternalClock）。"""
        self._clock = clock

    def _pos_ms(self) -> float:
        pos = None
        if self._clock is not None:
            try:
                pos = self._clock.get_position_ms()
            except Exception:
                pos = None
        if pos is None:
            pos = self._anchor_ms
            if self._status == "playing":
                pos += (time.monotonic() - self._anchor_t) * 1000.0
        pos += float(self._offset_ms)
        if pos < 0:
            pos = 0.0
        return pos

    def _tick(self):
        if self._mode == "ready" and self.isVisible() and self._status == "playing":
            self.update()

    # ------------------------------------------------------------ 绘制

    def _fit_font(self, text: str, px: int, weight: QFont.Weight, max_w: float):
        font = QFont(FONT_FAMILY)
        font.setWeight(weight)
        font.setPixelSize(int(px))
        fm = QFontMetricsF(font)
        while px > 13 and fm.horizontalAdvance(text) > max_w:
            px -= 2
            font.setPixelSize(int(px))
            fm = QFontMetricsF(font)
        if fm.horizontalAdvance(text) > max_w:
            text = QFontMetrics(font).elidedText(text, Qt.TextElideMode.ElideRight, int(max_w))
            fm = QFontMetricsF(font)
        return text, font, fm

    def _draw_text(self, p: QPainter, text: str, font: QFont, cx: float, top: float,
                   base: QColor, hilite: QColor | None = None, progress: float = 0.0,
                   stroke: float | None = None, outline_alpha: int = 205):
        fm = QFontMetricsF(font)
        tw = fm.horizontalAdvance(text)
        th = fm.height()
        x = cx - tw / 2.0
        path = QPainterPath()
        path.addText(x, top + fm.ascent(), font, text)

        sw = stroke if stroke is not None else max(3.0, font.pixelSize() * 0.13)
        pen = QPen(QColor(0, 0, 0, outline_alpha), sw, Qt.PenStyle.SolidLine,
                   Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin)
        p.setPen(pen)
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.drawPath(path)

        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(base)
        p.drawPath(path)

        if hilite is not None and progress > 0.0:
            p.save()
            p.setClipRect(QRectF(x - 2, top - 2, (tw + 4) * min(1.0, progress), th + 4))
            p.setBrush(hilite)
            p.drawPath(path)
            p.restore()
        return tw, th

    def _draw_word_line(self, p: QPainter, words, font: QFont, cx: float, top: float,
                        pos_ms: float, stroke: float | None = None, outline_alpha: int = 205):
        """逐字/逐词卡拉OK：按每个字(词)自己的起止时间算出高亮边界，像 QQ 音乐桌面歌词那样逐字点亮。"""
        text = "".join(w[2] for w in words)
        if not text:
            return
        fm = QFontMetricsF(font)
        tw = fm.horizontalAdvance(text)
        th = fm.height()
        x = cx - tw / 2.0
        path = QPainterPath()
        path.addText(x, top + fm.ascent(), font, text)

        sw = stroke if stroke is not None else max(3.0, font.pixelSize() * 0.13)
        pen = QPen(QColor(0, 0, 0, outline_alpha), sw, Qt.PenStyle.SolidLine,
                   Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin)
        p.setPen(pen)
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.drawPath(path)

        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(C_BASE)
        p.drawPath(path)

        # 计算高亮边界：pos 落在哪个字(词)里，就按该字(词)的起止时间做线性插值
        boundary_w = 0.0
        prefix = ""
        for ws, we, wtxt in words:
            next_prefix = prefix + wtxt
            a0 = fm.horizontalAdvance(prefix)
            a1 = fm.horizontalAdvance(next_prefix)
            if pos_ms >= we:
                boundary_w = a1
                prefix = next_prefix
                continue
            if pos_ms > ws and we > ws:
                boundary_w = a0 + (a1 - a0) * min(1.0, (pos_ms - ws) / float(we - ws))
            else:
                boundary_w = a0
            break

        if boundary_w > 0.5:
            p.save()
            p.setClipRect(QRectF(x - 2, top - 2, boundary_w + 4, th + 4))
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(C_HILITE)
            p.drawPath(path)
            p.restore()

    def _header_text(self) -> str:
        """顶部常驻文字：歌名 · 歌手（SMTC 的 artist 形如「周杰伦 — 专辑」，只取歌手部分）。"""
        title = (self._title or "").strip()
        artist = (self._artist or "").strip()
        if artist:
            artist = artist.split(" — ")[0].strip() or artist
        if title and artist:
            return f"{title} · {artist}"
        return title or artist

    def paintEvent(self, ev):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        p.setRenderHint(QPainter.RenderHint.TextAntialiasing, True)
        w, h = self.width(), self.height()
        fs = self._fs()
        cx = w / 2.0
        max_w = w - 56

        # 顶部常驻「歌名 · 歌手」
        show_header = bool(self.settings.get("show_header", True))
        hdr_px = max(13, int(fs * 0.50))
        hdr_gap = int(fs * 0.22) if show_header else 0
        hdr_text = hdr_font = hdr_fm = None
        if show_header:
            ht = self._header_text()
            if ht:
                hdr_text, hdr_font, hdr_fm = self._fit_font(ht, hdr_px, QFont.Weight.DemiBold, max_w)
        head_block = (hdr_fm.height() + hdr_gap) if hdr_text is not None else 0

        if self._mode != "ready":
            text = MODE_TEXT.get(self._mode, "♪")
            if self._mode == "notfound" and self._title:
                text = f"♪ 暂无歌词 · {self._title}"
            text, font, fm = self._fit_font(text, max(16, int(fs * 0.60)), QFont.Weight.DemiBold, max_w)
            total = head_block + fm.height()
            y = max(6.0, (h - total) / 2.0)
            if hdr_text is not None:
                self._draw_text(p, hdr_text, hdr_font, cx, y, C_HEADER,
                                stroke=max(2.2, hdr_px * 0.10), outline_alpha=165)
                y += hdr_fm.height() + hdr_gap
            self._draw_text(p, text, font, cx, y, C_DIM,
                            stroke=max(3.0, fs * 0.075), outline_alpha=185)
            self._draw_controls_if_hover(p)
            return

        lines = self._lines
        pos = self._pos_ms()
        idx = bisect.bisect_right(self._times, pos) - 1
        if idx < 0 and lines:
            idx = 0      # 前奏、第一行还没开始：把第一行作为当前行（未高亮）+ 第二行作为下一行
        cur = lines[idx] if 0 <= idx < len(lines) else None
        nxt = lines[idx + 1] if 0 <= idx + 1 < len(lines) else None

        progress = 0.0
        if cur is not None:
            start = cur[0]
            if idx + 1 < len(lines):
                end = lines[idx + 1][0]
            else:
                end = cur[1] if cur[1] > start else max(start + 4000, int(self._duration_ms or 0))
            if end <= start:
                end = start + 4000
            progress = max(0.0, min(1.0, (pos - start) / float(end - start)))

        cur_words = cur[4] if cur is not None else None
        if cur is None:
            cur_full = "♪"
        elif cur_words:
            cur_full = "".join(w[2] for w in cur_words) or cur[2]
        else:
            cur_full = cur[2]
        trans_text = (cur[3] if (cur and self.settings.get("show_translation", True)) else "") or ""
        next_text = nxt[2] if nxt else ""

        cur_text, cur_font, cur_fm = self._fit_font(cur_full, fs, QFont.Weight.Bold, max_w)
        cur_h = cur_fm.height()
        use_words = bool(cur is not None and cur_words and cur_text == cur_full)

        trans_font = trans_fm = None
        if trans_text:
            trans_text, trans_font, trans_fm = self._fit_font(
                trans_text, max(14, int(fs * 0.48)), QFont.Weight.DemiBold, max_w)
        next_font = next_fm = None
        if next_text:
            next_text, next_font, next_fm = self._fit_font(
                next_text, max(14, int(fs * 0.60)), QFont.Weight.DemiBold, max_w)

        trans_h = trans_fm.height() if trans_fm else 0
        next_h = next_fm.height() if next_fm else 0
        gap1 = int(fs * 0.24) if trans_text else 0
        gap2 = int(fs * 0.26) if next_text else 0
        total = head_block + cur_h + gap1 + trans_h + gap2 + next_h
        y = max(6.0, (h - total) / 2.0)

        if hdr_text is not None:
            self._draw_text(p, hdr_text, hdr_font, cx, y, C_HEADER,
                            stroke=max(2.2, hdr_px * 0.10), outline_alpha=165)
            y += hdr_fm.height() + hdr_gap

        # 当前行：QRC 逐字源按每个字/词的时间逐字高亮；逐行 LRC 源退回整行线性填充
        if use_words:
            self._draw_word_line(p, cur_words, cur_font, cx, y, pos)
        else:
            self._draw_text(
                p, cur_text, cur_font, cx, y,
                C_HILITE if cur is None else C_BASE,
                hilite=C_HILITE if cur is not None else None,
                progress=progress,
            )
        y += cur_h + gap1

        if trans_text:
            self._draw_text(p, trans_text, trans_font, cx, y, C_TRANS,
                            stroke=max(2.5, fs * 0.085), outline_alpha=170)
            y += trans_h + gap2

        if next_text:
            self._draw_text(p, next_text, next_font, cx, y, C_NEXT,
                            stroke=max(2.5, fs * 0.60 * 0.12), outline_alpha=175)

        self._draw_controls_if_hover(p)

    # ------------------------------------------------------------ 悬停迷你控制条

    CTRL_W = 32.0
    CTRL_H = 26.0
    CTRL_GAP = 4.0
    CTRL_PAD = 6.0

    def _ctrl_layout(self):
        total_w = self.CTRL_PAD * 2 + self.CTRL_W * 3 + self.CTRL_GAP * 2
        x0 = (self.width() - total_w) / 2.0
        y0 = self.height() - self.CTRL_H - 5.0
        pill = QRectF(x0, y0, total_w, self.CTRL_H)
        rects = [QRectF(x0 + self.CTRL_PAD + i * (self.CTRL_W + self.CTRL_GAP), y0, self.CTRL_W, self.CTRL_H)
                 for i in range(3)]
        return pill, rects

    def _ctrl_visible(self) -> bool:
        # 解锁状态下、鼠标悬停在歌词窗口内才显示
        return bool(self._hover and not self._locked)

    def _hit_ctrl(self, pos) -> int:
        if not self._ctrl_visible():
            return -1
        _, rects = self._ctrl_layout()
        for i, r in enumerate(rects):
            if r.contains(pos):
                return i
        return -1

    def _draw_controls_if_hover(self, p: QPainter):
        if not self._ctrl_visible():
            return
        pill, rects = self._ctrl_layout()
        p.save()
        p.setPen(QPen(QColor(255, 255, 255, 26), 1))
        p.setBrush(C_PILL_BG)
        p.drawRoundedRect(pill, pill.height() / 2.0, pill.height() / 2.0)
        p.setPen(Qt.PenStyle.NoPen)
        for i, r in enumerate(rects):
            if i == self._hover_btn or i == self._pressed_btn:
                p.setBrush(C_PILL_HOVER)
                p.drawRoundedRect(r.adjusted(1, 0, -1, 0), 11, 11)
            self._draw_ctrl_icon(p, i, r)
        p.restore()

    def _draw_ctrl_icon(self, p: QPainter, idx: int, r: QRectF):
        cx, cy = r.center().x(), r.center().y()
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(C_ICON)
        if idx == 1 and self._status == "playing":
            # 暂停：两条竖条
            p.drawRoundedRect(QRectF(cx - 6.5, cy - 6.5, 4.2, 13.0), 1.2, 1.2)
            p.drawRoundedRect(QRectF(cx + 2.3, cy - 6.5, 4.2, 13.0), 1.2, 1.2)
            return
        path = QPainterPath()
        if idx == 1:        # 播放
            path.moveTo(cx - 4.2, cy - 6.8)
            path.lineTo(cx - 4.2, cy + 6.8)
            path.lineTo(cx + 7.2, cy)
            path.closeSubpath()
        elif idx == 0:      # 上一首
            p.drawRoundedRect(QRectF(cx - 8.6, cy - 6.0, 2.4, 12.0), 1.0, 1.0)
            path.moveTo(cx + 6.6, cy - 6.4)
            path.lineTo(cx + 6.6, cy + 6.4)
            path.lineTo(cx - 4.4, cy)
            path.closeSubpath()
        else:               # 下一首
            path.moveTo(cx - 6.6, cy - 6.4)
            path.lineTo(cx - 6.6, cy + 6.4)
            path.lineTo(cx + 4.4, cy)
            path.closeSubpath()
            p.drawRoundedRect(QRectF(cx + 6.2, cy - 6.0, 2.4, 12.0), 1.0, 1.0)
        p.setBrush(C_ICON)
        p.drawPath(path)

    # ------------------------------------------------------------ 鼠标交互

    def _poll_hover(self):
        """用全局光标坐标判断悬停（透明区域收不到 enter/leave，这样从歌词移到控制条不会消失）。"""
        try:
            if self._locked or not self.isVisible():
                if self._hover:
                    self._hover = False
                    self._hover_btn = -1
                    self._pressed_btn = None
                    self.update()
                return
            pos = self.mapFromGlobal(QCursor.pos())
            inside = self.rect().contains(pos)
            if inside != self._hover:
                self._hover = inside
                if not inside:
                    self._hover_btn = -1
                    self._pressed_btn = None
                    try:
                        self.unsetCursor()
                    except Exception:
                        pass
                self.update()
            btn = self._hit_ctrl(QPointF(pos)) if inside else -1
            if btn != self._hover_btn:
                self._hover_btn = btn
                if btn >= 0:
                    self.setCursor(Qt.CursorShape.PointingHandCursor)
                else:
                    self.unsetCursor()
                self.update()
        except Exception:
            pass

    def mousePressEvent(self, e):
        if e.button() == Qt.MouseButton.LeftButton:
            btn = self._hit_ctrl(e.position())
            if btn >= 0:
                self._pressed_btn = btn
                self.update()
                e.accept()
                return
            self._drag_offset = e.globalPosition().toPoint() - self.frameGeometry().topLeft()
            self._moved = False
            e.accept()
        elif e.button() == Qt.MouseButton.RightButton:
            self.menu_requested.emit()
            e.accept()

    def mouseMoveEvent(self, e):
        if self._drag_offset is not None and (e.buttons() & Qt.MouseButton.LeftButton):
            self.move(e.globalPosition().toPoint() - self._drag_offset)
            self._moved = True
            e.accept()
            return
        btn = self._hit_ctrl(e.position())
        if btn != self._hover_btn:
            self._hover_btn = btn
            if btn >= 0:
                self.setCursor(Qt.CursorShape.PointingHandCursor)
            else:
                self.unsetCursor()
            self.update()
        super().mouseMoveEvent(e)

    def mouseReleaseEvent(self, e):
        if e.button() == Qt.MouseButton.LeftButton and self._pressed_btn is not None:
            btn = self._pressed_btn
            self._pressed_btn = None
            if self._hit_ctrl(e.position()) == btn:
                self.control_clicked.emit(("prev", "toggle", "next")[btn])
            self.update()
            e.accept()
            return
        if e.button() == Qt.MouseButton.LeftButton and self._drag_offset is not None:
            self._drag_offset = None
            if self._moved:
                g = self.frameGeometry()
                self.settings["x"] = g.x()
                self.settings["y"] = g.y()
                self.settings_dirty.emit()
            e.accept()

    def mouseDoubleClickEvent(self, e):
        if e.button() == Qt.MouseButton.LeftButton:
            if self._hit_ctrl(e.position()) >= 0:
                e.accept()
                return
            self.lock_toggled.emit(not self._locked)
            e.accept()

    def wheelEvent(self, e):
        if e.modifiers() & Qt.KeyboardModifier.ControlModifier:
            self.font_step.emit(2 if e.angleDelta().y() > 0 else -2)
            e.accept()
        else:
            e.ignore()