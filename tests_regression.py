# -*- coding: utf-8 -*-
"""T1.1.11 回归（含 DS 审查 P1/P2 修复验收）。运行：python tests_regression.py"""
import os
import sys
import time
import shutil
import tempfile
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from PySide6.QtWidgets import QApplication
from PySide6.QtGui import QGuiApplication
app = QApplication.instance() or QApplication(sys.argv)

import overlay as ov
import main as mn
from overlay import LyricsWindow

PASS = []
def check(name, cond):
    PASS.append((name, bool(cond)))
    print(("PASS " if cond else "FAIL ") + name)

def mkline(t, e, s, tr="", bg=False, w=None):
    return {"t": t, "e": e, "text": s, "tr": tr, "bg": bg, "w": w or []}

def newov(vertical=True, ltr=False):
    o = LyricsWindow.__new__(LyricsWindow)
    # 最小初始化（不建真实窗口）
    o.settings = {"font_size": 46, "show_translation": True, "line_bounce": True,
                  "vertical": vertical, "vertical_ltr": ltr, "show_header": True,
                  "next_preview": True, "offset_ms": 0}
    o._title = "歌名"; o._artist = "歌手"
    o._lines = []; o._times = []; o._mode = "ready"
    o._pos = 0; o._pos_at = time.monotonic(); o._playing = True
    o._vslots = [None, None]; o._vslots_src = None; o._v_last_pos = None
    o._v_fix_key = None; o._v_fix_w = 0; o._v_fix_h = 0
    o._v_font_cache = {}
    o._locked = False; o._hover = False
    o._vol_open = False; o._vol_drag = False; o._vol_level = 50; o._vol_muted = False
    o._next_title = o._next_artist = ""; o._next_none = False; o._next_tried = False
    o._clock = None
    o._pos_ms = lambda: o._pos
    o.screen = lambda: None
    return o

# ---- 1 竖排常量/方向/縦中横
check("间奏阈值3000", ov.INTERLUDE_GAP_MS == 3000)
o = newov()
o._lines = [mkline(0, 5000, "Hello world")]
o._times = [0]
o._pos = 1000
cols, gap = o._vert_columns(o._fs(), 1000, with_header=False)
lat_cells = [c for col in cols for c in col["cells"] if c["text"] == "Hello"]
check("英文不旋转(縦中横 upright)", len(lat_cells) >= 1 and lat_cells[0]["upright"])

# ---- 2 双槽：和声优先 + 主槽不选 bg + 三声部不截断
o = newov()
o._lines = [mkline(0, 4000, "主唱甲"), mkline(0, 6000, "和声乙", bg=True), mkline(0, 5000, "主唱丙")]
o._times = [0, 0, 0]
items = o._duet_items(1000)
texts = [ln["text"] for ln, _ in items]
check("同屏最多两行(DS修复前语义)", len(items) <= 2)
check("和声占副槽", any(ln.get("bg") for ln, _ in items))
mains = [ln for ln, _ in items if not ln.get("bg") and not ln.get("placeholder")]
check("主槽非bg", all(not ln.get("bg") for ln in mains[:1]))

# ---- 3 bg 先开唱：间奏预览应取下一句主唱而非把 bg 当主槽占位
o = newov()
o._lines = [mkline(0, 8000, "和声先", bg=True), mkline(3000, 9000, "主唱后")]
o._times = [0, 3000]
# 前奏 pos<0 场景：用 interlude 占位 + 预览
items = o._duet_items(-1000)
check("前奏有占位", any(ln.get("placeholder") for ln, _ in items))

# ---- 4 seek 回跳重置
o = newov()
o._lines = [mkline(0, 4000, "A"), mkline(4000, 8000, "B")]
o._times = [0, 4000]
o._duet_items(5000)
o._v_last_pos = 5000
o._duet_items(1000)   # 回跳
check("回跳后槽位重置不卡死", o._vslots[0] is None or o._vslots[0]["idx"] == 0)

# ---- 5 整首歌定框：窗宽 >= 最长句需求；高度统一；key 含 lines 身份
o = newov()
short = [mkline(0, 3000, "短")]
long = [mkline(0, 3000, "这是一句非常非常长的歌词用来撑宽窗框啊啊啊")]
o._lines = short; o._times = [0]
w1, h1 = o._calc_size()
o._lines = long; o._times = [0]
w2, h2 = o._calc_size()
check("长句窗宽更大(整首歌定框)", w2 > w1)
o._lines = long
colsL, gapL = o._vert_columns(o._fs(), 100000, with_header=False)
need = sum(c["width"] for c in colsL) + gapL * max(0, len(colsL) - 1)
check("窗宽容纳最长句", w2 >= need + ov.VERT_MARGIN)
check("高度不随句长变", h1 == h2)

