# -*- coding: utf-8 -*-
"""桌面歌词悬浮窗：透明、无边框、置顶、可拖动、可鼠标穿透。"""
import bisect
import ctypes
import logging
import math
import time
import unicodedata

from PySide6.QtCore import Qt, QTimer, QRectF, QPointF, QEvent, Signal
from PySide6.QtGui import (QColor, QCursor, QFont, QFontMetrics, QFontMetricsF, QPainter,
                           QPainterPath, QPen, QPixmap)
from PySide6.QtWidgets import QApplication, QWidget

FONT_FAMILY = "Microsoft YaHei UI"

C_BASE = QColor(255, 255, 255, 130)      # 当前行：还没唱到的字
C_HILITE = QColor(255, 255, 255, 255)    # 当前行：已经唱到的字
C_NEXT = QColor(255, 255, 255, 172)      # 下一行预览颜色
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

# SetWindowPos 签名只在模块加载时绑定一次（原来每 250ms 重绑纯属浪费）
_user32 = ctypes.windll.user32
_user32.SetWindowPos.argtypes = [
    ctypes.c_void_p, ctypes.c_void_p,
    ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_uint,
]
_user32.SetWindowPos.restype = ctypes.c_int

MODE_TEXT = {
    "idle": "♪ 等待 Apple Music 播放…",
    "loading": "♪ 正在加载歌词…",
    "notfound": "♪ 暂无歌词",
    "error": "♪ 歌词获取失败（网络）",
}

# 前奏/间奏超过这个时长就显示 •••，避免句间 0.3s 的换气空隙也闪出间奏符号
INTERLUDE_GAP_MS = 3000.0    # 句间空隙≥3s 才显示 •••（对齐 AM 观感：换气/短拖尾不误出）；前奏不受阈值限制
# 逐字弹跳（按 Apple Music 小窗逐帧录屏实测复刻）：
# 短字（≤310ms）开唱后约 0.5s 内完成一次上浮放大：约 0.27s 到顶，随后平滑回落落定；
# 拖长音（R&B 哼唱等）顶点保持到该字真正唱完，再沿 190ms 曲线回落；
# 放大 17%（以底部中心为锚点，字顶约上移 25% 字高、字底仅上移约 8%），唱完后保持约 4% 的轻微放大上提。
WORD_BOUNCE_MS = 500.0
WORD_BOUNCE_RISE = 0.48    # 前 48% 时间升到最高点（约 240ms）
WORD_BOUNCE_HOLD = 0.62    # 48%–62% 在顶点短暂停留（约 70ms，Apple 实测约 0.1s 平台）
WORD_BOUNCE_LIFT = 0.085   # 弹跳额外上浮幅度 = 字号 × 该比例
WORD_BOUNCE_SCALE = 0.13   # 弹跳额外放大 13%（叠加唱完后的 4% 常驻放大，峰值共 17%）
WORD_SUNG_SCALE = 0.04     # 已唱字常驻轻微放大（Apple 实测约 3.7%）
WORD_SUNG_LIFT = 0.05      # 已唱字常驻轻微上提 = 字号 × 该比例
WORD_BOUNCE_FALL_MS = WORD_BOUNCE_MS * (1.0 - WORD_BOUNCE_HOLD)   # 回落段约 190ms
WORD_LONG_HOLD_MIN_MS = WORD_BOUNCE_MS * WORD_BOUNCE_HOLD         # 短字顶点保持下限 310ms
MAX_WORD_HOLD_MS = 6000.0  # 脏时间戳保护：单字峰值保持上限（正常长音远小于此）
# 词间距：弹跳放大以槽中心为锚点、槽宽=advance×缩放，字形不越槽故不会压邻字；
# 词与词之间另留小间距（Apple 面板词间亦有空隙），相邻已有空白时不叠加。
WORD_GAP_RATIO = 0.16      # 词与词之间的间距 = 字号 × 该比例
# 竖排（竖写）模式：列从右往左、字从上往下；槽高=字高×缩放，字形居中于槽不压邻字。
VERT_COL_GAP_RATIO = 0.42  # 列与列之间的间距 = 字号 × 该比例
VERT_CELL_GAP_RATIO = 0.10  # 竖排字与字最小垂直间距（预留描边外扩，防视觉重叠）
VERT_MARGIN = 18.0         # 竖排窗口四周留白
VERT_FACTOR = 1.0 + WORD_SUNG_SCALE + WORD_BOUNCE_SCALE   # 竖排槽位预留峰值缩放
# CJK 显式区间（含日文假名/扩展A/兼容表意/扩展B+），用于判定是否按字弹跳
_CJK_RANGES = ((0x3040, 0x30FF), (0x3400, 0x4DBF), (0x4E00, 0x9FFF),
               (0xF900, 0xFAFF), (0x20000, 0x2FFFF))


def _is_cjk_cp(cp: int) -> bool:
    return any(a <= cp <= b for a, b in _CJK_RANGES)
# 间奏 ••• 呼吸脉冲：周期约 3.9 秒（按《明明就》前奏录屏实测的 4.5/8.5/12.4/16.3/19.9s 峰值对齐）
INTERLUDE_PULSE_MS = 3900.0
INTERLUDE_PULSE_PHASE_MS = 1310.0


