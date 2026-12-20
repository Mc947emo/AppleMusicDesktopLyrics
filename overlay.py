# -*- coding: utf-8 -*-
"""桌面歌词悬浮窗：透明、无边框、置顶、可拖动、可鼠标穿透。"""
import bisect
import ctypes
import logging
import time

from PySide6.QtCore import Qt, QTimer, QRectF, QPointF, QEvent, Signal
from PySide6.QtGui import (QColor, QCursor, QFont, QFontMetrics, QFontMetricsF, QPainter,
                           QPainterPath, QPen, QPixmap)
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
HWND_TOPMOST = -1
SWP_NOSIZE = 0x0001
SWP_NOMOVE = 0x0002
SWP_NOACTIVATE = 0x0010
SWP_NOOWNERZORDER = 0x0200

MODE_TEXT = {
    "idle": "♪ 等待 Apple Music 播放…",
    "loading": "♪ 正在加载歌词…",
    "notfound": "♪ 暂无歌词",
    "error": "♪ 歌词获取失败（网络）",
}

# 前奏/间奏超过这个时长就显示 •••，避免句间 0.3s 的换气空隙也闪出间奏符号
INTERLUDE_GAP_MS = 1500.0


class LyricsWindow(QWidget):
    track_changed = Signal(str, str, int, str)   # 歌名, 歌手, 时长(ms), 专辑
    menu_requested = Signal()
    settings_dirty = Signal()
    lock_toggled = Signal(bool)
    font_step = Signal(int)
    control_clicked = Signal(str)   # "prev" / "toggle" / "next"（鼠标悬停迷你控制条）

    def __init__(self, settings: dict, parent=None):
        super().__init__(parent)
        self.settings = settings
        self._locked = bool(settings.get("locked", False))
        self._force_topmost = bool(settings.get("force_topmost", True))

        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
        self.setWindowTitle("Apple Music 桌面歌词")

        self._found = False
        self._status = "none"
        self._title = ""
        self._artist = ""
        self._album = ""
        self._duration_ms = 0.0
        self._anchor_ms = 0.0
        self._anchor_t = time.monotonic()
        self._offset_ms = 0
        self._clock = None   # InternalClock；提供 get_position_ms()，None 时回退 SMTC 估计

        self._mode = "idle"      # idle / loading / notfound / error / ready
        # 每行 dict：{t, e, text, tr, w, bg, agent, role}
        # w: [[word_start_ms, word_end_ms, 文本], ...]（QRC/TTML 逐字时间轴；逐行 LRC 源为 None）
        # bg=True 为背景和声；agent/role 标记合唱声部；时间重叠时同时显示两行
        self._lines: list[dict] = []
        self._times: list[int] = []
        self._has_overlap = False
        # 下一首歌信息（最后一句唱完后显示）：_next_none=True 表示队列已没有下一首
        self._next_title = ""
        self._next_artist = ""
        self._next_none = False
        # 绘制缓存：字体排版、逐字前缀宽度、每行描边/高亮位图，避免每帧重复光栅化 QPainterPath
        self._fit_cache: dict = {}
        self._word_cache: dict = {}
        self._text_art_cache: dict = {}

        self._drag_offset = None
        self._moved = False

        # 悬停迷你控制条状态
        self._hover = False
        self._hover_btn = -1
        self._pressed_btn = None
        self.setMouseTracking(True)

        # 分辨率 / 缩放变化恢复与绘制看门狗
        self._last_paint_t = time.monotonic()
        self._last_recover_t = 0.0
        self._connected_screens: set[int] = set()
        self._app_signals_hooked = False
        self._window_hooked = False
        self._rebuilding_surface = False
        self._display_timer = QTimer(self)
        self._display_timer.setSingleShot(True)
        self._display_timer.setInterval(300)
        self._display_timer.timeout.connect(self._on_display_changed)

        self._apply_flags()
        self._relayout()
        self._hook_display_signals()

        self._timer = QTimer(self)
        self._timer.setTimerType(Qt.TimerType.PreciseTimer)
        self._timer.setInterval(16)   # 约 60 fps（流畅逐字扫光）
        self._timer.timeout.connect(self._tick)
        self._timer.start()

        # 悬停检测不能靠 enter/leave：分层窗口的透明像素不接收鼠标事件，指针从文字移向底部控制条
        # 穿过空白区域时会触发 leave 导致控制条消失。改为定时用全局光标位置判断是否在窗口矩形内。
        self._hover_timer = QTimer(self)
        self._hover_timer.setInterval(40)
        self._hover_timer.timeout.connect(self._poll_hover)
        self._hover_timer.start()

        # 强制置顶：新开的置顶窗口可能盖住歌词，定时把歌词窗重新提到 topmost 最前
        self._topmost_timer = QTimer(self)
        self._topmost_timer.setInterval(250)
        self._topmost_timer.timeout.connect(self._enforce_topmost)
        if self._force_topmost:
            self._topmost_timer.start()

    # ------------------------------------------------------------ 显示变化（分辨率 / 缩放）

    def _hook_display_signals(self):
        app = QApplication.instance()
        if app is None:
            return
        if not self._app_signals_hooked:
            self._app_signals_hooked = True
            for name in ("screenAdded", "screenRemoved", "primaryScreenChanged"):
                sig = getattr(app, name, None)
                if sig is not None:
                    try:
                        sig.connect(self._schedule_display_refresh)
                    except Exception:
                        pass
        try:
            for scr in QApplication.screens():
                self._hook_screen(scr)
        except Exception:
            pass

    def _hook_screen(self, scr):
        if scr is None:
            return
        key = id(scr)
        if key in self._connected_screens:
            return
        self._connected_screens.add(key)
        for name in ("geometryChanged", "availableGeometryChanged",
                     "logicalDotsPerInchChanged", "physicalDotsPerInchChanged"):
            sig = getattr(scr, name, None)
            if sig is not None:
                try:
                    sig.connect(self._schedule_display_refresh)
                except Exception:
                    pass

    def _schedule_display_refresh(self, *args):
        """分辨率 / 缩放变化后延迟合并多次事件，再重排并重建分层窗口表面。"""
        if self._rebuilding_surface:
            return
        try:
            self._display_timer.start()
        except Exception:
            pass

    def _on_window_screen_changed(self, scr):
        self._hook_screen(scr)
        self._schedule_display_refresh()

    def _force_surface_rebuild(self):
        """隐藏再重建原生窗口：Windows 改分辨率/缩放后 DWM 分层表面可能不再刷新，
        重新走一遍 setWindowFlags + show 可强制 Qt 重建 HWND 表面。"""
        if not self.isVisible() or self._rebuilding_surface:
            return
        self._rebuilding_surface = True
        try:
            self._apply_flags()
            self.show()
            self._apply_click_through(self._locked)
            self.raise_()
            self._enforce_topmost()
        except Exception as e:
            logging.warning("重建悬浮窗表面失败: %r", e)
        finally:
            self._rebuilding_surface = False
        self._last_paint_t = time.monotonic()
        self.update()

    def _on_display_changed(self):
        if not self.isVisible() or self._rebuilding_surface:
            return
        logging.info("检测到分辨率/缩放变化：重新排版并重建歌词窗表面")
        self._hook_display_signals()
        self._relayout()
        self._clamp_to_screen()
        self._force_surface_rebuild()

    def showEvent(self, e):
        self._last_paint_t = time.monotonic()
        self._hook_display_signals()
        wh = self.windowHandle()
        if wh is not None and not self._window_hooked:
            try:
                wh.screenChanged.connect(self._on_window_screen_changed)
                self._window_hooked = True
            except Exception:
                pass
        super().showEvent(e)
        if self._force_topmost:
            self._enforce_topmost()

    def changeEvent(self, e):
        et = e.type()
        screen_types = set()
        for name in ("ScreenChangeInternal", "DevicePixelRatioChange", "OrientationChange"):
            v = getattr(QEvent.Type, name, None)
            if v is not None:
                screen_types.add(v)
        if et in screen_types:
            self._schedule_display_refresh()
        super().changeEvent(e)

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

    def _enforce_topmost(self):
        """把歌词窗重新放到 topmost 层最前（不抢焦点）。"""
        if not self._force_topmost or not self.isVisible():
            return
        try:
            hwnd = int(self.winId())
            user32 = ctypes.windll.user32
            user32.SetWindowPos.argtypes = [
                ctypes.c_void_p, ctypes.c_void_p,
                ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_uint,
            ]
            user32.SetWindowPos.restype = ctypes.c_int
            flags = SWP_NOSIZE | SWP_NOMOVE | SWP_NOACTIVATE | SWP_NOOWNERZORDER
            user32.SetWindowPos(ctypes.c_void_p(hwnd), ctypes.c_void_p(HWND_TOPMOST & 0xFFFFFFFFFFFFFFFF),
                                0, 0, 0, 0, flags)
        except Exception:
            pass

    def set_force_topmost(self, enabled: bool):
        enabled = bool(enabled)
        self._force_topmost = enabled
        self.settings["force_topmost"] = enabled
        if enabled:
            self._topmost_timer.start()
            self._enforce_topmost()
        else:
            self._topmost_timer.stop()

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
        if self._has_overlap:
            # 合唱/背景和声歌曲：预留第二个活动行（及可能的翻译）的高度，重叠时同屏显示两行
            h += cur_h + gap1 + trans_h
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

    def clear_next_song(self):
        """切歌/状态重置时清掉上一首缓存下来的下一首歌信息。"""
        self._next_title = ""
        self._next_artist = ""
        self._next_none = False

    def set_next_song(self, title: str, artist: str = ""):
        """设置下一首歌（最后一句唱完后显示 歌名 · 歌手）。"""
        self._next_title = (title or "").strip()
        self._next_artist = (artist or "").strip()
        self._next_none = not bool(self._next_title)
        self.update()

    def set_no_next_song(self):
        """当前已经是队列最后一首。"""
        self._next_title = ""
        self._next_artist = ""
        self._next_none = True
        self.update()

    def should_prefetch_next(self) -> bool:
        """离最后一句歌词结束约 4 秒时触发预取下一首，避免结尾才等待 UIA 读取。"""
        if self._mode != "ready" or not self._lines:
            return False
        try:
            pos = self._pos_ms()
            last_end = max(float(ln.get("e", 0) or 0) for ln in self._lines)
            if last_end > 0 and pos >= last_end - 4000.0:
                return True
            dur = float(self._duration_ms or 0.0)
            if dur > 0 and pos >= dur - 15000.0:
                return True
        except Exception:
            pass
        return False

    def current_album(self) -> str:
        return self._album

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
        self._has_overlap = False
        self._mode = "loading"
        self.update()

    @staticmethod
    def _normalize_lines(raw_lines):
        """兼容两种格式：
        - 新版 dict：{"t", "e", "text", "tr", "w", "bg", "agent", "role"}
        - 旧版 list：[start_ms, text, trans] 或 [start_ms, end_ms, text, trans, words]
        统一成 dict：{t, e, text, tr, w, bg, agent, role}。"""
        out: list[dict] = []
        for item in raw_lines or []:
            if isinstance(item, dict):
                try:
                    t = int(item.get("t", 0) or 0)
                    e = int(item.get("e", 0) or 0)
                except Exception:
                    continue
                text = str(item.get("text", "") or "")
                tr = str(item.get("tr", "") or "")
                bg = bool(item.get("bg", False))
                agent = str(item.get("agent", "") or "")
                role = str(item.get("role", "") or "")
                words = None
                raw_w = item.get("w")
                if isinstance(raw_w, list) and raw_w:
                    words = []
                    for w in raw_w:
                        if isinstance(w, (list, tuple)) and len(w) >= 3 and str(w[2]):
                            try:
                                words.append([int(w[0]), int(max(w[1], w[0])), str(w[2])])
                            except Exception:
                                continue
                    words.sort(key=lambda x: (x[0], x[1]))
                    if not words:
                        words = None
            elif isinstance(item, (list, tuple)) and len(item) >= 2:
                try:
                    if len(item) >= 5:
                        t, e = int(item[0]), int(item[1])
                        text, tr = str(item[2]), str(item[3] or "")
                        raw_w = item[4]
                        words = None
                        if isinstance(raw_w, list) and raw_w:
                            words = []
                            for w in raw_w:
                                if isinstance(w, (list, tuple)) and len(w) >= 3 and str(w[2]):
                                    try:
                                        words.append([int(w[0]), int(max(w[1], w[0])), str(w[2])])
                                    except Exception:
                                        continue
                            words.sort(key=lambda x: (x[0], x[1]))
                            if not words:
                                words = None
                    else:
                        t = int(item[0])
                        e = 0
                        text = str(item[1])
                        tr = str(item[2]) if len(item) > 2 and item[2] else ""
                        words = None
                except Exception:
                    continue
                bg = False
                agent = ""
                role = ""
            else:
                continue
            if not text and not words:
                continue
            out.append({"t": t, "e": e, "text": text, "tr": tr, "w": words,
                        "bg": bg, "agent": agent, "role": role})

        out.sort(key=lambda x: (x["t"], 1 if x["bg"] else 0))
        for i, ln in enumerate(out):
            if ln["e"] <= ln["t"]:
                nxt_t = 0
                for j in range(i + 1, len(out)):
                    if out[j]["t"] > ln["t"]:
                        nxt_t = out[j]["t"]
                        break
                ln["e"] = nxt_t if nxt_t > ln["t"] else ln["t"] + 4000
        return out

    @staticmethod
    def _compute_overlap(lines: list[dict]) -> bool:
        """是否存在时间重叠（合唱双声部/背景和声），用于决定是否预留第二行高度。"""
        latest_end = -1
        for ln in lines:
            if ln["t"] < latest_end - 50:
                return True
            if ln["e"] > latest_end:
                latest_end = ln["e"]
        return False

    def set_lyrics(self, data):
        old_multi = self._has_overlap
        if not isinstance(data, dict) or data.get("error"):
            self._lines = []
            self._times = []
            self._has_overlap = False
            self._mode = "error"
        elif data.get("lines"):
            lines = self._normalize_lines(data["lines"])
            if lines:
                self._lines = lines
                self._times = [x["t"] for x in lines]
                self._has_overlap = self._compute_overlap(lines)
                self._mode = "ready"
            else:
                self._lines = []
                self._times = []
                self._has_overlap = False
                self._mode = "notfound"
        else:
            self._lines = []
            self._times = []
            self._has_overlap = False
            self._mode = "notfound"
        self._last_paint_t = time.monotonic()
        if self._has_overlap != old_multi:
            self._relayout()
        self.update()

    def apply_state(self, st: dict):
        if not st.get("found"):
            if self._found or self._title or self._mode != "idle":
                self._found = False
                self._status = "none"
                self._title = ""
                self._artist = ""
                self._album = ""
                self._lines = []
                self._times = []
                self._has_overlap = False
                self.clear_next_song()
                self._mode = "idle"
                self._relayout()
                self.update()
            return

        title = (st.get("title", "") or "").strip()
        artist = (st.get("artist", "") or "").strip()
        album = (st.get("album", "") or "").strip()
        status = st.get("status", "")

        # Apple Music 开着但没在放歌时，SMTC 可能只给出空标题
        if not title:
            if self._found or self._title or self._mode != "idle":
                self._found = False
                self._status = "none"
                self._title = ""
                self._artist = ""
                self._album = ""
                self._lines = []
                self._times = []
                self._has_overlap = False
                self.clear_next_song()
                self._mode = "idle"
                self._relayout()
                self.update()
            return

        if (title, artist) != (self._title, self._artist) or not self._found:
            self._found = True
            self._title, self._artist = title, artist
            self._album = album
            self._status = status
            self._duration_ms = float(st.get("duration_ms", 0.0) or 0.0)
            self._anchor_ms = float(st.get("position_ms", 0.0))
            self._anchor_t = float(st.get("ts", time.monotonic()))
            self._lines = []
            self._times = []
            self._has_overlap = False
            self.clear_next_song()
            self._mode = "loading"
            self._last_paint_t = time.monotonic()
            self._relayout()
            self.update()
            self.track_changed.emit(title, artist, int(self._duration_ms), album)
            return

        if album and not self._album:
            self._album = album
        if status != self._status:
            self._status = status
            if status == "playing":
                self._last_paint_t = time.monotonic()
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
            now = time.monotonic()
            # 绘制看门狗：Windows 改分辨率/缩放后，分层窗口偶尔会停止收到重绘；
            # 若 2.5 秒没有进入 paintEvent，就重建一次窗口表面并重新排版。
            if now - self._last_paint_t > 2.5 and now - self._last_recover_t > 3.0:
                self._last_recover_t = now
                logging.warning("绘制看门狗：超过 2.5 秒未重绘，重建歌词窗表面")
                self._relayout()
                self._clamp_to_screen()
                self._force_surface_rebuild()
                self._last_paint_t = now
            self.update()

    # ------------------------------------------------------------ 绘制

    def _fit_font(self, text: str, px: int, weight: QFont.Weight, max_w: float):
        key = (text, int(px), weight, int(max_w))
        hit = self._fit_cache.get(key)
        if hit is not None:
            return hit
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
        res = (text, font, fm)
        if len(self._fit_cache) > 160:
            self._fit_cache.pop(next(iter(self._fit_cache)))
        self._fit_cache[key] = res
        return res

    def _text_art(self, text: str, font: QFont, stroke: float, outline_alpha: int,
                  base: QColor, hilite: QColor | None = None):
        """缓存一段文字的正常态/全亮态位图（含描边），逐帧只做位图搬运与裁剪，避免重画 QPainterPath。"""
        dpr = float(self.devicePixelRatioF() or 1.0)
        w = font.weight()
        wv = int(w.value) if hasattr(w, "value") else int(w)
        key = (text, font.family(), font.pixelSize(), wv, round(float(stroke), 2),
               int(outline_alpha), base.rgba(), hilite.rgba() if hilite is not None else -1,
               round(dpr, 3))
        hit = self._text_art_cache.get(key)
        if hit is not None:
            return hit

        fm = QFontMetricsF(font)
        tw = fm.horizontalAdvance(text)
        th = fm.height()
        pad = max(2.0, float(stroke) * 0.75 + 2.0)
        pw, ph = tw + pad * 2.0, th + pad * 2.0
        size = (max(1, int(round(pw * dpr))), max(1, int(round(ph * dpr))))

        pm_base = QPixmap(*size)
        pm_base.setDevicePixelRatio(dpr)
        pm_base.fill(Qt.GlobalColor.transparent)
        p = QPainter(pm_base)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        p.setRenderHint(QPainter.RenderHint.TextAntialiasing, True)
        path = QPainterPath()
        path.addText(pad, pad + fm.ascent(), font, text)
        pen = QPen(QColor(0, 0, 0, outline_alpha), stroke, Qt.PenStyle.SolidLine,
                   Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin)
        p.setPen(pen)
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.drawPath(path)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(base)
        p.drawPath(path)
        p.end()

        pm_hi = None
        if hilite is not None:
            pm_hi = QPixmap(*size)
            pm_hi.setDevicePixelRatio(dpr)
            pm_hi.fill(Qt.GlobalColor.transparent)
            p2 = QPainter(pm_hi)
            p2.setRenderHint(QPainter.RenderHint.Antialiasing, True)
            p2.setRenderHint(QPainter.RenderHint.TextAntialiasing, True)
            p2.setPen(Qt.PenStyle.NoPen)
            p2.setBrush(hilite)
            p2.drawPath(path)
            p2.end()

        art = (pad, tw, th, pm_base, pm_hi)
        if len(self._text_art_cache) > 64:
            self._text_art_cache.pop(next(iter(self._text_art_cache)))
        self._text_art_cache[key] = art
        return art

    def _word_metrics(self, words, font: QFont):
        """缓存每个字(词)在整行中的左右边界宽度（逻辑像素）。"""
        w = font.weight()
        wv = int(w.value) if hasattr(w, "value") else int(w)
        key = (tuple((int(x[0]), int(x[1]), x[2]) for x in words), font.pixelSize(), wv)
        hit = self._word_cache.get(key)
        if hit is not None:
            return hit
        fm = QFontMetricsF(font)
        cur = ""
        out = []
        for ws, we, wtxt in words:
            w0 = fm.horizontalAdvance(cur)
            cur += wtxt
            w1 = fm.horizontalAdvance(cur)
            out.append((int(ws), int(we), wtxt, w0, w1))
        if len(self._word_cache) > 96:
            self._word_cache.pop(next(iter(self._word_cache)))
        self._word_cache[key] = out
        return out

    def _draw_text(self, p: QPainter, text: str, font: QFont, cx: float, top: float,
                   base: QColor, hilite: QColor | None = None, progress: float = 0.0,
                   stroke: float | None = None, outline_alpha: int = 205):
        sw = stroke if stroke is not None else max(3.0, font.pixelSize() * 0.13)
        pad, tw, th, pm_base, pm_hi = self._text_art(text, font, sw, outline_alpha, base, hilite)
        x = cx - tw / 2.0
        ox, oy = int(round(x - pad)), int(round(top - pad))
        p.drawPixmap(ox, oy, pm_base)
        if hilite is not None and progress > 0.0 and pm_hi is not None:
            pr = min(1.0, float(progress))
            p.save()
            p.setClipRect(QRectF(ox + pad - 4.0, oy, 4.0 + tw * pr, th + pad * 2.0))
            p.drawPixmap(ox, oy, pm_hi)
            p.restore()
        return tw, th

    def _draw_word_line(self, p: QPainter, words, font: QFont, cx: float, top: float,
                        pos_ms: float, stroke: float | None = None, outline_alpha: int = 205):
        """逐字/逐词卡拉OK：严格按字级时间戳从左到右平滑扫光，长音/转音也按实际时长扫完，
        与 Apple Music 原生歌词填充进度保持一致。"""
        text = "".join(w[2] for w in words)
        if not text:
            return
        sw = stroke if stroke is not None else max(3.0, font.pixelSize() * 0.13)
        pad, tw, th, pm_base, pm_hi = self._text_art(text, font, sw, outline_alpha, C_BASE, C_HILITE)
        x = cx - tw / 2.0
        ox, oy = int(round(x - pad)), int(round(top - pad))
        p.drawPixmap(ox, oy, pm_base)

        metrics = self._word_metrics(words, font)
        k = -1
        for i, m in enumerate(metrics):
            if pos_ms >= m[0]:
                k = i
            else:
                break
        if k < 0:
            return

        ws, we, wtxt, w0, w1 = metrics[k]
        dur = we - ws
        if dur <= 0:
            pr = 1.0
        else:
            # 不截断长音/转音：按字级实际时长线性推进（Apple Music 原生也是这么扫的）
            pr = (pos_ms - ws) / float(dur)
            if pr < 0.0:
                pr = 0.0
            elif pr > 1.0:
                pr = 1.0
        boundary_w = w0 + (w1 - w0) * pr
        if boundary_w > 0.5:
            p.save()
            p.setClipRect(QRectF(ox + pad - 4.0, oy, 4.0 + boundary_w, th + pad * 2.0))
            p.drawPixmap(ox, oy, pm_hi)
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

    def _placeholder_line(self, kind: str) -> dict:
        if kind == "interlude":
            text = "• • •"
        elif self._next_title:
            if self._next_artist:
                text = f"下一首歌：{self._next_title} · {self._next_artist}"
            else:
                text = f"下一首歌：{self._next_title}"
        elif self._next_none:
            text = "已是最后一首"
        else:
            text = "下一首歌"
        return {
            "t": 0, "e": 0,
            "text": text,
            "tr": "", "w": None, "bg": False, "agent": "", "role": "",
            "placeholder": kind,
        }

    def _pick_rows(self, pos_ms: float):
        """选出当前要显示的行：时间重叠的合唱/背景和声最多同时显示两行，并返回下一行预览。

        前奏 / 长间奏显示 Apple 风格间奏符号 •••；最后一句唱完后显示「下一首歌」。
        句间短空隙（< INTERLUDE_GAP_MS）沿用原来的下一句预亮，避免一闪一闪。
        """
        lines = self._lines
        if not lines:
            return [], None
        active = [ln for ln in lines if ln["t"] <= pos_ms < ln["e"]]
        if len(active) > 2:
            active = sorted(active, key=lambda ln: (ln["t"], 1 if ln["bg"] else 0))[-2:]
        if active:
            active.sort(key=lambda ln: (ln["t"], 1 if ln["bg"] else 0))
        else:
            idx = bisect.bisect_right(self._times, pos_ms)
            if idx >= len(lines):
                # 最后一句已经唱完：提示即将进入下一首歌，不再一直卡在全亮的最后一句
                return [self._placeholder_line("nextsong")], None
            next_line = lines[idx]
            prev_end = None
            for ln in lines:
                if ln["e"] <= pos_ms and (prev_end is None or ln["e"] > prev_end):
                    prev_end = ln["e"]
            gap_ms = next_line["t"] - (prev_end if prev_end is not None else 0)
            if gap_ms >= INTERLUDE_GAP_MS:
                # 前奏 / 间奏：显示 •••，下面仍预告即将唱到的下一句
                return [self._placeholder_line("interlude")], next_line
            # 句间短空隙：把下一句作为未高亮的当前行提示（下一行预览再取它后面一句）
            active = [next_line]
        active_ids = {id(x) for x in active}
        nxt = None
        for ln in lines:
            if ln["t"] > pos_ms and id(ln) not in active_ids:
                nxt = ln
                break
        return active, nxt

    def paintEvent(self, ev):
        self._last_paint_t = time.monotonic()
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
        active, nxt = self._pick_rows(pos)
        show_trans = bool(self.settings.get("show_translation", True))

        trans_px = max(14, int(fs * 0.48))
        next_px = max(14, int(fs * 0.60))
        mid_gap = max(4, int(fs * 0.14))
        gap_trans = int(fs * 0.24)
        gap_next = int(fs * 0.26)

        # 行布局：每项 (kind, payload, height)
        layout = []
        for ai, ln in enumerate(active):
            if ln.get("placeholder"):
                kind = ln["placeholder"]
                ph_px = max(18, int(fs * (1.18 if kind == "interlude" else 0.72)))
                text, font, fm = self._fit_font(ln["text"], ph_px, QFont.Weight.Bold, max_w)
                layout.append(("placeholder", {"ln": ln, "text": text, "font": font, "fm": fm}, fm.height()))
                continue
            words = ln.get("w")
            full = ("".join(w[2] for w in words) if words else ln["text"]) or "♪"
            text, font, fm = self._fit_font(full, fs, QFont.Weight.Bold, max_w)
            if ai > 0:
                layout.append(("gap", None, mid_gap))
            layout.append(("cur", {"ln": ln, "text": text, "full": full, "font": font, "fm": fm}, fm.height()))
            tr = ln["tr"] if show_trans else ""
            if tr:
                trt, trf, trm = self._fit_font(tr, trans_px, QFont.Weight.DemiBold, max_w)
                layout.append(("gap", None, gap_trans))
                layout.append(("trans", {"text": trt, "font": trf, "fm": trm}, trm.height()))
        # 双声部同时在唱时不显示下一行预览，避免三行挤在一起；单行时保持原来的下一行预览
        if len(active) == 1 and nxt is not None:
            ntext = ("".join(w[2] for w in nxt["w"]) if nxt.get("w") else nxt["text"]) or ""
            if ntext:
                nt, nf, nfm = self._fit_font(ntext, next_px, QFont.Weight.DemiBold, max_w)
                layout.append(("gap", None, gap_next))
                layout.append(("next", {"text": nt, "font": nf, "fm": nfm}, nfm.height()))

        body_h = sum(item[2] for item in layout)
        total = head_block + body_h
        if self._has_overlap:
            # 有双声部/背景和声的歌：顶部固定起排，第二行出现或消失时当前行不会上下跳动
            y = 16.0
        else:
            y = max(6.0, (h - total) / 2.0)

        if hdr_text is not None:
            self._draw_text(p, hdr_text, hdr_font, cx, y, C_HEADER,
                            stroke=max(2.2, hdr_px * 0.10), outline_alpha=165)
            y += hdr_fm.height() + hdr_gap

        for kind, payload, hh in layout:
            if kind == "gap":
                y += hh
                continue
            if kind == "cur":
                ln = payload["ln"]
                progress = 0.0
                if ln["e"] > ln["t"]:
                    progress = max(0.0, min(1.0, (pos - ln["t"]) / float(ln["e"] - ln["t"])))
                if pos >= ln["e"]:
                    progress = 1.0
                words = ln.get("w")
                # 逐字源（TTML/QRC）：按真实字级时间戳到点整字点亮
                if words and payload["text"] == payload["full"]:
                    self._draw_word_line(p, words, payload["font"], cx, y, pos)
                else:
                    self._draw_text(p, payload["text"], payload["font"], cx, y, C_BASE,
                                    hilite=C_HILITE, progress=progress)
            elif kind == "placeholder":
                self._draw_text(p, payload["text"], payload["font"], cx, y, C_DIM,
                                stroke=max(2.6, fs * 0.07), outline_alpha=175)
            elif kind == "trans":
                self._draw_text(p, payload["text"], payload["font"], cx, y, C_TRANS,
                                stroke=max(2.5, fs * 0.085), outline_alpha=170)
            else:
                self._draw_text(p, payload["text"], payload["font"], cx, y, C_NEXT,
                                stroke=max(2.5, next_px * 0.12), outline_alpha=175)
            y += hh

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