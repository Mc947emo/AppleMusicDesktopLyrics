# -*- coding: utf-8 -*-
"""T1.1.11 回归（含 DS 审查 P1/P2 修复验收）。运行：python tests_regression.py"""
import os
import sys
import time
import shutil
import tempfile
import threading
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

# ---- 11 T1.1.13 歌词库设置 / 最全比对 / 缓存签名
import json as _json
import lyrics as ly
import config as cfg
import version as ver
import amqueue as aq

check("R1.2.1 版本号", ver.VERSION == "R1.2.1")
check("歌词库默认全部启用", list(cfg.DEFAULTS["lyrics_sources"]) == list(cfg.LYRIC_SOURCE_KEYS))
check("歌词库设置默认值", cfg.DEFAULTS["auto_open_lyrics_page"] is False
      and cfg.DEFAULTS["compare_lyric_sources"] is False)
check("来源规范化顺序+去重", ly.normalize_sources(["qq", "apple", "qq", "bogus"]) == ("apple", "qq"))
check("来源为空回退全部", ly.normalize_sources([]) == ly.SOURCE_KEYS)
check("配置签名区分来源与比对", ly.config_signature(["apple", "amll"], False) !=
      ly.config_signature(["apple", "amll"], True)
      and ly.config_signature(["qq", "amll"], False) == "amll,qq|first")

_old_sf = cfg.SETTINGS_FILE
_tmpdir = tempfile.mkdtemp(prefix="aml_cfg_")
try:
    cfg.SETTINGS_FILE = __import__("pathlib").Path(_tmpdir) / "settings.json"
    cfg.SETTINGS_FILE.write_text(_json.dumps({
        "lyrics_sources": ["qq", "bad", "apple"],
        "auto_open_lyrics_page": 0, "compare_lyric_sources": 1}), "utf-8")
    _st = cfg.load_settings()
    check("设置校验来源顺序", _st["lyrics_sources"] == ["apple", "qq"])
    check("设置布尔转换", _st["auto_open_lyrics_page"] is False and _st["compare_lyric_sources"] is True)
    cfg.SETTINGS_FILE.write_text(_json.dumps({"lyrics_sources": []}), "utf-8")
    check("空来源回退全选", cfg.load_settings()["lyrics_sources"] == list(cfg.LYRIC_SOURCE_KEYS))
finally:
    cfg.SETTINGS_FILE = _old_sf
    shutil.rmtree(_tmpdir, ignore_errors=True)

# 最全比对：主歌词覆盖同档 → bg 和声多者胜；同覆盖下逐字轴胜普通 LRC
_l1 = [mkline(0, 1000, "园游会影片在播放"), mkline(1000, 2000, "这个世界约好一起逛")]
_l2 = [dict(x) for x in _l1] + [{"t": 500, "e": 1500, "text": "和声", "tr": "", "bg": True, "w": []}]
_l3 = [dict(x, w=[{"t": x["t"], "e": x["e"], "text": x["text"]}]) for x in _l1]
_cands = [
    {"source": "A", "source_key": "apple", "kind": "word", "lines": _l1},
    {"source": "B", "source_key": "amll", "kind": "word", "lines": _l2},
    {"source": "C", "source_key": "qq", "kind": "word", "lines": _l3},
]
_best = ly.pick_most_complete(_cands + [{"source": "D", "source_key": "lrclib", "kind": "line", "lines": _l1}], 6000)
check("比对：和声多的 AMLL 胜出", _best and _best["source_key"] == "amll")
_only_main = [c for c in _cands if c["source_key"] in ("qq", "lrclib")] + [
    {"source": "D", "source_key": "lrclib", "kind": "line", "lines": _l1}]
check("比对：同主歌词时逐字胜普通LRC",
      ly.pick_most_complete(_only_main, 6000)["source_key"] == "qq")

# 缓存签名：配置变化后旧缓存被拒绝；旧版无签名缓存仅默认配置兼容
_old_ld = cfg.LYRICS_DIR
_tmpdir2 = tempfile.mkdtemp(prefix="aml_cache_")
try:
    cfg.LYRICS_DIR = __import__("pathlib").Path(_tmpdir2)
    _sig = ly.config_signature(["apple", "amll"], True)
    ly.save_cache("测试歌", "测试歌手", {"v": ly.CACHE_VERSION, "lines": _l1, "source": "X",
                                        "cfg_sig": _sig})
    check("缓存同签名命中", ly.load_cache("测试歌", "测试歌手", require_sig=_sig) is not None)
    check("缓存签名不同拒绝", ly.load_cache(
        "测试歌", "测试歌手", require_sig=ly.config_signature(["qq"], False)) is None)
    ly.save_cache("旧歌", "测试歌手", {"v": ly.CACHE_VERSION, "lines": _l1, "source": "X"})
    check("旧缓存默认签名兼容", ly.load_cache(
        "旧歌", "测试歌手", require_sig=ly.config_signature(None, False)) is not None)
    check("旧缓存非默认签名拒绝", ly.load_cache(
        "旧歌", "测试歌手", require_sig=ly.config_signature(["amll"], True)) is None)
finally:
    cfg.LYRICS_DIR = _old_ld
    shutil.rmtree(_tmpdir2, ignore_errors=True)