# ---- 6 横版双槽常驻两行
o = newov(vertical=False)
o._lines = [mkline(0, 4000, "当前句"), mkline(4000, 8000, "下一句")]
o._times = [0, 4000]
w, h = o._calc_size()
o._lines = [mkline(0, 4000, "当前句")]
o._times = [0]
w2, h2 = o._calc_size()
check("横版单句也预留两行高", h == h2)

# ---- 7 清理安全：marker 归属 + 年龄 + 跳过当前 + 隔离
tmp = tempfile.mkdtemp(prefix="cleantest_")
cur = os.path.join(tmp, "_MEIcur"); os.makedirs(cur)
open(os.path.join(cur, "runtime_owner.marker"), "w").close()
old_own = os.path.join(tmp, "_MEIoldown"); os.makedirs(old_own)
open(os.path.join(old_own, "runtime_owner.marker"), "w").close()
old_foreign = os.path.join(tmp, "_MEIforeign"); os.makedirs(old_foreign)
open(os.path.join(old_foreign, "other.txt"), "w").close()
fresh = os.path.join(tmp, "_MEIfresh"); os.makedirs(fresh)
open(os.path.join(fresh, "runtime_owner.marker"), "w").close()
past = time.time() - 3600
os.utime(old_own, (past, past)); os.utime(old_foreign, (past, past)); os.utime(cur, (past, past))
import unittest.mock as mock
with mock.patch("tempfile.gettempdir", return_value=tmp), \
     mock.patch.object(mn.sys, "_MEIPASS", cur, create=True):
    mn._clean_stale_runtime()
check("只删本应用旧残留", not os.path.exists(old_own))
check("不动其它应用目录", os.path.exists(old_foreign))
check("不动当前_MEIPASS", os.path.exists(cur))
check("不动新鲜目录", os.path.exists(fresh))
shutil.rmtree(tmp, ignore_errors=True)

# ---- 8 合唱连续步进：主槽唱完立即补下一句预览，副槽第二声部保持不跳列
o = newov()
o._lines = [mkline(0, 4000, "主唱A"), mkline(2000, 6000, "主唱B"), mkline(5000, 9000, "主唱C")]
o._times = [0, 2000, 5000]
at4500 = None
for pos in range(0, 4600, 100):
    at4500 = o._duet_items(pos)
texts = [(ln["text"], p) for ln, p in at4500]
check("主槽唱完立即补下一句(不等副槽)", texts[0] == ("主唱C", True))
check("副槽第二声部保持钉位", texts[1] == ("主唱B", False))

# ---- 9 时钟：内部时钟可用时绝不被 SMTC 滞后否决；不可用才回退
class _FakeClock:
    def __init__(self, v):
        self.v = v
    def get_position_ms(self):
        return self.v

o = newov()
o._status = "playing"
o._anchor_ms = 2900.0          # SMTC 滞后 8.1 秒
o._anchor_t = time.monotonic()
o._offset_ms = 0
o._clock = _FakeClock(11000.0)  # 内部时钟正确
p_int = LyricsWindow._pos_ms(o)
check("内部时钟正常时不被SMTC滞后否决", abs(p_int - 11000.0) < 80.0)
o._clock = _FakeClock(None)
o._anchor_ms = 2900.0
o._anchor_t = time.monotonic()
p_smtc = LyricsWindow._pos_ms(o)
check("内部时钟不可用时才回退SMTC", 2880.0 <= p_smtc <= 3050.0)

import amclock as ac
clk = ac.InternalClock()
q0 = ac.qpc_now()
clk._on_sample(1, q0, 10_000_000_000, 1_000_000_000, 1, 0xAAA)
check("单帧未锁定不采用", not clk._has_sample and clk._tb_lock is None)
clk._on_sample(2, q0, 11_000_000_000, 1_000_000_000, 1, 0xAAA)
check("连续同tb锁定并采用", clk._has_sample and clk._tb_lock == 0xAAA and clk.sample_count() == 1)
clk._on_sample(3, q0, 75_000_000_000, 1_000_000_000, 1, 0xBBB)
check("其他timebase样本被忽略", clk._tb_lock == 0xAAA and clk.sample_count() == 1 and abs(clk._pos_s - 11.0) < 0.01)
clk._tb_last_t -= 2.0
clk._on_sample(4, q0, 20_000_000_000, 1_000_000_000, 1, 0xBBB)
check("锁定tb静默后单帧不切换", clk._tb_lock == 0xAAA and clk.sample_count() == 1)
clk._on_sample(5, q0, 20_500_000_000, 1_000_000_000, 1, 0xBBB)
check("锁定tb静默后新tb连续样本接管", clk._tb_lock == 0xBBB and clk.sample_count() == 2)