class LyricsWindow(QWidget):
    track_changed = Signal(str, str, int, str)   # 歌名, 歌手, 时长(ms), 专辑
    menu_requested = Signal()
    settings_dirty = Signal()
    lock_toggled = Signal(bool)
    font_step = Signal(int)
    control_clicked = Signal(str)   # "queue" / "prev" / "toggle" / "next" / "volume"（鼠标悬停迷你控制条）
    volume_changed = Signal(int)    # 用户在音量滑块/滚轮调到的系统音量（0-100）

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
        self._lyric_source = ""   # 当前歌词来源（显示在歌名 · 歌手后）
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
        self._vol_open = False
        self._vol_drag = False
        self._vol_level = 50
        self._vol_muted = False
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
        if bool(self.settings.get("vertical", False)):
            ax = self.settings.get("anchor_x")
            if ax is None or not self._anchor_on_some_screen(ax):
                self._remember_pos()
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
            flags = SWP_NOSIZE | SWP_NOMOVE | SWP_NOACTIVATE | SWP_NOOWNERZORDER
            _user32.SetWindowPos(ctypes.c_void_p(hwnd), ctypes.c_void_p(HWND_TOPMOST & 0xFFFFFFFFFFFFFFFF),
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
        self._vol_open = False
        self._vol_drag = False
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
        fs = self._fs()
        if self.settings.get("vertical", False):
            # 固定窗框：按整首歌最大列需求一次定框（恒定字号不缩放），歌内不跳；
            # 切歌/歌名/开关歌名或翻译/屏幕/字号变化时重新定框。高度口径与绘制统一用 h0。
            h0 = int(max(120.0, avail.height() - VERT_MARGIN * 2 - 40) + VERT_MARGIN * 2)
            h0 = max(160, min(h0, avail.height() - 40))
            key = (avail.width(), avail.height(), fs, id(self._lines),
                   bool(self.settings.get("show_header", True)),
                   bool(self.settings.get("show_translation", True)),
                   self._title, self._artist, getattr(self, "_lyric_source", ""),
                   bool(self.settings.get("show_lyric_source", True)))
            if getattr(self, "_v_fix_key", None) != key:
                self._v_fix_key = key
                w0 = self._vert_song_max_width(fs, h0)
                # 窗框不得小于"当前实际列宽+歌名列"，否则裁剪盖会把整列裁丢
                cols, cg = self._vert_columns(fs, h0, with_header=False)
                hc = self._vert_header_col()
                hw = hc["width"] if hc else 0.0
                need = (sum(c["width"] for c in cols) + cg * max(0, len(cols) - 1)
                        + hw + (cg if hc and cols else 0.0) + VERT_MARGIN * 2)
                w0 = max(w0, need, 190.0)
                self._v_fix_w = max(120, min(w0, avail.width() - 40))
                self._v_fix_h = h0
            return self._v_fix_w, self._v_fix_h
        w = max(640, min(1400, avail.width() - 160))
        cur_h = int(fs * 1.42)
        trans_h = int(fs * 0.50 * 1.5)
        gap1 = int(fs * 0.24)
        mid_gap = max(4, int(fs * 0.14))
        header_block = 0
        if self.settings.get("show_header", True):
            hdr_px = max(13, int(fs * 0.50))
            header_block = int(hdr_px * 1.5) + int(fs * 0.22)
        # 双槽常驻：固定预留两行（各含翻译），第二行出现/消失不改变窗高
        h = 26 + header_block + 2 * (cur_h + gap1 + trans_h) + mid_gap + 26
        return w, h

    def _anchor_pos(self, g=None):
        """当前歌词窗锚定边的屏幕 x：竖排 ltr 时歌名列在右=锚右边，否则锚左边。"""
        g = g or self.frameGeometry()
        if bool(self.settings.get("vertical_ltr", False)):
            return g.x() + g.width()
        return g.x()

    def _remember_pos(self, g=None, remember_anchor: bool = True):
        g = g or self.frameGeometry()
        self.settings["x"] = int(g.x())
        self.settings["y"] = int(g.y())
        if remember_anchor:
            self.settings["anchor_x"] = int(self._anchor_pos(g))

    def sync_anchor(self):
        """方向/位置改变后把当前锚定边同步进设置（供主窗口持久化）。"""
        self._remember_pos()

    def _anchor_on_some_screen(self, ax) -> bool:
        try:
            ax = int(ax)
            for scr in QApplication.screens():
                g = scr.availableGeometry()
                if g.left() <= ax <= g.right() + 1:
                    return True
        except Exception:
            pass
        return False

    def _relayout(self):
        w, h = self._calc_size()
        if self.width() == w and self.height() == h:
            return
        vertical = bool(self.settings.get("vertical", False))
        was_visible = self.isVisible()
        old_g = self.frameGeometry() if (was_visible and vertical) else None
        self.setFixedSize(w, h)
        keep_anchor = False
        if old_g is not None:
            # 竖排窗宽随整首歌最大列需求变化：保持歌名列所在的一侧边不动，
            # 宽歌向左/右外扩，切回窄歌时歌词与歌名列回到原位。
            # 期望锚点独立保存：临时 clamp 只改变本次实际位置，不能改写锚点。
            actual_w = self.width()   # setFixedSize 可能把浮点窗宽取整，锚定要用实际窗宽
            ax = self.settings.get("anchor_x")
            try:
                ax = int(ax) if ax is not None else None
            except Exception:
                ax = None
            if ax is None or not self._anchor_on_some_screen(ax):
                ax = int(self._anchor_pos(old_g))
            else:
                keep_anchor = True
            if bool(self.settings.get("vertical_ltr", False)):
                nx = ax - actual_w
            else:
                nx = ax
            if nx != self.x():
                self.move(nx, old_g.y())
        self._clamp_to_screen()
        if was_visible:
            # 竖排且沿用有效锚点时只记实际 x/y；无有效锚点或横排才重记锚点
            self._remember_pos(remember_anchor=not keep_anchor)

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
                g = self.frameGeometry()
                # 只更新实际 x/y；期望锚点保持不变，宽歌退出后窄歌才能回原位
                self._remember_pos(g, remember_anchor=False)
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
        # 先落定真实窗尺寸，再用 Qt 实际取整后的宽/高反推锚点，避免跨重启 1px 漂移
        self.setFixedSize(w, h)
        actual_w, actual_h = self.width(), self.height()
        ag = QApplication.primaryScreen().availableGeometry()
        x = self.settings.get("x")
        y = self.settings.get("y")
        anchor_x = self.settings.get("anchor_x")
        used_anchor = False
        if (not force_default and bool(self.settings.get("vertical", False))
                and anchor_x is not None):
            try:
                ax = int(anchor_x)
                if self._anchor_on_some_screen(ax):
                    x = ax - actual_w if bool(self.settings.get("vertical_ltr", False)) else ax
                    used_anchor = True
            except Exception:
                pass
        if (force_default or x is None or y is None
                or not self._pos_on_some_screen(int(x), int(y), actual_w, actual_h)):
            x = ag.x() + (ag.width() - actual_w) // 2
            y = ag.bottom() - actual_h - 36
            used_anchor = False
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
        # 沿用有效期望锚点时只记实际 x/y；首次/重置/无有效锚点才重记锚点
        self._remember_pos(g, remember_anchor=not used_anchor)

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
        self._lyric_source = ""
        self._mode = "loading"
        self._relayout()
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

    def set_lyrics(self, data):
        if not isinstance(data, dict) or data.get("error"):
            self._lines = []
            self._times = []
            self._lyric_source = ""
            self._mode = "error"
        elif data.get("lines"):
            lines = self._normalize_lines(data["lines"])
            if lines:
                self._lines = lines
                self._times = [x["t"] for x in lines]
                self._lyric_source = str(data.get("source") or "").strip()
                self._mode = "ready"
            else:
                self._lines = []
                self._times = []
                self._lyric_source = ""
                self._mode = "notfound"
        else:
            self._lines = []
            self._times = []
            self._lyric_source = ""
            self._mode = "notfound"
        self._last_paint_t = time.monotonic()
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
                self._lyric_source = ""
                self._lines = []
                self._times = []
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
                self._lyric_source = ""
                self._lines = []
                self._times = []
                self.clear_next_song()
                self._mode = "idle"
                self._relayout()
                self.update()
            return

        if (title, artist) != (self._title, self._artist) or not self._found:
            self._found = True
            self._title, self._artist = title, artist
            self._album = album
            self._lyric_source = ""
            self._status = status
            self._duration_ms = float(st.get("duration_ms", 0.0) or 0.0)
            self._anchor_ms = float(st.get("position_ms", 0.0))
            self._anchor_t = float(st.get("ts", time.monotonic()))
            self._lines = []
            self._times = []
            self.clear_next_song()
            self._mode = "loading"
            self._last_paint_t = time.monotonic()
            self._relayout()
            self.update()
            self.track_changed.emit(title, artist, int(self._duration_ms), album)
            return

        if album and not self._album:
            self._album = album
        dur = float(st.get("duration_ms", 0.0) or 0.0)
        if dur > 0:
            self._duration_ms = dur
        self._update_smtc_anchor(float(st.get("position_ms", 0.0) or 0.0),
                                 status, float(st.get("ts", time.monotonic()) or time.monotonic()))
        self.update()

    def _update_smtc_anchor(self, pos_ms: float, status: str, now: float):
        """SMTC 兜底：SmtcWorker 的 position_ms 已按 last_updated_time 平滑为准，直接连续跟随。"""
        status_changed = (status != self._status)
        self._status = status
        if status_changed and status == "playing":
            self._last_paint_t = time.monotonic()
        self._anchor_ms = max(0.0, float(pos_ms))
        self._anchor_t = float(now)

    # ------------------------------------------------------------ 时间同步

    def set_clock_source(self, clock):
        """设置 Apple Music 内部时钟源（amclock.InternalClock）。"""
        self._clock = clock

    def _pos_ms(self) -> float:
        # 内部播放时钟是唯一权威位置；SMTC 只在其不可用（None）时兜底估算，不做偏差否决。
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
        if self._mode == "ready" and self.isVisible():
            now = time.monotonic()
            if self._status == "playing":
                # 绘制看门狗：Windows 改分辨率/缩放后，分层窗口偶尔会停止收到重绘；
                # 若 2.5 秒没有进入 paintEvent，就重建一次窗口表面并重新排版。
                if now - self._last_paint_t > 2.5 and now - self._last_recover_t > 3.0:
                    self._last_recover_t = now
                    logging.warning("绘制看门狗：超过 2.5 秒未重绘，重建歌词窗表面")
                    self._relayout()
                    self._clamp_to_screen()
                    self._force_surface_rebuild()
                    self._last_paint_t = now
            if self._status == "playing":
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

    def _word_layout_width(self, words, font: QFont, factor: float) -> float:
        """与 _draw_word_line 同口径的布局宽：Σ(advance×factor) + Σ词距。"""
        return sum(adv * factor + gap for _, _, _, adv, gap in self._word_metrics(words, font))

    def _fit_word_font(self, full: str, words, px: int, weight: QFont.Weight, max_w: float):
        """逐字行专用字号自适应：宽度模型与槽位布局一致，并预留已唱常驻+弹跳峰值
        （factor=1+SUNG+BOUNCE，任何时刻实际 scale 都不超过它），长句/大字号不越界裁切。"""
        key = ("W", full, tuple((int(w[0]), int(w[1]), w[2]) for w in words),
               int(px), weight, int(max_w))
        hit = self._fit_cache.get(key)
        if hit is not None:
            return hit
        factor = 1.0 + WORD_SUNG_SCALE + WORD_BOUNCE_SCALE
        font = QFont(FONT_FAMILY)
        font.setWeight(weight)
        font.setPixelSize(int(px))
        while px > 13 and self._word_layout_width(words, font, factor) > max_w:
            px -= 2
            font.setPixelSize(int(px))
        fm = QFontMetricsF(font)
        text = full
        if self._word_layout_width(words, font, factor) > max_w:
            text = QFontMetrics(font).elidedText(full, Qt.TextElideMode.ElideRight, int(max_w))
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
        if len(self._text_art_cache) > 256:
            self._text_art_cache.pop(next(iter(self._text_art_cache)))
        self._text_art_cache[key] = art
        return art

    @staticmethod
    def _split_cjk_units(ws, we, wtxt):
        """中文多字词拆成逐字单元（时间在词内均分），使弹跳按字进行、
        单字放大扩张只有约 3px，不会像整词放大那样压到邻字。拉丁词保持整词。
        按字素簇拆：组合附加符/变体选择符/ZWJ 并入前一基字，不单独成单元；
        CJK 判定用显式区间，避免把 emoji 等码点>0x2E80 的字符误当中文。"""
        clusters = []
        join_next = False
        for ch in wtxt:
            cp = ord(ch)
            if clusters and (join_next or unicodedata.combining(ch)
                             or 0xFE00 <= cp <= 0xFE0F or cp == 0x200D):
                clusters[-1] += ch
                join_next = (cp == 0x200D)   # ZWJ 后的基字也并入同一字素簇
            else:
                clusters.append(ch)
                join_next = False
        if len(clusters) <= 1 or not any(_is_cjk_cp(ord(c[0])) for c in clusters):
            return [(ws, we, wtxt)]
        span = max(0, we - ws)
        n = len(clusters)
        return [(ws + span * i / n, ws + span * (i + 1) / n, c)
                for i, c in enumerate(clusters)]

    def _word_metrics(self, words, font: QFont):
        """逐字/逐词单元的 (ws, we, txt, adv, gap)：adv 为该单元 advance（含尾随空格），
        gap 为其后间距（词边界无空白时补词间距，词内为 0 保持紧排）。
        只依赖 words+字体，缓存避免每帧重复 horizontalAdvance。"""
        w = font.weight()
        wv = int(w.value) if hasattr(w, "value") else int(w)
        key = (tuple((int(x[0]), int(x[1]), x[2]) for x in words), font.pixelSize(), wv)
        hit = self._word_cache.get(key)
        if hit is not None:
            return hit
        fm = QFontMetricsF(font)
        wg = font.pixelSize() * WORD_GAP_RATIO
        out = []
        for wi, (ws, we, wtxt) in enumerate(words):
            units = self._split_cjk_units(ws, we, wtxt)
            nxt = words[wi + 1][2] if wi + 1 < len(words) else ""
            for j, (a, b, t) in enumerate(units):
                if wi == len(words) - 1:
                    gap = 0.0   # 末词不再补词距，避免整行居中左偏
                elif j < len(units) - 1:
                    gap = 0.0
                elif t[-1:].isspace() or nxt[:1].isspace():
                    gap = 0.0
                else:
                    gap = wg
                out.append((int(a), int(b), t, fm.horizontalAdvance(t), gap))
        if len(self._word_cache) > 160:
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
            p.setClipRect(QRectF(ox + pad - 4.0, oy, 4.0 + tw * pr, th + pad * 2.0),
                          Qt.ClipOperation.IntersectClip)
            p.drawPixmap(ox, oy, pm_hi)
            p.restore()
        return tw, th

    @staticmethod
    def _word_bounce_wave(age_ms: float, word_dur_ms: float = 0.0) -> float:
        """逐字弹跳曲线：峰值放大/上提，然后回落。

        普通短字沿用 Apple Music 实测的 500ms 时序（240ms 升到顶 + 70ms 顶点 + 190ms 回落）。
        R&B 拖长音/哼唱：顶点保持到该字/词真正唱完（word_dur_ms），再沿原来的 190ms
        曲线回落——例如 1.66s 的「回」会保持抬起约 1.66s 再落下，而不是 0.5s 就结束。
        脏时间戳保护：单字保持上限 MAX_WORD_HOLD_MS，防止 we 错标到整句/整曲末尾时
        该字几十秒卡在峰值 1.17 倍。
        """
        rise_ms = WORD_BOUNCE_MS * WORD_BOUNCE_RISE
        fall_ms = max(1.0, WORD_BOUNCE_FALL_MS)
        dur = min(max(0.0, float(word_dur_ms or 0.0)), MAX_WORD_HOLD_MS)
        hold_end = max(WORD_LONG_HOLD_MIN_MS, dur)
        total_ms = hold_end + fall_ms
        if age_ms <= 0.0 or age_ms >= total_ms:
            return 0.0
        if age_ms < rise_ms:
            k = age_ms / rise_ms
            return 0.5 - 0.5 * math.cos(math.pi * k)
        if age_ms < hold_end:
            return 1.0
        k = (age_ms - hold_end) / fall_ms
        return (1.0 - k) ** 2

    def _draw_word_line(self, p: QPainter, words, font: QFont, cx: float, top: float,
                        pos_ms: float, stroke: float | None = None, outline_alpha: int = 205,
                        bounce: bool = True, line_height: float | None = None):
        """逐字/逐词卡拉OK + 逐字弹跳（按 Apple Music 小窗逐帧实测复刻）：
        开唱时该字/词在约 0.5s 内上浮约 25% 字高、峰值放大到 1.17 倍再回落；
        拖长音（R&B 哼唱等）保持峰值直到该字唱完再回落；唱完的字保持约 4% 放大与轻微上提；
        整句本身不跳动。"""
        text = "".join(w[2] for w in words)
        if not text:
            return
        sw = stroke if stroke is not None else max(3.0, font.pixelSize() * 0.13)
        metrics = self._word_metrics(words, font)
        lh = line_height if line_height is not None else QFontMetricsF(font).height()
        line_bottom = top + lh
        fs = font.pixelSize()
        sung_lift = max(1.0, fs * WORD_SUNG_LIFT)
        bounce_lift = max(1.8, fs * WORD_BOUNCE_LIFT)
        # 第一遍：算每单元缩放/上浮/扫光进度，并按「advance×缩放」预留槽宽。
        # 弹跳放大时槽变宽、把邻字推开，字形始终不超出自己的槽 → 不会重合；
        # 静态（scale=1）槽宽=advance，保持 Apple 式紧排。
        units = []
        total = 0.0
        for ws, we, wtxt, adv, gap in metrics:
            age = pos_ms - ws
            wave = self._word_bounce_wave(age, we - ws) if bounce else 0.0
            # 该字本身的扫光进度：0=未唱，1=已唱完
            if we > ws:
                if pos_ms >= we:
                    wprog = 1.0
                elif pos_ms > ws:
                    wprog = max(0.0, min(1.0, age / float(we - ws)))
                else:
                    wprog = 0.0
            elif pos_ms >= ws:
                # 零时长字（we==ws，脏时间戳被钳平）：已唱放大态随弹跳渐入，
                # 避免 wprog 从 0 瞬跳 1 带来约 4% 的缩放/上提跳变
                wprog = max(0.0, min(1.0, age / WORD_LONG_HOLD_MIN_MS))
            else:
                wprog = 0.0
            scale = 1.0 + WORD_SUNG_SCALE * wprog + WORD_BOUNCE_SCALE * wave
            lift = sung_lift * wprog + bounce_lift * wave
            slot = adv * scale
            units.append((ws, we, wtxt, gap, wave, wprog, scale, lift, slot))
            total += slot + gap
        cursor = cx - total / 2.0
        for ws, we, wtxt, gap, wave, wprog, scale, lift, slot in units:
            draw_txt = wtxt.rstrip()
            slot_left = cursor
            cursor += slot + gap
            if not draw_txt.strip():
                continue
            wpad, wtw, wth, pm_base, pm_hi = self._text_art(
                draw_txt, font, sw, outline_alpha, C_BASE, C_HILITE)
            # 字形居中于自己的槽，缩放以槽底中心为锚点 → 放大不越槽、不压邻字
            anchor_x = slot_left + slot / 2.0
            anchor_y = line_bottom
            x_pix = anchor_x - wtw / 2.0 - wpad
            y_pix = top - wpad
            p.save()
            if wave != 0.0 or wprog > 0.0:
                p.translate(anchor_x, anchor_y - lift)
                p.scale(scale, scale)
                p.translate(-anchor_x, -anchor_y)
            p.drawPixmap(QPointF(x_pix, y_pix), pm_base)
            if pos_ms >= we:
                p.drawPixmap(QPointF(x_pix, y_pix), pm_hi)
            elif pos_ms > ws:
                dur = we - ws
                pr = 1.0 if dur <= 0 else max(0.0, min(1.0, (pos_ms - ws) / float(dur)))
                if pr > 0.0:
                    p.save()
                    p.setClipRect(QRectF(x_pix + wpad - 4.0, y_pix,
                                         4.0 + wtw * pr, wth + wpad * 2.0),
                                  Qt.ClipOperation.IntersectClip)
                    p.drawPixmap(QPointF(x_pix, y_pix), pm_hi)
                    p.restore()
            p.restore()

    def _source_display_label(self, source: str) -> str:
        """来源展示名：横排显示完整名称，竖排歌名列空间窄，改用短标签。"""
        source = str(source or "").strip()
        if not source or not self.settings.get("vertical", False):
            return source
        low = source.lower()
        if "apple music" in low or "官方" in source:
            return "官方"
        if "amll" in low:
            return "AMLL"
        if source.startswith("QQ音乐") or "qq" in low:
            return "QQ"
        if "lrclib" in low:
            return "LRCLIB"
        if "网易云" in source:
            return "网易云"
        return source

    def _header_text(self) -> str:
        """顶部常驻文字：歌名 · 歌手 · 来源：xxx（SMTC 的 artist 形如「周杰伦 — 专辑」，只取歌手部分）。"""
        title = (self._title or "").strip()
        artist = (self._artist or "").strip()
        if artist:
            artist = artist.split(" — ")[0].strip() or artist
        if title and artist:
            text = f"{title} · {artist}"
        else:
            text = title or artist
        source = self._source_display_label(getattr(self, "_lyric_source", ""))
        if (text and source
                and bool(self.settings.get("show_lyric_source", True))):
            text = f"{text} · 来源：{source}"
        return text

    def _placeholder_line(self, kind: str, start_ms: float = 0.0, end_ms: float = 0.0) -> dict:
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
            "span_start": start_ms,
            "span_end": end_ms,
        }

    def _draw_interlude_dots(self, p: QPainter, cx: float, y: float, h: float, fs: float,
                             pos_ms: float, start_ms: float, end_ms: float, bounce: bool = True,
                             max_width: float | None = None):
        """Apple Music 风格间奏 ••• 动效（按小窗逐帧录屏实测复刻）：
        三个圆点随间奏进度从左到右依次点亮，同时整组做约 3.8s 周期的呼吸脉冲——
        变亮、变大、向两侧散开，回落时变暗、缩小、向中间收拢。
        max_width 用于竖排列：脉冲散开时不能超出列宽，避免挤到相邻歌词列。"""
        halo = max(1.8, fs * 0.05)
        cy = y + h * 0.5
        if not bounce:
            d = max(7.0, fs * 0.46)
            spacing = max(11.0, fs * 0.72)
            if max_width is not None:
                d = min(d, max_width * 0.30)
                spacing = min(spacing, max(0.0, (max_width - d - 2.0 * halo) / 2.0))
            p.setPen(Qt.PenStyle.NoPen)
            for i in range(3):
                px = cx + (i - 1) * spacing
                p.setBrush(QColor(0, 0, 0, 105))
                p.drawEllipse(QPointF(px, cy), d / 2.0 + halo * 0.7, d / 2.0 + halo * 0.7)
                p.setBrush(C_DIM)
                p.drawEllipse(QPointF(px, cy), d / 2.0, d / 2.0)
            return
        span = max(1.0, float(end_ms - start_ms))
        prog = max(0.0, min(1.0, (pos_ms - start_ms) / span))
        t_ms = max(0.0, pos_ms - start_ms)
        pulse = 0.5 - 0.5 * math.cos(2.0 * math.pi * ((t_ms + INTERLUDE_PULSE_PHASE_MS) / INTERLUDE_PULSE_MS))
        dmax = fs * 0.66
        spmax = fs * 0.98
        if max_width is not None:
            dmax = min(dmax, max_width * 0.30)
            spmax = max(0.0, (max_width - dmax - 2.0 * halo) / 2.0)
            if spmax <= 0:
                spmax = 0.0
        spacing = spmax * (0.72 + 0.28 * pulse)
        p.setPen(Qt.PenStyle.NoPen)
        lit_windows = ((0.00, 0.42), (0.40, 0.40), (0.72, 0.28))
        for i in range(3):
            fill_start, fill_dur = lit_windows[i]
            lit = max(0.0, min(1.0, (prog - fill_start) / fill_dur))
            lit = lit * lit * (3.0 - 2.0 * lit)
            size_k = 0.62 + 0.38 * pulse * (0.48 + 0.52 * lit)
            d = dmax * size_k
            base_a = 85.0 + 55.0 * lit
            pulse_a = (85.0 + 25.0 * lit) * pulse * (0.45 + 0.55 * lit)
            alpha = int(max(0, min(255, base_a + pulse_a)))
            px = cx + (i - 1) * spacing
            p.setBrush(QColor(0, 0, 0, 90))
            p.drawEllipse(QPointF(px, cy), d / 2.0 + halo, d / 2.0 + halo)
            p.setBrush(QColor(255, 255, 255, alpha))
            p.drawEllipse(QPointF(px, cy), d / 2.0, d / 2.0)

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
            if prev_end is None or gap_ms >= INTERLUDE_GAP_MS:
                # 前奏 / 长间奏：显示带动效的 •••，下面仍预告即将唱到的下一句
                gap_start = prev_end if prev_end is not None else 0.0
                return [self._placeholder_line("interlude", gap_start, next_line["t"])], next_line
            # 句间短空隙：把下一句作为未高亮的当前行提示（下一行预览再取它后面一句）
            active = [next_line]
        active_ids = {id(x) for x in active}
        nxt = None
        for ln in lines:
            if ln["t"] > pos_ms and id(ln) not in active_ids:
                nxt = ln
                break
        return active, nxt

    # ------------------------------------------------------------ 竖排（竖写）模式

    def _vert_cells_from_words(self, words, font, fm):
        """逐字单元转竖排 cell：全部直立不旋转；中文单字逐字竖读，
        拉丁词/符号作为水平小段嵌在竖列里（縦中横），槽高=一行字高。"""
        cells = []
        for ws, we, txt, adv, gap in self._word_metrics(words, font):
            t = txt.rstrip()
            if not t.strip():
                if cells:
                    cells[-1]["gap"] += gap
                continue
            cells.append({"text": t, "ws": ws, "we": we, "upright": True,
                          "base": fm.height(), "gap": max(gap, font.pixelSize() * VERT_CELL_GAP_RATIO),
                          "timed": True})
        return cells

    def _vert_cells_plain(self, text, font, fm):
        """纯文本竖排 cell：中文逐字直立；拉丁/数字整词作为水平小段（縦中横），
        换列时以 cell 为单位，不会把英文单词拦腰截断。"""
        cells = []

        def flush(buf):
            if buf:
                cells.append({"text": buf, "ws": 0, "we": 0, "upright": True,
                              "base": fm.height(), "gap": font.pixelSize() * VERT_CELL_GAP_RATIO,
                              "timed": False})

        buf = ""
        for ch in text:
            if ch.isspace():
                flush(buf)
                buf = ""
                if cells:
                    cells[-1]["gap"] += fm.horizontalAdvance(ch)
                continue
            if _is_cjk_cp(ord(ch)):
                flush(buf)
                buf = ""
                cells.append({"text": ch, "ws": 0, "we": 0, "upright": True,
                              "base": fm.height(), "gap": font.pixelSize() * VERT_CELL_GAP_RATIO,
                              "timed": False})
            else:
                buf += ch
        flush(buf)
        return cells

    def _vert_block_width(self, cells, fm, h, gap):
        """单行（歌词或翻译）按可用高度换列后的总宽。"""
        if not cells:
            return 0.0
        colw = max(fm.horizontalAdvance(c["text"]) for c in cells) * VERT_FACTOR
        max_col_h = max(120.0, h - VERT_MARGIN * 2 - 40)
        n, cur = 1, 0.0
        for c in cells:
            ch = c["base"] * VERT_FACTOR + c["gap"]
            if cur and cur + ch > max_col_h:
                n += 1
                cur = 0.0
            cur += ch
        return n * colw + (n - 1) * gap

    def _vert_song_max_width(self, fs, h):
        """整首歌最大同时显示宽度：最宽两行(各含翻译)+歌名列，一次定框避免歌内裁切/跳动。"""
        gap = fs * VERT_COL_GAP_RATIO
        show_trans = bool(self.settings.get("show_translation", True))
        trans_px = max(14, int(fs * 0.48))
        f = QFont(FONT_FAMILY); f.setPixelSize(int(fs)); f.setWeight(QFont.Weight.Bold)
        fm = QFontMetricsF(f)
        tf = QFont(FONT_FAMILY); tf.setPixelSize(int(trans_px)); tf.setWeight(QFont.Weight.DemiBold)
        tm = QFontMetricsF(tf)
        blocks = []
        for ln in self._lines:
            words = ln.get("w")
            cells = (self._vert_cells_from_words(words, f, fm) if words
                     else self._vert_cells_plain(ln["text"] or "♪", f, fm))
            w = self._vert_block_width(cells, fm, h, gap)
            tr = ln.get("tr") if show_trans else ""
            if tr:
                tc = self._vert_cells_plain(tr, tf, tm)
                w += gap + self._vert_block_width(tc, tm, h, gap)
            blocks.append(w)
        blocks.sort(reverse=True)
        top2 = sum(blocks[:2]) + (gap if len(blocks) > 1 else 0.0)
        # 前奏/间奏竖排会同时显示「•••」列 + 下一句预览列，定框时预留以免圆点被裁切。
        # 口径与 _pick_rows 一致：第一句之前（前奏）无论时长都算；后续句间空隙 >= 阈值才算。
        has_interlude = False
        prev_end = 0.0
        for i, ln in enumerate(self._lines):
            t = float(ln.get("t", 0))
            if (i == 0 and t > 0.0) or (i > 0 and t - prev_end >= INTERLUDE_GAP_MS):
                has_interlude = True
                break
            prev_end = max(prev_end, float(ln.get("e", 0)))
        if has_interlude and blocks:
            top2 = max(top2, fs * 1.5 + gap + blocks[0])
        hc = self._vert_header_col()
        hdr_w = hc["width"] if hc else 0.0
        return int(VERT_MARGIN * 2 + hdr_w + (gap if hc else 0.0) + top2)

    def _duet_items(self, pos_ms):
        """横竖排共用的双槽取行：返回 [(line, pending)]，最多两行。
        主槽=主唱、副槽=和声/第二声部(钉位)或下一句预览；长间奏主槽•••+副槽第一句预览。"""
        lines = self._lines
        true_active = [i for i, ln in enumerate(lines) if ln["t"] <= pos_ms < ln["e"]]
        slots = self._vert_slots(pos_ms)
        items = [(lines[sl["idx"]], sl["pending"]) for sl in slots if sl is not None]
        if not true_active:
            rows, nxt_line = self._pick_rows(pos_ms)
            if rows and rows[0].get("placeholder") == "interlude":
                # 副槽预览=时间上最先到来的一句（含 bg），不固定取 slot0
                if nxt_line is not None:
                    pre = [(nxt_line, True)]
                elif slots[0] is not None:
                    pre = [(lines[slots[0]["idx"]], slots[0]["pending"])]
                else:
                    pre = []
                items = [(rows[0], False)] + pre
            elif not items:
                items = [(ln, False) for ln in rows]
        return items

    def _vert_slots(self, pos_ms):
        """竖排常驻双槽（按声部角色）：槽0=主槽（歌名列对侧）只放主唱声部；
        槽1=副槽：第二声部（和声/合唱，钉住直到唱完），否则=下一句预览（同字号）。
        活跃第二声部可顶掉副槽预览；主唱推进不会把钉住的和声顶到主槽。
        不做同文本去重（和声/echo 常与主唱同词，必须显示）。切歌/同歌回跳 seek 重置。"""
        lines = self._lines
        if getattr(self, "_vslots_src", None) is not lines:
            self._vslots = [None, None]
            self._vslots_src = lines
            self._v_last_pos = None
        slots = self._vslots
        if not lines:
            return slots
        # 同歌回跳 seek：槽里旧行在新位置还没唱完、不会自然让位 → 重置否则卡死
        last = getattr(self, "_v_last_pos", None)
        self._v_last_pos = pos_ms
        if last is not None and pos_ms < last - 250:
            slots = self._vslots = [None, None]
        active = [i for i, ln in enumerate(lines) if ln["t"] <= pos_ms < ln["e"]]
        active = active[-2:]   # 回滚 DS 修复前语义：最多两声部同屏

        def alive(sl):
            return sl is not None and pos_ms < lines[sl["idx"]]["e"]

        s1 = slots[1]
        pinned1 = s1["idx"] if (alive(s1) and s1.get("pin")) else None
        # 主槽=最早开唱的主唱句；没有主唱在唱时粘尾音/预览下一主唱句；绝不把 bg 升主槽
        act_main = [i for i in active if not lines[i]["bg"] and i != pinned1]
        s0 = slots[0]
        if act_main:
            pick = min(act_main, key=lambda i: lines[i]["t"])
            if s0 is None or s0["idx"] != pick:
                slots[0] = {"idx": pick, "pending": False, "pin": False}
        elif not (alive(s0) and not lines[s0["idx"]]["bg"]):
            pick = None
            for i, ln in enumerate(lines):
                if ln["t"] > pos_ms and not ln["bg"] and i != pinned1:
                    pick = i
                    break
            slots[0] = ({"idx": pick, "pending": pos_ms < lines[pick]["t"], "pin": False}
                        if pick is not None else None)
        i0 = slots[0]["idx"] if slots[0] is not None else None
        # 副槽：和声(bg)优先级最高，可顶掉已钉位的正常歌词预览/主唱；否则钉住第二声部；否则预览
        second = [i for i in active if i != i0]
        bg_sec = [i for i in second if lines[i]["bg"]]
        s1 = slots[1]
        if bg_sec:
            j = max(bg_sec, key=lambda i: lines[i]["t"])
            if s1 is None or s1["idx"] != j:
                slots[1] = {"idx": j, "pending": False, "pin": True}
        elif alive(s1) and s1["idx"] != i0 and (s1["idx"] in second or s1.get("pin")):
            if s1["idx"] in second:
                s1["pin"] = True
        elif second:
            j = max(second, key=lambda i: lines[i]["t"])
            slots[1] = {"idx": j, "pending": False, "pin": True}
        else:
            pre = None
            if i0 is not None:
                for i, ln in enumerate(lines):
                    if ln["t"] > pos_ms and i != i0:
                        pre = i
                        break
            slots[1] = ({"idx": pre, "pending": pos_ms < lines[pre]["t"], "pin": False}
                        if pre is not None else None)
        for sl in slots:
            if sl is not None:
                sl["pending"] = pos_ms < lines[sl["idx"]]["t"]
        return slots

    def _vert_columns(self, fs, avail_h, with_header=True):
        """竖排列布局（阅读顺序：右→左）。每列 cell 自上而下；超长自动换列。
        返回 (columns, col_gap)；column.width/height 已预留弹跳峰值缩放。"""
        factor = VERT_FACTOR
        col_gap = fs * VERT_COL_GAP_RATIO
        max_col_h = max(120.0, avail_h - VERT_MARGIN * 2 - 40)
        cols = []

        def add_col(cells, font, fm, kind, color, stroke, outline, hilite=None):
            if not cells:
                return []
            added = []
            groups, cur, h = [], [], 0.0
            if kind == "interlude":
                # 间奏三点必须保持单列，避免小屏/大字号被换列拆成「部分点列+部分占位」
                groups = [list(cells)]
            else:
                for c in cells:
                    ch_h = c["base"] * factor + c["gap"]
                    if cur and h + ch_h > max_col_h:
                        groups.append(cur)
                        cur, h = [], 0.0
                    cur.append(c)
                    h += ch_h
                if cur:
                    groups.append(cur)
            for g in groups:
                width = max(fm.horizontalAdvance(c["text"]) for c in g) * factor
                height = sum(c["base"] * factor + c["gap"] for c in g)
                col = {"cells": g, "font": font, "fm": fm, "kind": kind, "color": color,
                       "stroke": stroke, "outline": outline, "hilite": hilite,
                       "width": width, "height": height}
                cols.append(col)
                added.append(col)
            return added

        def mkfont(px, weight):
            cache = getattr(self, "_v_font_cache", None)
            if cache is None:
                cache = self._v_font_cache = {}
            key = (int(px), weight)
            hit = cache.get(key)
            if hit is not None:
                return hit
            f = QFont(FONT_FAMILY)
            f.setPixelSize(int(px))
            f.setWeight(weight)
            out = (f, QFontMetricsF(f))
            if len(cache) > 256:
                cache.clear()
            cache[key] = out
            return out

        show_header = bool(self.settings.get("show_header", True))
        hdr_px = max(13, int(fs * 0.50))
        if self._mode != "ready":
            text = MODE_TEXT.get(self._mode, "♪")
            if self._mode == "notfound" and self._title:
                text = f"♪ 暂无歌词 · {self._title}"
            f, fm = mkfont(max(16, int(fs * 0.60)), QFont.Weight.DemiBold)
            add_col(self._vert_cells_plain(text, f, fm), f, fm, "mode", C_DIM,
                    max(3.0, fs * 0.075), 185)
        else:
            pos = self._pos_ms()
            show_trans = bool(self.settings.get("show_translation", True))
            trans_px = max(14, int(fs * 0.48))
            lines = self._lines
            items = self._duet_items(pos)
            for ln, pending in items:
                if ln.get("placeholder"):
                    kind = ln["placeholder"]
                    ph_px = max(18, int(fs * (1.18 if kind == "interlude" else 0.72)))
                    f, fm = mkfont(ph_px, QFont.Weight.Bold)
                    txt = ln["text"].replace(" ", "") if kind == "interlude" else ln["text"]
                    added_cols = add_col(self._vert_cells_plain(txt, f, fm), f, fm, 
                            "interlude" if kind == "interlude" else "placeholder", C_DIM,
                            max(2.6, fs * 0.07), 175)
                    if kind == "interlude" and added_cols:
                        # 竖排列按歌词字号较小比例画间奏点，固定列宽以容纳三点脉冲散开
                        for col in added_cols:
                            col["width"] = fs * 1.5
                            col["span_start"] = ln.get("span_start", 0.0)
                            col["span_end"] = ln.get("span_end", 0.0)
                    continue
                words = ln.get("w")
                f, fm = mkfont(fs, QFont.Weight.Bold)   # 未唱与在唱同字号
                if words:
                    cells = self._vert_cells_from_words(words, f, fm)
                else:
                    cells = self._vert_cells_plain(ln["text"] or "♪", f, fm)
                if pending:
                    for c in cells:
                        c["timed"] = False
                    add_col(cells, f, fm, "cur", C_NEXT, max(3.0, fs * 0.13), 205, None)
                else:
                    add_col(cells, f, fm, "cur", C_BASE, max(3.0, fs * 0.13), 205, C_HILITE)
                tr = ln["tr"] if show_trans else ""
                if tr:
                    tf, tm = mkfont(trans_px, QFont.Weight.DemiBold)
                    add_col(self._vert_cells_plain(tr, tf, tm), tf, tm, "trans", C_TRANS,
                            max(2.5, fs * 0.085), 170)
        if with_header and show_header:
            hc = self._vert_header_col()
            if hc:
                cols.append(hc)
        return cols, col_gap

    def _vert_header_col(self):
        """歌名·歌手列：固定字号、作为位置锚点（不随歌词缩放/移动）。"""
        if not self.settings.get("show_header", True):
            return None
        ht = self._header_text()
        if not ht:
            return None
        hdr_px = max(13, int(self._fs() * 0.50))
        hf = QFont(FONT_FAMILY)
        hf.setPixelSize(int(hdr_px))
        hf.setWeight(QFont.Weight.DemiBold)
        hm = QFontMetricsF(hf)
        cells = self._vert_cells_plain(ht, hf, hm)
        if not cells:
            return None
        width = max(hm.horizontalAdvance(c["text"]) for c in cells) * VERT_FACTOR
        height = sum(c["base"] * VERT_FACTOR + c["gap"] for c in cells)
        return {"cells": cells, "font": hf, "fm": hm, "kind": "header", "color": C_HEADER,
                "stroke": max(2.2, hdr_px * 0.10), "outline": 165, "hilite": None,
                "width": width, "height": height}

    def _draw_vert_col(self, p, col, cx, pos, bounce):
        y = VERT_MARGIN
        font = col["font"]
        for c in col["cells"]:
            scale, wprog, wave = 1.0, 0.0, 0.0
            if col["kind"] == "cur" and c["timed"]:
                ws, we = c["ws"], c["we"]
                age = pos - ws
                wave = self._word_bounce_wave(age, we - ws) if bounce else 0.0
                if we > ws:
                    wprog = 1.0 if pos >= we else (max(0.0, min(1.0, age / float(we - ws))) if pos > ws else 0.0)
                elif pos >= ws:
                    wprog = max(0.0, min(1.0, age / WORD_LONG_HOLD_MIN_MS))
                scale = 1.0 + WORD_SUNG_SCALE * wprog + WORD_BOUNCE_SCALE * wave
            slot = c["base"] * scale
            cy = y + slot / 2.0
            wpad, tw, th, pm_base, pm_hi = self._text_art(
                c["text"], font, col["stroke"], col["outline"], col["color"], col["hilite"])
            p.save()
            p.translate(cx, cy)
            p.scale(scale, scale)
            p.drawPixmap(QPointF(-tw / 2.0 - wpad, -th / 2.0 - wpad), pm_base)
            if col["hilite"] is not None and c["timed"] and pm_hi is not None:
                ws, we = c["ws"], c["we"]
                if pos >= we:
                    p.drawPixmap(QPointF(-tw / 2.0 - wpad, -th / 2.0 - wpad), pm_hi)
                elif pos > ws:
                    dur = we - ws
                    pr = 1.0 if dur <= 0 else max(0.0, min(1.0, (pos - ws) / float(dur)))
                    if pr > 0.0:
                        p.save()
                        p.setClipRect(QRectF(-tw / 2.0 - 4.0, -th / 2.0 - wpad,
                                             4.0 + tw * pr, th + wpad * 2.0),
                                      Qt.ClipOperation.IntersectClip)
                        p.drawPixmap(QPointF(-tw / 2.0 - wpad, -th / 2.0 - wpad), pm_hi)
                        p.restore()
            p.restore()
            y += slot + c["gap"]

    def _paint_vertical(self, p: QPainter, w: float, h: float, fs: int):
        pos = self._pos_ms()
        bounce = bool(self.settings.get("line_bounce", True))
        ltr = bool(self.settings.get("vertical_ltr", False))
        cols, col_gap = self._vert_columns(fs, h, with_header=False)
        hc = self._vert_header_col()
        # 歌名列锚定在固定边（RTL=左 / LTR=右），位置永不随歌词变化
        if hc:
            hx = (w - VERT_MARGIN - hc["width"] / 2.0) if ltr else (VERT_MARGIN + hc["width"] / 2.0)
            self._draw_vert_col(p, hc, hx, pos, False)
        # 歌词列整块紧贴歌名列（列序不变：越靠歌名=时间越晚），空余留在最外侧；
        # 无歌名列时仍从对侧边打包。歌名列是"盖"：歌词裁剪到歌名列之外，绝不越过/叠在歌名上
        if hc:
            if ltr:
                clip = QRectF(0, 0, max(0.0, w - VERT_MARGIN - hc["width"] - col_gap), h)
            else:
                x0 = VERT_MARGIN + hc["width"] + col_gap
                clip = QRectF(x0, 0, max(0.0, w - x0), h)
            p.save()
            p.setClipRect(clip)
        total = sum(c["width"] for c in cols) + col_gap * max(0, len(cols) - 1)
        if ltr:
            x = (w - VERT_MARGIN - hc["width"] - col_gap - total) if hc else VERT_MARGIN
        else:
            x = (VERT_MARGIN + hc["width"] + col_gap + total) if hc else (w - VERT_MARGIN)
        for col in cols:
            cw = col["width"]
            cx = (x + cw / 2.0) if ltr else (x - cw / 2.0)
            x += (cw + col_gap) if ltr else -(cw + col_gap)
            if col["kind"] == "interlude":
                self._draw_interlude_dots(
                    p, cx, VERT_MARGIN, col["height"], fs * 0.52, pos,
                    col.get("span_start", 0.0), col.get("span_end", 0.0),
                    bounce=bounce, max_width=cw)
            else:
                self._draw_vert_col(p, col, cx, pos, bounce)
        if hc:
            p.restore()

    def paintEvent(self, ev):
        self._last_paint_t = time.monotonic()
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        p.setRenderHint(QPainter.RenderHint.TextAntialiasing, True)
        w, h = self.width(), self.height()
        fs = self._fs()
        cx = w / 2.0
        max_w = w - 56

        if self.settings.get("vertical", False):
            self._paint_vertical(p, w, h, fs)
            self._draw_controls_if_hover(p)
            return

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
        items = self._duet_items(pos)
        show_trans = bool(self.settings.get("show_translation", True))
        bounce = bool(self.settings.get("line_bounce", True))
        trans_px = max(14, int(fs * 0.48))
        mid_gap = max(4, int(fs * 0.14))
        gap_trans = int(fs * 0.24)

        # 行布局：每项 (kind, payload, height)；双槽模型与竖排一致
        layout = []
        for ai, (ln, pending) in enumerate(items):
            if ln.get("placeholder"):
                kind = ln["placeholder"]
                ph_px = max(18, int(fs * (1.18 if kind == "interlude" else 0.72)))
                text, font, fm = self._fit_font(ln["text"], ph_px, QFont.Weight.Bold, max_w)
                layout.append(("placeholder", {"ln": ln, "text": text, "font": font, "fm": fm}, fm.height()))
                continue
            words = ln.get("w")
            full = ("".join(w[2] for w in words) if words else ln["text"]) or "♪"
            if words:
                text, font, fm = self._fit_word_font(full, words, fs, QFont.Weight.Bold, max_w)
            else:
                text, font, fm = self._fit_font(full, fs, QFont.Weight.Bold, max_w)
            if ai > 0:
                layout.append(("gap", None, mid_gap))
            layout.append(("cur", {"ln": ln, "text": text, "full": full, "font": font, "fm": fm,
                                   "pending": pending}, fm.height()))
            tr = ln["tr"] if show_trans else ""
            if tr:
                trt, trf, trm = self._fit_font(tr, trans_px, QFont.Weight.DemiBold, max_w)
                layout.append(("gap", None, gap_trans))
                layout.append(("trans", {"text": trt, "font": trf, "fm": trm}, trm.height()))

        # 双槽常驻：顶部固定起排，第二行出现/消失时当前行不上下跳
        y = 16.0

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
                if payload.get("pending"):
                    # 未唱预览：与竖排一致，同字号灰色、不扫光
                    self._draw_text(p, payload["text"], payload["font"], cx, y, C_NEXT,
                                    stroke=max(3.0, fs * 0.13), outline_alpha=205)
                    y += hh
                    continue
                progress = 0.0
                if ln["e"] > ln["t"]:
                    progress = max(0.0, min(1.0, (pos - ln["t"]) / float(ln["e"] - ln["t"])))
                if pos >= ln["e"]:
                    progress = 1.0
                words = ln.get("w")
                # 逐字源（TTML/QRC）：按真实字级时间戳扫光 + 每个字/词轻微弹跳
                if words and payload["text"] == payload["full"]:
                    self._draw_word_line(p, words, payload["font"], cx, y, pos, bounce=bounce,
                                         line_height=payload["fm"].height())
                else:
                    self._draw_text(p, payload["text"], payload["font"], cx, y, C_BASE,
                                    hilite=C_HILITE, progress=progress)
            elif kind == "placeholder":
                if payload["ln"].get("placeholder") == "interlude":
                    self._draw_interlude_dots(
                        p, cx, y, hh, fs, pos,
                        payload["ln"].get("span_start", 0.0),
                        payload["ln"].get("span_end", 0.0),
                        bounce=bounce)
                else:
                    self._draw_text(p, payload["text"], payload["font"], cx, y, C_DIM,
                                    stroke=max(2.6, fs * 0.07), outline_alpha=175)
            elif kind == "trans":
                self._draw_text(p, payload["text"], payload["font"], cx, y, C_TRANS,
                                stroke=max(2.5, fs * 0.085), outline_alpha=170)
            y += hh
        self._draw_controls_if_hover(p)

    # ------------------------------------------------------------ 悬停迷你控制条

    CTRL_W = 30.0
    CTRL_H = 26.0
    CTRL_GAP = 3.0
    CTRL_PAD = 6.0
    CTRL_IDS = ("queue", "prev", "toggle", "next", "volume")

    def _ctrl_layout(self):
        n = len(self.CTRL_IDS)
        total_w = self.CTRL_PAD * 2 + self.CTRL_W * n + self.CTRL_GAP * (n - 1)
        x0 = max(4.0, (self.width() - total_w) / 2.0)
        y0 = self.height() - self.CTRL_H - 5.0
        pill = QRectF(x0, y0, total_w, self.CTRL_H)
        rects = [QRectF(x0 + self.CTRL_PAD + i * (self.CTRL_W + self.CTRL_GAP), y0, self.CTRL_W, self.CTRL_H)
                 for i in range(n)]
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

    def _vol_panel_rect(self) -> QRectF:
        pill, _ = self._ctrl_layout()
        w, h = 156.0, 30.0
        x0 = max(4.0, min(pill.center().x() - w / 2.0, self.width() - w - 4.0))
        y0 = max(4.0, pill.top() - h - 6.0)
        return QRectF(x0, y0, w, h)

    def _vol_track_rect(self) -> QRectF:
        panel = self._vol_panel_rect()
        return QRectF(panel.left() + 30.0, panel.center().y() - 2.5, panel.width() - 42.0, 5.0)

    def _hit_vol_panel(self, pos) -> bool:
        return bool(self._vol_open and self._ctrl_visible() and self._vol_panel_rect().contains(pos))

    def _set_vol_from_x(self, x: float, emit: bool = True) -> None:
        tr = self._vol_track_rect()
        pct = int(round(max(0.0, min(1.0, (x - tr.left()) / max(1.0, tr.width()))) * 100.0))
        if pct != self._vol_level or self._vol_muted:
            self._vol_level = pct
            self._vol_muted = False
            if emit:
                self.volume_changed.emit(pct)
        self.update()

    def toggle_volume_popup(self) -> None:
        if not self._ctrl_visible():
            return
        self._vol_open = not self._vol_open
        self._vol_drag = False
        self.update()

    def set_volume(self, level: int, muted: bool | None = None) -> None:
        try:
            self._vol_level = max(0, min(100, int(level)))
        except Exception:
            pass
        if muted is not None:
            self._vol_muted = bool(muted)
        if self._vol_open:
            self.update()

    def _draw_volume_panel(self, p: QPainter) -> None:
        panel = self._vol_panel_rect()
        tr = self._vol_track_rect()
        p.save()
        p.setPen(QPen(QColor(255, 255, 255, 30), 1))
        p.setBrush(C_PILL_BG)
        p.drawRoundedRect(panel, panel.height() / 2.0, panel.height() / 2.0)

        # 左侧小喇叭
        cx, cy = panel.left() + 17.0, panel.center().y()
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(C_ICON)
        sp = QPainterPath()
        sp.moveTo(cx - 6.0, cy - 2.2)
        sp.lineTo(cx - 3.5, cy - 2.2)
        sp.lineTo(cx - 0.2, cy - 5.2)
        sp.lineTo(cx - 0.2, cy + 5.2)
        sp.lineTo(cx - 3.5, cy + 2.2)
        sp.lineTo(cx - 6.0, cy + 2.2)
        sp.closeSubpath()
        p.drawPath(sp)
        if self._vol_muted or self._vol_level <= 0:
            p.setPen(QPen(C_ICON, 1.4, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
            p.drawLine(QPointF(cx + 2.5, cy - 3.0), QPointF(cx + 6.5, cy + 3.0))
            p.drawLine(QPointF(cx + 6.5, cy - 3.0), QPointF(cx + 2.5, cy + 3.0))
        else:
            p.setPen(QPen(C_ICON, 1.4, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.drawArc(QRectF(cx + 0.8, cy - 3.0, 4.5, 6.0), -55 * 16, 110 * 16)
            if self._vol_level >= 55:
                p.drawArc(QRectF(cx + 0.8, cy - 5.2, 7.2, 10.4), -55 * 16, 110 * 16)

        # 滑轨与已选部分
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QColor(255, 255, 255, 55))
        p.drawRoundedRect(tr, tr.height() / 2.0, tr.height() / 2.0)
        frac = max(0.0, min(1.0, self._vol_level / 100.0))
        if frac > 0:
            fr = QRectF(tr.left(), tr.top(), tr.width() * frac, tr.height())
            p.setBrush(C_ICON)
            p.drawRoundedRect(fr, tr.height() / 2.0, tr.height() / 2.0)
        kx = tr.left() + tr.width() * frac
        p.setBrush(C_ICON)
        p.drawEllipse(QPointF(kx, tr.center().y()), 5.0, 5.0)
        p.restore()

    def _draw_controls_if_hover(self, p: QPainter):
        if not self._ctrl_visible():
            return
        pill, rects = self._ctrl_layout()
        if self._vol_open:
            self._draw_volume_panel(p)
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
        if idx == 2 and self._status == "playing":
            # 暂停：两条竖条
            p.drawRoundedRect(QRectF(cx - 6.5, cy - 6.5, 4.2, 13.0), 1.2, 1.2)
            p.drawRoundedRect(QRectF(cx + 2.3, cy - 6.5, 4.2, 13.0), 1.2, 1.2)
            return
        if idx == 0:
            # 播放队列：三条列表线 + 小三角
            for yy, ww in ((-4.6, 9.0), (0.0, 5.5), (4.6, 7.5)):
                p.drawRoundedRect(QRectF(cx - 8.2, cy + yy - 1.0, ww, 2.0), 1.0, 1.0)
            qp = QPainterPath()
            qp.moveTo(cx + 2.6, cy - 3.4)
            qp.lineTo(cx + 2.6, cy + 3.4)
            qp.lineTo(cx + 7.6, cy)
            qp.closeSubpath()
            p.drawPath(qp)
            return
        if idx == 4:
            # 音量喇叭 + 声波
            sp = QPainterPath()
            sp.moveTo(cx - 7.2, cy - 2.5)
            sp.lineTo(cx - 4.4, cy - 2.5)
            sp.lineTo(cx - 0.8, cy - 6.0)
            sp.lineTo(cx - 0.8, cy + 6.0)
            sp.lineTo(cx - 4.4, cy + 2.5)
            sp.lineTo(cx - 7.2, cy + 2.5)
            sp.closeSubpath()
            p.drawPath(sp)
            if self._vol_muted or self._vol_level <= 0:
                p.setPen(QPen(C_ICON, 1.6, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
                p.drawLine(QPointF(cx + 2.6, cy - 3.2), QPointF(cx + 7.4, cy + 3.2))
                p.drawLine(QPointF(cx + 7.4, cy - 3.2), QPointF(cx + 2.6, cy + 3.2))
            else:
                p.setPen(QPen(C_ICON, 1.5, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
                p.setBrush(Qt.BrushStyle.NoBrush)
                p.drawArc(QRectF(cx + 0.6, cy - 3.4, 5.2, 6.8), -55 * 16, 110 * 16)
                if self._vol_level >= 55:
                    p.drawArc(QRectF(cx + 0.6, cy - 5.7, 8.2, 11.4), -55 * 16, 110 * 16)
            return
        path = QPainterPath()
        if idx == 2:        # 播放
            path.moveTo(cx - 4.2, cy - 6.8)
            path.lineTo(cx - 4.2, cy + 6.8)
            path.lineTo(cx + 7.2, cy)
            path.closeSubpath()
        elif idx == 1:      # 上一首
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
                    self._vol_open = False
                    self._vol_drag = False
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
            if self._hit_vol_panel(e.position()):
                self._vol_drag = True
                self._set_vol_from_x(e.position().x())
                e.accept()
                return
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
        if self._vol_drag and (e.buttons() & Qt.MouseButton.LeftButton):
            self._set_vol_from_x(e.position().x())
            e.accept()
            return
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
        if e.button() == Qt.MouseButton.LeftButton and self._vol_drag:
            self._vol_drag = False
            self._set_vol_from_x(e.position().x())
            e.accept()
            return
        if e.button() == Qt.MouseButton.LeftButton and self._pressed_btn is not None:
            btn = self._pressed_btn
            self._pressed_btn = None
            if self._hit_ctrl(e.position()) == btn:
                self.control_clicked.emit(self.CTRL_IDS[btn])
            self.update()
            e.accept()
            return
        if e.button() == Qt.MouseButton.LeftButton and self._drag_offset is not None:
            self._drag_offset = None
            if self._moved:
                g = self.frameGeometry()
                self._remember_pos(g)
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
        if self._hover_btn == 4 and self._ctrl_visible():
            delta = 5 if e.angleDelta().y() > 0 else -5
            nv = max(0, min(100, self._vol_level + delta))
            if nv != self._vol_level or self._vol_muted:
                self._vol_level = nv
                self._vol_muted = False
                self.volume_changed.emit(nv)
                self.update()
            e.accept()
        elif e.modifiers() & Qt.KeyboardModifier.ControlModifier:
            self.font_step.emit(2 if e.angleDelta().y() > 0 else -2)
            e.accept()
        else:
            e.ignore()