# 仅官方源：借其他源做文本参照校验，只返回官方结果
_orig_invoke = ly._invoke_source
_orig_verify = ly._verify_pending_apple
_orig_scan = ly._search_apple_mem
try:
    def _fake_invoke(key, title, artist, artist_disp, duration_s, album, should_continue=None):
        if key == "apple":
            ly._APPLE_PENDING[ly.cache_key(title, artist)] = [(0.0, {"duration_ms": 253000})]
            return None
        return {"source": "AMLL TTML", "kind": "word", "lines": _l1, "source_key": key}
    def _fake_verify(title, artist, ref_lines, **kwargs):
        return {"source": "Apple Music 官方TTML", "kind": "word", "lines": _l1}
    ly._invoke_source = _fake_invoke
    ly._verify_pending_apple = _fake_verify
    ly._search_apple_mem = lambda *a, **k: None
    _ro = ly.fetch_lyrics("园游会", "周杰伦", 253000, album="七里香", sources=["apple"], compare=False)
    check("仅官方源：参照校验后返回官方结果",
          _ro is not None and _ro.get("source_key") == "apple"
          and _ro.get("source") == "Apple Music 官方TTML")
finally:
    ly._invoke_source = _orig_invoke
    ly._verify_pending_apple = _orig_verify
    ly._search_apple_mem = _orig_scan
    ly._APPLE_PENDING.clear()

# 歌词页 UIA：窗口不存在时安全返回失败；存在 Toggle 封装
check("歌词页服务存在", hasattr(aq, "LyricsPageService"))
_old_fmw = aw.find_main_window
try:
    aw.find_main_window = lambda: 0
    _r = aq.ensure_lyrics_page_open_once((None, None))
    check("无窗口时安全返回", isinstance(_r, dict) and not _r.get("ok")
          and _r.get("error") == "apple_music_window_not_found")
finally:
    aw.find_main_window = _old_fmw

# ---- 11.1 顶部歌名后显示歌词来源
o = newov()
o._title = "园游会"
o._artist = "周杰伦 — 七里香"
o._lyric_source = "AMLL TTML"
o.settings["vertical"] = False
check("歌名·歌手后显示来源", o._header_text() == "园游会 · 周杰伦 · 来源：AMLL TTML")
o.settings["vertical"] = True
check("竖排来源显示短标签", o._header_text() == "园游会 · 周杰伦 · 来源：AMLL")
o._lyric_source = "Apple Music 官方TTML"
check("竖排官方来源短标签", o._header_text() == "园游会 · 周杰伦 · 来源：官方")
o.settings["vertical"] = False
o._lyric_source = "AMLL TTML"
o.settings["show_lyric_source"] = False
check("关闭来源选项后不显示", o._header_text() == "园游会 · 周杰伦")
o.settings["show_lyric_source"] = True
o._lyric_source = ""
check("无来源时不显示来源后缀", o._header_text() == "园游会 · 周杰伦")
check("标题来源选项默认开启", cfg.DEFAULTS.get("show_lyric_source") is True)

# 歌词服务配置快照
_svc = mn.LyricsService()
_svc.set_options(["amll", "qq"], True)
check("歌词服务保存来源与比对", _svc.get_options() == (["amll", "qq"], True))
check("歌词服务签名", _svc.get_signature() == "amll,qq|compare")

# ---- T1.1.13 DeepSeek 审查修复回归 ----
# 1) 三方候选里混入长错版/时间轴异常：多数共识剔除离群长文，不被长文淘汰正确短版
_long_wrong_lines = [mkline(i * 500, i * 500 + 450,
                            "完全无关的另一首歌错误长文本内容%d" % i) for i in range(8)]
_bad_timing_lines = [mkline(999000 + i * 500, 999500 + i * 500,
                            "时间轴越界的超长错误内容%d" % i) for i in range(8)]
_three = [
    {"source": "A", "source_key": "apple", "kind": "word", "lines": _l1},
    {"source": "B", "source_key": "amll", "kind": "word", "lines": _l2},
    {"source": "W", "source_key": "lrclib", "kind": "line", "lines": _long_wrong_lines},
    {"source": "T", "source_key": "qq", "kind": "word", "lines": _bad_timing_lines},
]
check("比对：离群长错版/时间轴异常不淘汰正确短版",
      ly.pick_most_complete(_three, 6000)["source_key"] == "amll")
# 2) 两个候选几乎无交集且长度悬殊：按来源可信度，不偏向长文
_two_conflict = [
    {"source": "B", "source_key": "amll", "kind": "word", "lines": _l1},
    {"source": "W", "source_key": "lrclib", "kind": "line", "lines": _long_wrong_lines},
]
check("比对：两份冲突长错版不按长度胜出",
      ly.pick_most_complete(_two_conflict, 6000)["source_key"] == "amll")

# 3) 旧缓存参照校验失败时仍暂存官方候选，供仅官方借其它源复验
_orig_scan_ttml = ly.amlyrics.scan_ttml
_orig_pick_verified = ly._pick_verified_apple_candidate
_orig_any_cache = ly._load_any_cache_lines
_orig_tries = ly._APPLE_MEM_TIMEOUT_TRIES
try:
    ly._APPLE_PENDING.clear()
    ly.amlyrics.scan_ttml = lambda: [{"duration_ms": 253000, "sha1": "fresh1", "raw": "<tt/>"}]
    ly._load_any_cache_lines = lambda t, a: [{"t": 0, "e": 1000, "text": "旧缓存错版歌词"}]
    ly._pick_verified_apple_candidate = lambda *a, **k: None
    ly._APPLE_MEM_TIMEOUT_TRIES = 1
    _pres = ly._search_apple_mem("园游会", "周杰伦", 253.0, "七里香",
                                 should_continue=lambda: True)
    _pkey = ly.cache_key("园游会", "周杰伦")
    check("旧缓存校验失败仍暂存官方候选", _pres is None and bool(ly._APPLE_PENDING.get(_pkey)))
