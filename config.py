# -*- coding: utf-8 -*-
"""路径与本地设置。"""
import json
import sys
from pathlib import Path

APP_NAME = "Apple Music 桌面歌词"


def app_dir() -> Path:
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent


DATA_DIR = app_dir() / "data"
LYRICS_DIR = DATA_DIR / "lyrics"
SETTINGS_FILE = DATA_DIR / "settings.json"
LOG_FILE = DATA_DIR / "app.log"

DEFAULTS = {
    "x": None,
    "y": None,
    "anchor_x": None,          # 竖排重定框时保持不动的锚定边（ltr=右边，rtl=左边）
    "font_size": 36,
    "show_translation": True,
    "show_header": True,       # 歌词上方常驻显示「歌名 · 歌手」
    "line_bounce": True,       # 逐字弹跳：每个字/词唱到后轻微上浮、放大再回弹
    "vertical": False,         # 竖排（竖写）歌词：列从右往左、字从上往下
    "vertical_ltr": False,     # 竖排列方向：False=从右往左（传统），True=从左往右
    "locked": False,
    "force_topmost": True,     # 定时强制置顶，防止新窗口盖住歌词
    "visible": True,
    # 按歌记忆的歌词偏移：{cache_key: 毫秒}，正数 = 歌词提前。不同音源的混音/前奏长度不同，每首歌单独记
    "song_offsets": {},
    # 旧版时钟偏移迁移标记：必须保存在设置里，否则每次启动都会把 song_offsets 清空
    "clock_v102": False,
    # cache_key v2（保留版本信息）迁移标记：同上，必须在 DEFAULTS 里才能跨重启保留
    "cache_key_v2": False,
    # 歌词库设置（T1.1.13）：
    # - auto_open_lyrics_page：下一首预取后自动打开 Apple Music 歌词页，让官方 TTML 进内存
    #   （真实 UIA 路径待实机验证，测试版默认关闭，可在「歌词库设置」手动开启）
    # - compare_lyric_sources：抓取多个已选歌词库并按完整度比较，选出最全的一份
    # - lyrics_sources：启用的歌词库 key（按 lyrics.SOURCE_KEYS 的固定优先级顺序）
    "auto_open_lyrics_page": False,
    "compare_lyric_sources": False,
    "lyrics_sources": ["apple", "amll", "qq", "lrclib", "netease"],
    # 在顶部「歌名 · 歌手」后显示「来源：xxx」
    "show_lyric_source": True,
}

LYRIC_SOURCE_KEYS = ("apple", "amll", "qq", "lrclib", "netease")


def ensure_dirs() -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    LYRICS_DIR.mkdir(parents=True, exist_ok=True)


def load_settings() -> dict:
    s = dict(DEFAULTS)
    try:
        if SETTINGS_FILE.exists():
            raw = json.loads(SETTINGS_FILE.read_text("utf-8"))
            if isinstance(raw, dict):
                for k in DEFAULTS:
                    if k in raw:
                        s[k] = raw[k]
    except Exception:
        pass
    if not isinstance(s.get("song_offsets"), dict):
        s["song_offsets"] = {}
    # 歌词库选择必须是有效 key 的非空列表；旧配置缺失时默认全选
    src = s.get("lyrics_sources")
    if isinstance(src, str):
        src = [src]
    if not isinstance(src, (list, tuple)):
        src = []
    wanted = {str(x).strip().lower() for x in src}
    picked = [k for k in LYRIC_SOURCE_KEYS if k in wanted]
    s["lyrics_sources"] = picked or list(LYRIC_SOURCE_KEYS)
    s["auto_open_lyrics_page"] = bool(s.get("auto_open_lyrics_page", False))
    s["compare_lyric_sources"] = bool(s.get("compare_lyric_sources", False))
    s["show_lyric_source"] = bool(s.get("show_lyric_source", True))
    return s


def save_settings(s: dict) -> None:
    try:
        ensure_dirs()
        tmp = SETTINGS_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(s, ensure_ascii=False, indent=2), "utf-8")
        tmp.replace(SETTINGS_FILE)
    except Exception:
        pass