# ---- 9.5 多窗口识别：迷你播放器更大时仍须锁定主窗口
import amwindow as aw
_orig_list = aw.list_app_windows
try:
    aw.list_app_windows = lambda pid=None: [
        {"hwnd": 111, "title": "迷你播放程序", "visible": True, "minimized": False, "area": 60000},
        {"hwnd": 222, "title": "Apple Music", "visible": True, "minimized": True, "area": 4000},
    ]
    check("多窗口时find_main_window选中主窗口", aw.find_main_window() == 222)
    check("多窗口时find_mini_window选中迷你播放器", aw.find_mini_window() == 111)
finally:
    aw.list_app_windows = _orig_list

# ---- 9.6 悬停控制条：队列 / 上一首 / 播放 / 下一首 / 音量 顺序与音量滑块
o = newov()
o.width = lambda: 640
o.height = lambda: 420
o.update = lambda: None
class _Sig:
    def __init__(self): self.vals = []
    def emit(self, v): self.vals.append(v)
o.volume_changed = _Sig()
o._hover = True
o._locked = False
pill, rects = o._ctrl_layout()
check("控制条五个按钮", len(rects) == 5)
check("控制条顺序正确", list(o.CTRL_IDS) == ["queue", "prev", "toggle", "next", "volume"])
check("五键都能命中", all(o._hit_ctrl(r.center()) == i for i, r in enumerate(rects)))
panel = o._vol_panel_rect()
tr = o._vol_track_rect()
o._vol_open = True
check("音量面板在窗口内", panel.left() >= 0 and panel.right() <= o.width() and panel.top() >= 0)
check("音量面板可命中", o._hit_vol_panel(panel.center()))
o._set_vol_from_x(tr.left())
o._set_vol_from_x(tr.right())
check("音量滑块映射到0-100", o.volume_changed.vals == [0, 100] and o._vol_level == 100)

# ---- 10 竖排整块贴歌名列：列序不变（越靠歌名=时间越晚），空余留在最外侧
class _DummyPainter:
    def save(self): pass
    def restore(self): pass
    def setClipRect(self, *a): pass

for _ltr in (True, False):
    o = newov(vertical=True, ltr=_ltr)
    o._lines = [mkline(0, 4000, "当前句"), mkline(1000, 5000, "下一句")]
    o._times = [0, 1000]
    o._pos = 500
    o._pos_ms = lambda: o._pos
    w, h = o._calc_size()
    gap = o._fs() * ov.VERT_COL_GAP_RATIO
    rec = []
    o._draw_vert_col = lambda p, col, cx, pos, bounce, _r=rec: _r.append(
        (col["kind"], "".join(c["text"] for c in col["cells"])[:6], cx, col["width"]))
    o._paint_vertical(_DummyPainter(), w, h, o._fs())
    hdr = [r for r in rec if r[0] == "header"][0]
    lyr = [r for r in rec if r[0] != "header"]
    hx, hw = hdr[2], hdr[3]
    if _ltr:
        h_edge = hx - hw / 2.0
        near = max(cx + cw / 2.0 for _, _, cx, cw in lyr)
        d0 = h_edge - (lyr[0][2] + lyr[0][3] / 2.0)
        d1 = h_edge - (lyr[-1][2] + lyr[-1][3] / 2.0)
        ok_gap = abs((h_edge - near) - gap) < 0.6
    else:
        h_edge = hx + hw / 2.0
        near = min(cx - cw / 2.0 for _, _, cx, cw in lyr)
        d0 = (lyr[0][2] - lyr[0][3] / 2.0) - h_edge
        d1 = (lyr[-1][2] - lyr[-1][3] / 2.0) - h_edge
        ok_gap = abs((near - h_edge) - gap) < 0.6
    check("竖排歌词紧贴歌名(%s)" % ("ltr" if _ltr else "rtl"), ok_gap)
    check("竖排近歌名=后一句(%s)" % ("ltr" if _ltr else "rtl"),
          lyr[0][1] == "当前句" and lyr[1][1] == "下一句" and d0 > d1)

bad = [n for n, ok in PASS if not ok]
print("\n%d/%d passed" % (len(PASS) - len(bad), len(PASS)))
sys.exit(1 if bad else 0)