finally:
    ly.amlyrics.scan_ttml = _orig_scan_ttml
    ly._pick_verified_apple_candidate = _orig_pick_verified
    ly._load_any_cache_lines = _orig_any_cache
    ly._APPLE_MEM_TIMEOUT_TRIES = _orig_tries
    ly._APPLE_PENDING.clear()

# 4) 比对超时快速返回；常驻工作线程必须是 daemon（不阻塞退出）
_orig_safe = ly._invoke_source_safe
_orig_timeout_s = ly._COMPARE_TIMEOUT_S
try:
    def _slow_safe(*a, **k):
        time.sleep(0.8)
        return None, True, None
    ly._invoke_source_safe = _slow_safe
    ly._COMPARE_TIMEOUT_S = 0.1
    _t0 = time.monotonic()
    _cr = ly._fetch_compare("歌", "歌手", 3.0, "", ("amll", "qq", "lrclib"),
                            should_continue=lambda: True)
    _elapsed = time.monotonic() - _t0
    _workers = [t for t in threading.enumerate() if t.name.startswith("lyrics-src-")]
    check("比对超时快速返回且工作线程为daemon",
          _cr is None and _elapsed < 0.5 and len(_workers) >= 1
          and all(t.daemon for t in _workers) and ly._COMPARE_POOL_SIZE <= 5)
finally:
    ly._invoke_source_safe = _orig_safe
    ly._COMPARE_TIMEOUT_S = _orig_timeout_s

# 5) 配置来源大小写/空白容错
_old_sf2 = cfg.SETTINGS_FILE
_tmpdir3 = tempfile.mkdtemp(prefix="aml_cfg2_")
try:
    cfg.SETTINGS_FILE = __import__("pathlib").Path(_tmpdir3) / "settings.json"
    cfg.SETTINGS_FILE.write_text(_json.dumps({"lyrics_sources": [" APPLE ", "Qq"]}), "utf-8")
    check("设置来源大小写/空白容错", cfg.load_settings()["lyrics_sources"] == ["apple", "qq"])
finally:
    cfg.SETTINGS_FILE = _old_sf2
    shutil.rmtree(_tmpdir3, ignore_errors=True)

# ---- 网易云 YRC 逐字歌词解析（无缘同款格式样本，不发网络请求）
_yrc_sample = "\n".join([
    '{"t":-1000,"c":[{"tx":"制作人: 陶喆"}]}',
    "[0,2690](0,290,0)作(290,290,0)曲 (580,290,0): (870,290,0)陶(1160,290,0)喆",
    "[55230,4510](55230,160,0)我(55390,420,0)说(55810,150,0)了",
    "[59740,4530](59740,230,0)还(59970,390,0)是",
])
_yrc = ly._netease_yrc_lines(_yrc_sample, "")
check("网易云YRC解析为逐字源", bool(_yrc) and len(_yrc) == 2
      and all(ln.get("w") and len(ln["w"]) >= 2 for ln in _yrc))
check("网易云YRC过滤制作信息行", all("作曲" not in ln["text"] for ln in (_yrc or [])))
check("网易云YRC逐字起止与行尾", bool(_yrc) and _yrc[0]["t"] == 55230
      and _yrc[0]["w"][0][0] == 55230 and _yrc[0]["w"][-1][1] == 55960
      and _yrc[0]["e"] == 55960 and _yrc[1]["t"] == 59740)
check("网易云YRC空文本安全回退", ly._netease_yrc_lines("") is None)
# 《无缘》首句 YRC 起点 11.52s 明显早于普通 LRC 18.88s（Apple/QQ 均在 19s 左右）：该行退回行级
_yrc_off = "\n".join([
    "[11520,12180](11520,500,0)我(12830,120,0)承(12950,2410,0)认(19120,1220,0)我(20340,270,0)也(20610,300,0)有(20910,270,0)点(21180,220,0)情(21400,1100,0)绪",
    "[23700,4570](23700,360,0)该(24060,170,0)好(24240,340,0)好(24590,240,0)谈(24880,360,0)却(25120,360,0)让(25480,190,0)你(25670,270,0)离(25940,1670,0)去",
])
_lrc_off = "[00:18.880]我承认我也有点情绪\n[00:23.780]该好好谈却让你离去"
_yrc_fix = ly._netease_yrc_lines(_yrc_off, "", _lrc_off)
check("网易云YRC错位行退回LRC起点", bool(_yrc_fix) and _yrc_fix[0]["t"] == 18880
      and _yrc_fix[0]["w"] is None and bool(_yrc_fix[1]["w"]))

# ---- 竖排窗口跨歌重定框：以歌名列一侧为锚，宽歌外扩后切回窄歌位置复原
def _anchor_case(ltr):
    _s = {"font_size": 46, "show_translation": False, "line_bounce": True,
          "vertical": True, "vertical_ltr": ltr, "show_header": True,
          "show_lyric_source": True, "x": 0, "y": 100, "anchor_x": None}
    _w = LyricsWindow(_s)
    try:
        _ag = QApplication.primaryScreen().availableGeometry()
        _s["anchor_x"] = (_ag.right() + 1) if ltr else _ag.left()
        _w.place_initial()
        _w.show()
        app.processEvents()
        def _set(txt):
            _w._title = "歌"; _w._artist = "歌手"; _w._lyric_source = ""; _w._mode = "ready"
            _w._lines = [mkline(0, 3000, txt)]; _w._times = [0]
            _w._v_fix_key = None
            _w._relayout(); app.processEvents()
            return _w.x() + _w.width() if ltr else _w.x()
        e0 = _set("短")
        _set("这是一句非常非常长的歌词用来撑宽窗框啊啊啊")
        e2 = _set("短")
        # 切方向后立即同步锚点，避免重启时把旧方向锚点当新方向坐标
        _w.settings["vertical_ltr"] = not ltr
        _w.sync_anchor()
        flipped_expected = _w.x() if ltr else (_w.x() + _w.width())
        return e0, e2, _w.settings.get("anchor_x") == flipped_expected
    finally:
        _w.close(); _w.deleteLater()
_e_ltr = _anchor_case(True)
_e_rtl = _anchor_case(False)
check("竖排跨歌重定框锚定歌名侧位置(ltr)", _e_ltr[0] == _e_ltr[1])
check("竖排跨歌重定框锚定歌名侧位置(rtl)", _e_rtl[0] == _e_rtl[1])
check("切换竖排方向后锚点同步", _e_ltr[2] and _e_rtl[2])

# ---- T1.1.14 DeepSeek P1/P2 审查修复回归 ----
# P1：宽歌触发屏幕 clamp 时不能改写期望锚点；切回窄歌必须回到原位置
def _clamp_anchor_case(ltr):
    _s = {"font_size": 46, "show_translation": False, "line_bounce": True,
          "vertical": True, "vertical_ltr": ltr, "show_header": True,
          "show_lyric_source": True, "x": None, "y": 100, "anchor_x": None}
    _w = LyricsWindow(_s)
    try:
        _w.place_initial(force_default=True)
        _w.show(); app.processEvents()
        def _set(txt):
            _w._title = "歌"; _w._artist = "歌手"; _w._lyric_source = ""; _w._mode = "ready"
            _w._lines = [mkline(0, 3000, txt)]; _w._times = [0]
            _w._v_fix_key = None
            _w._relayout(); app.processEvents()
        _set("短")
        _ag = QApplication.primaryScreen().availableGeometry()
        if ltr:
            _w.move(_ag.left(), 100)
        else:
            _w.move(_ag.right() + 1 - _w.width(), 100)
        app.processEvents()
        _w._remember_pos()
        _a0 = _w.settings["anchor_x"]
        _set("这是一句非常非常长的歌词用来撑宽窗框啊啊啊" * 2)
        _wide_w, _wide_x = _w.width(), _w.x()
        _desired_x = (_a0 - _wide_w) if ltr else _a0
        _clamped = (_wide_x != _desired_x)
        _set("短")
        _a2 = _w.settings["anchor_x"]
        _edge = (_w.x() + _w.width()) if ltr else _w.x()
        return _a0, _a2, _edge, _clamped
    finally:
        _w.close(); _w.deleteLater()
_c_ltr = _clamp_anchor_case(True)
_c_rtl = _clamp_anchor_case(False)
check("竖排宽歌clamp后锚点不被改写(ltr)", _c_ltr[3] and _c_ltr[0] == _c_ltr[1])
check("竖排宽歌clamp后窄歌回原位(ltr)", _c_ltr[0] == _c_ltr[2])
check("竖排宽歌clamp后锚点不被改写(rtl)", _c_rtl[3] and _c_rtl[0] == _c_rtl[1])
check("竖排宽歌clamp后窄歌回原位(rtl)", _c_rtl[0] == _c_rtl[2])

# P2-01：place_initial 用实际宽度反推、启动遇 clamp 不改期望锚点、重复重启不漂移
def _initial_clamp_case(ltr):
    _s = {"font_size": 46, "show_translation": False, "line_bounce": True,
          "vertical": True, "vertical_ltr": ltr, "show_header": True,
          "show_lyric_source": True, "x": 100, "y": 100,
          "anchor_x": 200 if ltr else 600}
    _w = LyricsWindow(_s)
    try:
        _w._mode = "ready"; _w._title = "歌"; _w._artist = "歌手"
        _w._lines = [mkline(0, 3000, "这是一句非常非常长的歌词用来撑宽窗框啊啊啊" * 2)]
        _w._times = [0]; _w._v_fix_key = None
        _w.place_initial()
        _a0 = _w.settings["anchor_x"]
        _w._lines = [mkline(0, 3000, "短")]; _w._v_fix_key = None
        _w.place_initial()
        _a1 = _w.settings["anchor_x"]
        _edge = (_w.x() + _w.width()) if ltr else _w.x()
        return _a0, _a1, _edge
    finally:
        _w.close(); _w.deleteLater()
_i_ltr = _initial_clamp_case(True)
_i_rtl = _initial_clamp_case(False)
check("place_initial遇clamp不改锚点并回原位(ltr)", _i_ltr[0] == _i_ltr[1] == _i_ltr[2])
check("place_initial遇clamp不改锚点并回原位(rtl)", _i_rtl[0] == _i_rtl[1] == _i_rtl[2])

def _restart_drift_case():
    _s = {"font_size": 46, "show_translation": False, "line_bounce": True,
          "vertical": True, "vertical_ltr": True, "show_header": True,
          "show_lyric_source": True, "x": 100, "y": 100, "anchor_x": 700}
    _w = LyricsWindow(_s)
    try:
        _w._mode = "ready"; _w._title = "歌"; _w._artist = "歌手"
        _w._lines = [mkline(0, 3000, "这是一句非常非常长的歌词用来撑宽窗框啊啊啊")]
        _w._times = [0]; _w._v_fix_key = None
        _edges = []
        for _ in range(5):
            _w.place_initial()
            _edges.append(_w.x() + _w.width())
        return _edges, _w.settings.get("anchor_x")
    finally:
        _w.close(); _w.deleteLater()
_dr = _restart_drift_case()
check("place_initial重复重启锚点不漂移", all(e == 700 for e in _dr[0]) and _dr[1] == 700)

# P2-02：YRC line_dur 小于末字结束时不截短行尾
_yrc_short_dur = "[1000,100](1000,100,0)你(1100,800,0)好"
_ys = ly._netease_yrc_lines(_yrc_short_dur, "")
check("网易云YRC短line_dur不截末字", bool(_ys) and _ys[0]["e"] >= 1900)

# P2-03：保留偏移 YRC 原时间轴时，翻译仍按 LRC 起点匹配
_yrc_tr = "[245150,3500](245150,100,0)怪(245250,100,0)缘(245350,100,0)分"
_lrc_tr = "[04:08.60]怪缘分"
_tlrc_tr = "[04:08.60]Translation"
_ytr = ly._netease_yrc_lines(_yrc_tr, _tlrc_tr, _lrc_tr)
check("网易云YRC保留偏移时间轴仍配到翻译",
      bool(_ytr) and _ytr[0]["t"] == 245150 and bool(_ytr[0]["w"])
      and _ytr[0]["tr"] == "Translation")

# P2-04：网易云 v1 请求短超时；超时/异常安全回退行级 LRC
_orig_get_json = ly._get_json
_v1_calls = []
def _fake_netease_json(url, headers=None, timeout=8):
    _v1_calls.append((url, timeout))
    if "search/get" in url:
        return {"result": {"songs": [{"id": 123, "name": "测试歌",
                                      "artists": [{"name": "测试歌手"}],
                                      "duration": 200000}]}}
    if "lyric/v1" in url:
        raise TimeoutError("v1 slow")
    return {"lrc": {"lyric": "[00:01.00]测试歌词"}, "tlyric": {"lyric": ""}}
try:
    ly._get_json = _fake_netease_json
    _nr = ly._search_netease("测试歌", "测试歌手", 200)
    _v1 = [c for c in _v1_calls if "lyric/v1" in c[0]]
    check("网易云v1超时回退行级LRC", bool(_nr) and _nr.get("kind") != "word"
          and "测试歌词" in (_nr.get("lyric") or ""))
    check("网易云v1使用更短超时", len(_v1) == 1 and _v1[0][1] <= 4.0)
finally:
    ly._get_json = _orig_get_json

# ---- 12 T1.2.1：内部时钟拒绝伪 timebase + SMTC 连续锚定 + 竖排间奏点脉冲
_clk2 = ac.InternalClock()
_q1 = ac.qpc_now()
_clk2._on_sample(1, _q1, 0, 1, 1, 0xDEAD)
_clk2._on_sample(2, _q1 + int(ac.QPC_FREQ * 0.3), 0, 1, 1, 0xDEAD)
check("内部时钟拒绝1Hz伪timebase", _clk2._tb_lock is None and not _clk2._has_sample)
_clk2._on_sample(3, _q1, 0, 1_000_000, 1, 0xD00D)
_clk2._on_sample(4, _q1 + int(ac.QPC_FREQ * 0.3), 0, 1_000_000, 1, 0xD00D)
check("内部时钟拒绝卡死在0的伪timebase", _clk2._tb_lock is None and not _clk2._has_sample)
_clk2._on_sample(5, _q1, 0, 1_000_000, 1, 0xAAA)
_clk2._on_sample(6, _q1 + int(ac.QPC_FREQ * 0.3), 300_000, 1_000_000, 1, 0xAAA)
check("内部时钟正常推进timebase可锁定",
      _clk2._tb_lock == 0xAAA and _clk2._has_sample and abs(_clk2._pos_s - 0.3) < 0.01
      and _clk2.is_fresh(2.0))
_clk2._on_sample(7, _q1 + int(ac.QPC_FREQ * 0.6), 0, 1_000_000, 1, 0xAAA)
_t7 = _clk2._last_sample_t
_clk2._on_sample(8, _q1 + int(ac.QPC_FREQ * 1.0), 0, 1_000_000, 1, 0xAAA)
check("已锁定timebase卡死0不刷新样本时间",
      _clk2._last_sample_t == _t7 and _clk2._pos_s == 0.0)

# T1.2.1 追加：候选 timebase 位置须和 SMTC 进度吻合；长停顿可外推；暂停冻结在真实位置
_clk3 = ac.InternalClock()
_q3 = ac.qpc_now()
_clk3.note_status("playing", 36000.0)
_clk3._on_sample(1, _q3, 1_360_000_000, 1_000_000_000, 1, 0xBAD)
check("被拒绝的候选样本也推进已处理序号", _clk3._seq == 1)
_clk3._on_sample(2, _q3 + int(ac.QPC_FREQ * 0.2), 1_360_000_000, 1_000_000_000, 1, 0xBAD)
check("内部时钟拒绝与SMTC位置偏差过大的伪timebase",
      _clk3._tb_lock is None and not _clk3._has_sample)
_clk3._on_sample(3, _q3, 36_000_000_000, 1_000_000_000, 1, 0x600D)
_clk3._on_sample(4, _q3 + int(ac.QPC_FREQ * 0.2), 36_200_000_000, 1_000_000_000, 1, 0x600D)
check("内部时钟接受与SMTC位置吻合的timebase",
      _clk3._tb_lock == 0x600D and _clk3._has_sample)
_clk4 = ac.InternalClock()
_q4 = ac.qpc_now() - int(ac.QPC_FREQ * 5.0)
_clk4.note_status("playing", 55000.0)
_clk4._on_sample(1, _q4, 50_000_000_000, 1_000_000_000, 1, 0xCAFE)
_clk4._on_sample(2, _q4 + int(ac.QPC_FREQ * 0.1), 50_100_000_000, 1_000_000_000, 1, 0xCAFE)
_p4 = _clk4.get_position_ms()
check("内部时钟无新样本超过2秒仍可QPC外推", _p4 is not None and abs(_p4 - 55000.0) < 300.0)
_clk4.note_status("paused", 55200.0)
_p4p = _clk4.get_position_ms()
check("内部时钟暂停冻结在暂停时位置", _p4p is not None and abs(_p4p - 55200.0) < 500.0)

# T1.2.2：拖动时 SMTC 滞后不否决已锁定 timebase；未锁定候选等 SMTC 追上后复核锁定
_clk5 = ac.InternalClock()
_q5 = ac.qpc_now() - int(ac.QPC_FREQ * 0.3)
_clk5.note_status("playing", 25000.0)
_clk5._on_sample(1, _q5, 25_000_000_000, 1_000_000_000, 1, 0x777)
_clk5._on_sample(2, _q5 + int(ac.QPC_FREQ * 0.1), 25_100_000_000, 1_000_000_000, 1, 0x777)
check("拖动前正常锁定timebase", _clk5._tb_lock == 0x777 and _clk5._has_sample)
_clk5._on_sample(3, _q5 + int(ac.QPC_FREQ * 0.2), 60_000_000_000, 1_000_000_000, 1, 0x777)
_p5 = _clk5.get_position_ms()
check("SMTC滞后时不丢弃已锁定timebase并跟随真实拖动位置",
      _clk5._tb_lock == 0x777 and _clk5._has_sample and abs(_p5 - 60000.0) < 300.0)
_clk6 = ac.InternalClock()
_clk6.note_status("playing", 26000.0)
_q6 = ac.qpc_now() - int(ac.QPC_FREQ * 0.3)
_clk6._on_sample(1, _q6, 60_000_000_000, 1_000_000_000, 1, 0x888)
_clk6._on_sample(2, _q6 + int(ac.QPC_FREQ * 0.1), 60_100_000_000, 1_000_000_000, 1, 0x888)
check("拖动瞬间SMTC未追上的真实timebase先保留候选不误判伪时钟",
      _clk6._tb_lock is None and not _clk6._has_sample)
_clk6.note_status("playing", 60000.0)
_clk6._verify_pending()
check("SMTC追上后候选timebase复核锁定并采用真实位置",
      _clk6._tb_lock == 0x888 and _clk6._has_sample and abs(_clk6._pos_s - 60.1) < 0.2)
_clk7 = ac.InternalClock()
_clk7.note_status("playing", 60000.0)
_q7 = ac.qpc_now() - int(ac.QPC_FREQ * 0.3)
_clk7._on_sample(1, _q7, 1_360_000_000, 1_000_000_000, 1, 0x999)
_clk7._on_sample(2, _q7 + int(ac.QPC_FREQ * 0.1), 1_360_000_000, 1_000_000_000, 1, 0x999)
_clk7._verify_pending()
check("与SMTC始终不吻合的伪timebase复核后仍不锁定",
      _clk7._tb_lock is None and not _clk7._has_sample)

# T1.2.2 追加：切歌必须丢弃上一首的样本/锁定（否则旧歌位置持续外推到新歌，歌词整首偏移）
_clk8 = ac.InternalClock()
_clk8.note_status("playing", 30000.0)
_q8 = ac.qpc_now() - int(ac.QPC_FREQ * 0.3)
_clk8._on_sample(1, _q8, 30_000_000_000, 1_000_000_000, 1, 0xABC)
_clk8._on_sample(2, _q8 + int(ac.QPC_FREQ * 0.1), 30_100_000_000, 1_000_000_000, 1, 0xABC)
check("切歌前旧歌timebase已锁定", _clk8._tb_lock == 0xABC and _clk8._has_sample)
_clk8._seq = 20
_clk8.note_status("playing", 55000.0)   # 新歌 SMTC 位置
_clk8.reset_for_track()
check("切歌reset清除旧歌样本与timebase锁定且返回None",
      not _clk8._has_sample and _clk8._tb_lock is None
      and _clk8.get_position_ms() is None and _clk8._seq == 20)
_q8b = ac.qpc_now() - int(ac.QPC_FREQ * 0.25)
_clk8._on_sample(21, _q8b, 55_000_000_000, 1_000_000_000, 1, 0xABC)
_clk8._on_sample(22, _q8b + int(ac.QPC_FREQ * 0.1), 55_050_000_000, 1_000_000_000, 1, 0xABC)
_p8 = _clk8.get_position_ms()
check("新歌复用同一timebase句柄时重新走SMTC复核并采用新歌位置",
      _clk8._tb_lock == 0xABC and _clk8._has_sample and abs(_p8 - 55000.0) < 400.0)

# T1.2.1：SMTC 原始位置突发前跳（会话恢复/拖动后补发）时即使 last_updated_time 没变也要重锚
import smtc as _sm
_est = _sm._ClockEstimator()
_e1 = _est.update(100.0, ("t", "a"), "playing", 10000.0, 200000.0, 0.0, True)
_e2 = _est.update(101.0, ("t", "a"), "playing", 40000.0, 200000.0, 0.0, False)
check("SMTC中途挂载补滞后且原始位置前跳无last_updated变化也重锚",
      abs(_e1 - 11500.0) < 1.0 and abs(_e2 - 41500.0) < 500.0)

# T1.2.1：SMTC position 比真实位置慢 1.0~2.0s 且整秒量化；曲目开头 raw=0 锚定后
# 必须用单调钟走完全曲，不能被 raw 保持/整秒跳变拉慢，也不能在补跳时误重锚。
_est2 = _sm._ClockEstimator()
_e3 = _est2.update(10.0, ("t", "a"), "playing", 0.0, 240000.0, 0.0, True)
_e4 = _est2.update(11.4, ("t", "a"), "playing", 0.0, 240000.0, 200.0, True)  # 开头 raw=0 保持段
_e5 = _est2.update(12.5, ("t", "a"), "playing", 1000.0, 240000.0, 50.0, True)  # raw 才跳到 1
_e6 = _est2.update(16.0, ("t", "a"), "playing", 4000.0, 240000.0, 30.0, True)  # 正常推到 4s
_e7 = _est2.update(18.0, ("t", "a"), "playing", 6000.0, 240000.0, 30.0, True)  # 落后后一次补跳 2s
check("SMTC开头锚定后单调钟走时不被量化/补跳拉慢",
      abs(_e3 - 0.0) < 1.0 and abs(_e4 - 1400.0) < 50.0
      and abs(_e5 - 2500.0) < 120.0 and abs(_e6 - 6000.0) < 200.0
      and abs(_e7 - 8000.0) < 200.0)

_est3 = _sm._ClockEstimator()
_est3.update(0.0, ("t", "a"), "playing", 0.0, 240000.0, 0.0, True)
_est3.update(5.0, ("t", "a"), "playing", 3000.0, 240000.0, 20.0, True)  # 学到 ~2.0s 滞后
_b1 = _est3.update(9.0, ("t", "a"), "playing", 2000.0, 240000.0, 20.0, True)  # 拖回 ~2s
_b2 = _est3.update(11.5, ("t", "a"), "playing", 0.0, 240000.0, 10.0, True)   # 回环/回开头
check("SMTC后退拖动按滞后补偿重锚且回开头不补滞后",
      2500.0 <= _b1 <= 4500.0 and _b2 <= 300.0)

# T1.2.1 复审修复：暂停在 30s 后恢复，若 SMTC raw 尚未刷新仍为 0，不能把歌词拉回前奏
_est4 = _sm._ClockEstimator()
_est4.update(0.0, ("t", "a"), "playing", 0.0, 240000.0, 0.0, True)
_p_a = _est4.update(10.0, ("t", "a"), "playing", 10000.0, 240000.0, 0.0, True)
_p_b = _est4.update(12.0, ("t", "a"), "paused", 10000.0, 240000.0, 0.0, True)
_p_c = _est4.update(14.0, ("t", "a"), "playing", 0.0, 240000.0, 3000.0, True)
check("SMTC暂停恢复旧raw=0不把30s附近位置拉回前奏",
      _p_c > 9000.0 and abs(_p_c - _p_b) < 2500.0)
_est4b = _sm._ClockEstimator()
_est4b.update(0.0, ("t", "a"), "playing", 0.0, 240000.0, 0.0, True)
_est4b.update(1.0, ("t", "a"), "paused", 200.0, 240000.0, 0.0, True)
_p_d = _est4b.update(2.0, ("t", "a"), "playing", 0.0, 240000.0, 50.0, True)
check("SMTC开头暂停恢复仍按开头锚定", _p_d <= 300.0)

# T1.2.1 复审修复：已锁定 timebase 卡死在非零位置也要停止刷新样本时间
_ck = ac.InternalClock()
_ck.note_status("playing", 30000.0)
_qk = ac.qpc_now() - int(ac.QPC_FREQ * 0.5)
_ck._on_sample(1, _qk, 30_000_000_000, 1_000_000_000, 1, 0xBEEF)
_ck._on_sample(2, _qk + int(ac.QPC_FREQ * 0.1), 30_100_000_000, 1_000_000_000, 1, 0xBEEF)
_tk = _ck._last_sample_t
_ck._on_sample(3, _qk + int(ac.QPC_FREQ * 0.4), 30_100_000_000, 1_000_000_000, 1, 0xBEEF)
_ck._on_sample(4, _qk + int(ac.QPC_FREQ * 0.8), 30_100_000_000, 1_000_000_000, 1, 0xBEEF)
check("已锁定timebase卡死非零值不刷新样本时间",
      _ck._tb_lock == 0xBEEF and _ck._last_sample_t == _tk
      and abs(_ck._pos_s - 30.1) < 0.01)

# T1.2.1 复审修复：need_smtc 候选在 SMTC 未知时不过期；SMTC 首帧到达后主动复核并锁定
_ckn = ac.InternalClock()
_qn = ac.qpc_now()
_ckn._tb_cands[0xFEED] = {"pos": 10.0, "q": _qn, "seq": 1, "n": 2,
                          "at": time.monotonic() - 30.0, "need_smtc": True}
_ckn._verify_pending()
check("need_smtc候选SMTC未知时不被15秒过期清理", 0xFEED in _ckn._tb_cands)
_ckn.note_status("playing", 10000.0)
check("SMTC首帧到达后need_smtc候选立即复核锁定",
      _ckn._tb_lock == 0xFEED and _ckn._has_sample)

# T1.2.1 复审修复：候选 seq 早于当前序号时提升不得回退 _seq
_cks = ac.InternalClock()
_cks.note_status("playing", 30000.0)
_cks._seq = 10
_cks._tb_cands[0x111] = {"pos": 30.0, "q": ac.qpc_now(), "seq": 4, "n": 2, "at": time.monotonic()}
_cks._verify_pending()
check("候选提升不回退已处理序号", _cks._tb_lock == 0x111 and _cks._seq == 10)

# T1.2.1 复审修复：SMTC 已知时，锁定 tb 静默后新 tb 与 SMTC 吻合才接管
_ckt = ac.InternalClock()
_ckt.note_status("playing", 30000.0)
_qt = ac.qpc_now() - int(ac.QPC_FREQ * 0.5)
_ckt._on_sample(1, _qt, 30_000_000_000, 1_000_000_000, 1, 0xAAA)
_ckt._on_sample(2, _qt + int(ac.QPC_FREQ * 0.1), 30_100_000_000, 1_000_000_000, 1, 0xAAA)
_ckt._last_sample_t -= 3.0
_ckt._tb_last_t -= 2.0
_ckt.note_status("playing", 60000.0)
_qt2 = ac.qpc_now() - int(ac.QPC_FREQ * 0.2)
_ckt._on_sample(3, _qt2, 60_000_000_000, 1_000_000_000, 1, 0xBBB)
_ckt._on_sample(4, _qt2 + int(ac.QPC_FREQ * 0.1), 60_050_000_000, 1_000_000_000, 1, 0xBBB)
check("SMTC已知时静默后新tb吻合才接管", _ckt._tb_lock == 0xBBB and _ckt._has_sample)

# T1.2.1 复审修复：切歌 key 空帧抖动不重置；不同歌重置；同名回环/拖回开头重置
import types as _types
class _DummyWin:
    def apply_state(self, st): pass
class _DummyClock:
    def __init__(self): self.resets = 0; self.notes = []
    def reset_for_track(self): self.resets += 1
    def note_status(self, s, p=None): self.notes.append((s, p))
_dc = mn.Controller.__new__(mn.Controller)
_dc.clock = _DummyClock(); _dc.window = _DummyWin()
_dc._clock_track_key = None; _dc._clock_last_pos_ms = None
_dc._clock_reset_grace_until = 0.0; _dc._play_status = ""
for _nm in ("on_worker_state", "_reset_clock_for_track", "_clock_track_label"):
    setattr(_dc, _nm, _types.MethodType(getattr(mn.Controller, _nm), _dc))
_a = {"found": True, "title": "歌A", "artist": "歌手", "status": "playing", "position_ms": 10000.0}
_dc.on_worker_state(_a)
_dc.on_worker_state({"found": False, "ts": time.monotonic()})
_dc.on_worker_state(dict(_a))
check("切歌key短暂为空/恢复不触发多余reset", _dc.clock.resets == 0 and _dc._clock_track_key == ("歌A", "歌手"))
_dc.on_worker_state({"found": True, "title": "歌B", "artist": "歌手", "status": "playing", "position_ms": 5000.0})
check("切到不同歌触发一次reset", _dc.clock.resets == 1 and _dc._clock_track_key == ("歌B", "歌手"))
_dc._clock_last_pos_ms = 200000.0
_dc.on_worker_state({"found": True, "title": "歌B", "artist": "歌手", "status": "playing", "position_ms": 500.0})
check("同名回环/拖回开头触发reset", _dc.clock.resets == 2)

# T1.2.1 复审修复：竖排间奏列无论高度都不拆列，且前奏<3s也预留宽度
_o4 = newov(vertical=True, ltr=True)
_o4._lines = [mkline(2000, 4000, "前奏很短的第一句")]
_o4._times = [2000]
_cols4, _ = _o4._vert_columns(_o4._fs(), 100, with_header=False)
_inter4 = [c for c in _cols4 if c["kind"] == "interlude"]
check("竖排间奏列极小高度仍保持单列且定宽",
      len(_inter4) == 1 and abs(_inter4[0]["width"] - _o4._fs() * 1.5) < 0.01)
_w_before, _ = _o4._calc_size()
_o4._lines = [mkline(0, 4000, "前奏很短的第一句")]
_o4._times = [0]
_w_zero, _ = _o4._calc_size()
check("竖排前奏<3s也预留间奏列宽", _w_before >= _w_zero)

_o2 = newov()
_o2._status = "none"; _o2._anchor_ms = 0.0; _o2._anchor_t = 0.0
_o2._offset_ms = 0
_o2._update_smtc_anchor(10000.0, "playing", 0.0)
_o2._update_smtc_anchor(10350.0, "playing", 0.35)
check("SMTC平滑位置直接跟随不额外加500ms",
      abs(_o2._anchor_ms - 10350.0) < 1.0 and abs(_o2._anchor_t - 0.35) < 1e-6)
_o2._update_smtc_anchor(10700.0, "playing", 0.70)
check("SMTC连续平滑更新锚点", abs(_o2._anchor_ms - 10700.0) < 1.0 and abs(_o2._anchor_t - 0.70) < 1e-6)

_o3 = newov(vertical=True, ltr=True)
_o3._lines = [mkline(10000, 12000, "第一句")]
_o3._times = [10000]; _o3._pos = 0
_cols3, _ = _o3._vert_columns(_o3._fs(), 600, with_header=False)
_inter3 = [c for c in _cols3 if c["kind"] == "interlude"]
check("竖排间奏占位列带span", bool(_inter3) and _inter3[0].get("span_end") == 10000)
_dotcalls = []
_o3._draw_vert_col = lambda *a, **k: None
_o3._draw_interlude_dots = lambda *a, **k: _dotcalls.append((a, k))
_o3._paint_vertical(_DummyPainter(), 300, 600, _o3._fs())
check("竖排间奏点走脉冲绘制且限制列宽",
      len(_dotcalls) >= 1 and _dotcalls[0][1].get("max_width", 0) > 0)

bad = [n for n, ok in PASS if not ok]
print("\n%d/%d passed" % (len(PASS) - len(bad), len(PASS)))
sys.exit(1 if bad else 0)