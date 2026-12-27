# -*- coding: utf-8 -*-
"""歌词抓取 / LRC / QRC 解析 / 本地缓存。

数据源（按优先级）：
  1. Apple Music 官方 TTML（只读 AppleMusic.exe 进程内存里当前加载的歌词）
  2. AMLL TTML 词库（第三方 Apple Music TTML 镜像，覆盖不全）
  3. QQ 音乐 QRC（逐字时间轴，直接解密 musicu 接口返回的加密串）
  4. QQ 音乐普通 LRC（QRC 拿不到时的兜底）
  5. LRCLIB（开放接口，无需鉴权）
  6. 网易云音乐（公开检索接口）
歌词统一转换成简体中文后展示。
"""
import base64
import bisect
from concurrent.futures import FIRST_COMPLETED, Future, wait
import hashlib
import html
import json
import logging
import os
import queue
import re
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

import amlyrics
import config
import qrc_codec
import ttml_codec

# 缓存结构版本：7 = 网易云 YRC 逐字歌词 + T1.1.14 交叉校验（旧 v6 行级网易云缓存全部失效重抓）；
# 6 = 官方 TTML 必须文本校验 + cache_key 保留版本信息（Live/feat 不再撞 key）。
CACHE_VERSION = 7

# 歌词库 key 与展示名（固定优先级顺序：官方 > AMLL > QQ > LRCLIB > 网易云）
SOURCE_KEYS = ("apple", "amll", "qq", "lrclib", "netease")
SOURCE_LABELS = {
    "apple": "官方 Apple Music TTML",
    "amll": "AMLL TTML",
    "qq": "QQ 音乐",
    "lrclib": "LRCLIB",
    "netease": "网易云音乐",
}
_SOURCE_PRIORITY = {k: i for i, k in enumerate(SOURCE_KEYS)}
_COMPARE_TIMEOUT_S = 5.0
_COMPARE_COVERAGE_TOL = 0.02   # 主歌词覆盖率差 < 2% 视为同档，再比和声/逐字
_COMPARE_MIN_COVERAGE = 0.55   # 多候选时覆盖率低于此值视为错歌/残片
_COMPARE_DROP_GAP = 0.25       # 比最高覆盖率低超过 25% 直接淘汰
_NETEASE_YRC_TIMEOUT_S = 3.5   # v1 是附加请求，限时短一些，减轻慢网阻塞 compare worker 池

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")
_SSL = ssl.create_default_context()

try:
    from zhconv import convert as _zh_convert
except Exception:  # pragma: no cover
    _zh_convert = None


# ---------------------------------------------------------------- HTTP

def _get(url: str, headers: dict | None = None, timeout: float = 8.0) -> bytes:
    req = urllib.request.Request(
        url, headers={"User-Agent": UA, "Accept": "*/*", **(headers or {})}
    )
    with urllib.request.urlopen(req, timeout=timeout, context=_SSL) as r:
        return r.read()


def _get_json(url: str, headers: dict | None = None, timeout: float = 8.0):
    return json.loads(_get(url, headers, timeout).decode("utf-8", "replace"))


def _post_json(url: str, payload, headers: dict | None = None, timeout: float = 8.0):
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        url, data=data,
        headers={"User-Agent": UA, "Accept": "*/*", "Content-Type": "application/json",
                 **(headers or {})},
    )
    with urllib.request.urlopen(req, timeout=timeout, context=_SSL) as r:
        return json.loads(r.read().decode("utf-8", "replace"))


# ---------------------------------------------------------------- 文本归一化

_BRACKET_RE = re.compile(r"[\(（\[【].*?[\)）\]】]")
_PUNCT_RE = re.compile(r"[\s\-_·•.,，。!！?？'\"“”‘’~～&/\\|:：;；]+")


_VARIANT_FIXES = {"晩": "晚"}


def _norm(s: str) -> str:
    """比较用归一化：去括号内容、转小写、统一异体字、去标点与空白。"""
    s = _BRACKET_RE.sub(" ", s or "").lower()
    for a, b in _VARIANT_FIXES.items():
        s = s.replace(a, b)
    s = _PUNCT_RE.sub(" ", s)
    return re.sub(r"\s+", "", s).strip()


def _norm_s(s: str) -> str:
    """比较用归一化：先转简体，避免「周杰倫 / 周杰伦」「雨下一整晩 / 晚」这类差异。"""
    return _norm(_to_simplified(s or ""))


def _search_title(title: str) -> str:
    """把歌名清洗成搜索关键词：去掉 (feat. xxx)/(Live)/(电影主题曲) 等括号内容。

    Apple Music 给《珊瑚海》的标题是「珊瑚海 (feat. 梁心颐)」，
    直接拿去搜 QQ 音乐 smartbox 会返回空结果（R1.0.0 就是这么丢词的）。
    """
    raw = title or ""
    s = _BRACKET_RE.sub(" ", raw)
    s = re.sub(r"[·•．.]", " ", s)
    for a, b in _VARIANT_FIXES.items():
        s = s.replace(a, b)
    s = re.sub(r"\s+", " ", s).strip(" -–—·.")
    if not s:
        s = re.sub(r"\s+", " ", raw).strip()
    return s


def clean_artist(artist: str) -> str:
    """Apple Music 的 SMTC artist 常是 “歌手 — 专辑”，取前半段。"""
    a = (artist or "").strip()
    for sep in (" — ", " – ", " - ", "—"):
        if sep in a:
            head = a.split(sep)[0].strip()
            if head:
                return head
    return a


# 歌手分隔符：& / 、 , × 任意位置可分；x / with / feat / ft 必须是独立单词，
# 否则 "Max" 会被拆成 "ma"、"Within Temptation" 会被拆坏，子串匹配再放大成错歌手。
_ARTIST_SPLIT_RE = re.compile(
    r"\s*(?:&|/|、|,|，|×)\s*"
    r"|\s+(?:x|with)\s+"
    r"|(?<![A-Za-z])(?:feat\.?|ft\.?)(?![A-Za-z])\s*",
    re.I,
)


def _primary_artist(artist: str) -> str:
    """取第一顺位歌手作为搜索词（「周杰伦 & 五月天 阿信」→「周杰伦」）。"""
    raw = clean_artist(artist)
    parts = _ARTIST_SPLIT_RE.split(raw)
    for p in parts:
        if p.strip():
            return p.strip()
    return raw


def _artist_tokens(artist: str) -> list[str]:
    raw = clean_artist(artist)
    parts = _ARTIST_SPLIT_RE.split(raw)
    out = []
    for p in parts:
        n = _norm_s(p)
        if n and n not in out:
            out.append(n)
    return out


def _artist_match(tokens: list[str], cand_artist: str) -> bool:
    c = _norm_s(cand_artist)
    if not c or not tokens:
        return False
    for t in tokens:
        if t and (t in c or c in t):
            return True
    return False


def _to_simplified(text: str) -> str:
    if not _zh_convert or not text:
        return text
    try:
        return _zh_convert(text, "zh-cn")
    except Exception:
        return text


# ---------------------------------------------------------------- LRC 解析

_TIME_TAG = re.compile(r"\[(\d{1,3}):(\d{1,2})(?:[.:](\d{1,3}))?\]")
_META_TAG = re.compile(r"^\[(ar|ti|al|by|offset|length|re|ve|kana|tt|la|id|au):", re.I)
_CREDIT_RE = re.compile(
    r"^(作词|作曲|编曲|词|曲|OP|SP|制作人|监制|出品|发行|录音|混音|母带|和声|吉他|贝斯|鼓|弦乐|统筹|企划|策划|营销)\s*[:：]"
)


def parse_lrc(text: str) -> list[tuple[int, str]]:
    """把 LRC 文本解析成 [(毫秒, 文本)]，按时间排序；空行/制作信息行丢弃。"""
    pairs: list[tuple[int, str]] = []
    offset_ms = 0
    for raw in (text or "").splitlines():
        line = raw.strip("\ufeff").strip()
        if not line:
            continue
        m = _META_TAG.match(line)
        if m:
            if m.group(1).lower() == "offset":
                mm = re.search(r"(-?\d+)", line)
                if mm:
                    offset_ms = int(mm.group(1))
            continue
        stamps: list[int] = []
        rest = line
        while True:
            m = _TIME_TAG.match(rest)
            if not m:
                break
            mm_, ss, frac = int(m.group(1)), int(m.group(2)), m.group(3) or "0"
            if len(frac) == 1:
                ms = int(frac) * 100
            elif len(frac) == 2:
                ms = int(frac) * 10
            else:
                ms = int(frac[:3])
            stamps.append(mm_ * 60000 + ss * 1000 + ms)
            rest = rest[m.end():]
        text_part = rest.strip()
        if not stamps or not text_part:
            continue
        for t in stamps:
            pairs.append((max(0, t - offset_ms), text_part))
    pairs.sort(key=lambda x: x[0])

    out: list[tuple[int, str]] = []
    for t, s in pairs:
        if _CREDIT_RE.match(s):
            continue
        if out and out[-1][0] == t and out[-1][1] == s:
            continue
        out.append((t, s))
    return out


def _attach_translation(lines: list[tuple[int, str]], trans_text: str) -> list[list]:
    tmap: dict[int, str] = {}
    if trans_text:
        try:
            for t, s in parse_lrc(trans_text):
                tmap[t] = s
        except Exception:
            tmap = {}
    keys = sorted(tmap)
    out = []
    for t, s in lines:
        tr = ""
        if keys:
            i = bisect.bisect_left(keys, t)
            best = None
            for j in (i - 1, i):
                if 0 <= j < len(keys):
                    d = abs(keys[j] - t)
                    if d <= 150 and (best is None or d < best[0]):
                        best = (d, keys[j])
            if best is not None:
                tr = tmap[best[1]]
        out.append([int(t), s, tr])
    return out


# ---------------------------------------------------------------- 歌词源

def _pick_lrclib(arr, title: str, artist: str, duration_s: float | None, require_artist: bool):
    if not isinstance(arr, list):
        return None
    tnorm = _norm_s(title)
    tokens = _artist_tokens(artist)
    best, best_score = None, 0
    for it in arr:
        synced = (it.get("syncedLyrics") or "").strip()
        if not synced:
            continue
        ctitle = _norm_s(it.get("trackName") or "")
        if not ctitle or (ctitle != tnorm and tnorm not in ctitle and ctitle not in tnorm):
            continue
        am = _artist_match(tokens, it.get("artistName") or "")
        if require_artist and tokens and not am:
            continue
        score = 2 + (3 if am else 0)
        try:
            dur = float(it.get("duration") or 0)
            if duration_s and dur:
                if abs(dur - duration_s) <= 4:
                    score += 3
                elif abs(dur - duration_s) <= 10:
                    score += 1
        except Exception:
            pass
        if score > best_score:
            best_score, best = score, it
    if best is None:
        return None
    # 没对上歌手时，只有标题完全一致才接受（防止同名翻唱）
    if tokens and not _artist_match(tokens, best.get("artistName") or ""):
        if _norm_s(best.get("trackName") or "") != tnorm:
            return None
    return {"source": "LRCLIB", "lyric": best["syncedLyrics"], "trans": ""}


def _search_lrclib(title: str, artist: str, duration_s: float | None, album: str = ""):
    stitle = _search_title(title)
    params = {"track_name": stitle, "artist_name": clean_artist(artist)}
    try:
        arr = _get_json("https://lrclib.net/api/search?" + urllib.parse.urlencode(params), timeout=8)
    except Exception:
        arr = []
    r = _pick_lrclib(arr, title, artist, duration_s, require_artist=False)
    if r:
        return r
    # 歌手字段对不上（比如合唱、多艺人写法）时只按歌名搜，但强校验歌手
    arr = _get_json(
        "https://lrclib.net/api/search?" + urllib.parse.urlencode({"track_name": stitle}),
        timeout=8,
    )
    return _pick_lrclib(arr, title, artist, duration_s, require_artist=True)


_YRC_LINE_RE = re.compile(r"^\[(\d+),(\d+)\](.*)$")
_YRC_WORD_TAG = re.compile(r"\((\d+),(\d+),(-?\d+)\)")


def _netease_yrc_lines(yrc_text: str, trans_text: str = "", lrc_text: str = ""):
    """解析网易云 YRC 逐字歌词：每行 `[起始ms,时长ms](字起ms,字时长ms,0)字...`。
    用同一首歌的普通 LRC 行起点交叉校验（YRC 个别行会明显错位，如《无缘》首句），
    偏差过大的行退回行级高亮；没有可用行时返回 None。"""
    if not yrc_text:
        return None
    tr_map = {}
    for t, s in parse_lrc(trans_text or ""):
        tr_map[int(t)] = _to_simplified(s)
    tr_keys = sorted(tr_map)
    lrc_pairs = parse_lrc(lrc_text or "")
    lrc_idx = 0

    def near_trans(t):
        if not tr_keys:
            return ""
        i = bisect.bisect_left(tr_keys, t)
        best = None
        for j in (i - 1, i):
            if 0 <= j < len(tr_keys):
                d = abs(tr_keys[j] - t)
                if d <= 350 and (best is None or d < best[0]):
                    best = (d, tr_keys[j])
        return tr_map[best[1]] if best is not None else ""

    out = []
    for raw in yrc_text.splitlines():
        line = raw.strip().lstrip("\ufeff")
        if not line.startswith("["):
            continue
        m = _YRC_LINE_RE.match(line)
        if not m:
            continue
        line_start, line_dur, body = int(m.group(1)), int(m.group(2)), m.group(3)
        tags = list(_YRC_WORD_TAG.finditer(body))
        if not tags:
            continue
        words = []
        for k, tag in enumerate(tags):
            end = tags[k + 1].start() if k + 1 < len(tags) else len(body)
            wt = body[tag.end():end]
            if not wt:
                continue
            ws = max(0, int(tag.group(1)))
            wd = max(0, int(tag.group(2)))
            words.append([ws, ws + wd, _to_simplified(wt)])
        while words and not words[0][2].strip():
            words.pop(0)
        while words and not words[-1][2].strip():
            words.pop()
        if not words:
            continue
        text = "".join(w[2] for w in words)
        stripped = text.strip()
        if not stripped or _CREDIT_RE.match(stripped):
            continue
        t = int(max(0, int(words[0][0]) if words[0][0] else line_start))
        last_end = max(int(w[1]) for w in words)
        # 行尾至少覆盖最后一个字的结束；line_dur 偏短时不能把末字提前切掉
        end_eff = max(last_end, t)
        # 与普通 LRC 对齐：起点差 >5s 视为 YRC 明显异常（如《无缘》首句差 7.36s），退回行级；
        # 1~3s 的差异常见于 LRC 本身补了静音留白，此时 YRC 反而更贴近 Apple/QQ。
        norm_line = _norm_s(stripped)
        lrc_hit = None
        for k in range(lrc_idx, min(len(lrc_pairs), lrc_idx + 6)):
            if _norm_s(lrc_pairs[k][1]) == norm_line:
                lrc_hit = k
                break
        lrc_t = None
        if lrc_hit is not None:
            lrc_t = int(lrc_pairs[lrc_hit][0])
            lrc_idx = lrc_hit + 1
            if abs(t - lrc_t) > 5000:
                out.append({"t": max(0, lrc_t), "e": int(max(end_eff, lrc_t + 1)),
                            "text": stripped, "tr": near_trans(lrc_t), "w": None, "bg": False})
                continue
        # 翻译 tlyric 跟随普通 LRC 时间轴；保留 YRC 原时间轴时仍按匹配到的 LRC 起点查翻译
        tr = near_trans(lrc_t) if lrc_t is not None else near_trans(t)
        out.append({"t": t, "e": int(end_eff), "text": stripped,
                    "tr": tr, "w": words, "bg": False})
    return out or None


def _search_netease(title: str, artist: str, duration_s: float | None, album: str = ""):
    q = f"{_search_title(title)} {_primary_artist(artist)}".strip()
    url = "https://music.163.com/api/search/get/web?" + urllib.parse.urlencode(
        {"s": q, "type": 1, "limit": 10, "offset": 0}
    )
    j = _get_json(url, {"Referer": "https://music.163.com/"}, timeout=8)
    songs = (j.get("result") or {}).get("songs") or []
    tnorm = _norm_s(title)
    tokens = _artist_tokens(artist)
    best, best_score = None, 0
    for s in songs:
        if _norm_s(s.get("name") or "") != tnorm:
            continue
        names = "/".join(a.get("name", "") for a in (s.get("artists") or []))
        if tokens and not _artist_match(tokens, names):
            continue
        dur = (s.get("duration") or 0) / 1000.0
        score = 5
        if duration_s and dur and abs(dur - duration_s) <= 5:
            score += 2
        if score > best_score:
            best_score, best = score, s
    if best is None:
        return None
    lid = best.get("id")
    lu = f"https://music.163.com/api/song/lyric?id={lid}&lv=-1&kv=-1&tv=-1"
    lj = _get_json(lu, {"Referer": "https://music.163.com/"}, timeout=8)
    lrc = ((lj.get("lrc") or {}).get("lyric") or "")
    tlrc = ((lj.get("tlyric") or {}).get("lyric") or "")
    # 旧接口只给行级 LRC；逐字 YRC 要从 v1 接口取，取到就优先用逐字轴（否则退回行级 LRC）
    yrc_lines = None
    try:
        yu = (f"https://music.163.com/api/song/lyric/v1?id={lid}"
              "&cp=false&lv=0&kv=0&tv=0&rv=0&yv=0&ytv=0&yrv=0&v=1")
        yj = _get_json(yu, {"Referer": "https://music.163.com/"},
                       timeout=_NETEASE_YRC_TIMEOUT_S)
        yrc_lines = _netease_yrc_lines(((yj.get("yrc") or {}).get("lyric") or ""),
                                       tlrc if tlrc.strip() else "", lrc)
        logging.debug("网易云 YRC v1: id=%s lines=%d word_lines=%d", lid,
                      len(yrc_lines or []), sum(1 for x in (yrc_lines or []) if x.get("w")))
    except Exception as e:
        logging.debug("网易云 YRC v1 获取失败，回退 LRC: id=%s err=%r", lid, e)
        yrc_lines = None
    if yrc_lines and any(ln.get("w") for ln in yrc_lines):
        return {"source": "网易云音乐", "kind": "word", "lines": yrc_lines}
    if not _TIME_TAG.search(lrc):
        return None
    return {"source": "网易云音乐", "lyric": lrc, "trans": tlrc if tlrc.strip() else ""}


# ---------------------------------------------------------------- Apple Music TTML（合唱/背景和声）

# AMLL TTML 词库保存 Apple Music 原生 TTML：逐字时间轴 + 多演唱人 agent + 背景和声，
# 合唱曲里两个声部时间重叠时能拿到两行同时进行的歌词（QQ QRC 会把它们压成先后两行并加「男：/女：」）。
_ITUNES_SEARCH = "https://itunes.apple.com/search?"
_ITUNES_COUNTRIES = ("tw", "us")
_AMLL_HOSTS = (
    "https://raw.githubusercontent.com/Steve-xmh/amll-ttml-db/main/am-lyrics/{aid}.ttml",
    "https://fastly.jsdelivr.net/gh/Steve-xmh/amll-ttml-db@main/am-lyrics/{aid}.ttml",
)
_AMLL_VERSION_RE = re.compile(
    r"(live|演唱会|演唱會|现场|現場|伴奏|纯音乐|純音樂|钢琴|鋼琴|piano|cover|翻唱|remix|dj|"
    r"instrumental|karaoke|卡拉ok|8d|加速|降调|升调|片段|demo)", re.I)


def _itunes_search(term: str, country: str):
    params = {"term": term, "entity": "song", "country": country, "limit": 12}
    try:
        j = _get_json(_ITUNES_SEARCH + urllib.parse.urlencode(params), timeout=4.0)
    except Exception:
        return None      # 网络异常与「搜到 0 条」区分开：异常时尽快退回 QQ 源
    if not isinstance(j, dict):
        return []
    return j.get("results") or []


def _itunes_score(it: dict, title: str, artist: str, album: str,
                  duration_s: float | None) -> float:
    cname = str(it.get("trackName") or "")
    tnorm = _norm_s(title)
    if not tnorm or _norm_s(cname) != tnorm:
        return 0.0
    tokens = _artist_tokens(artist)
    if tokens and not _artist_match(tokens, str(it.get("artistName") or "")):
        return 0.0
    score = 10.0 + (5.0 if tokens else 0.0)
    raw_cmp = _to_simplified(cname + " " + str(it.get("collectionName") or ""))
    target_cmp = _to_simplified(title or "")
    if _AMLL_VERSION_RE.search(raw_cmp) and not _AMLL_VERSION_RE.search(target_cmp):
        score -= 8.0
    try:
        dur_ms = float(it.get("trackTimeMillis") or 0)
    except Exception:
        dur_ms = 0.0
    if duration_s and dur_ms:
        diff = abs(dur_ms / 1000.0 - duration_s)
        if diff <= 3:
            score += 6.0
        elif diff <= 8:
            score += 3.0
        elif diff <= 20:
            score += 1.0
        elif diff > 45:
            score -= 4.0
    if album:
        ca = _norm_s(str(it.get("collectionName") or ""))
        ta = _norm_s(album)
        if ca and ta and (ca == ta or ta in ca or ca in ta):
            score += 4.0
    return score


def _itunes_find_id(title: str, artist: str, album: str = "",
                    duration_s: float | None = None):
    """用 iTunes 搜索反查 Apple Music 曲目 ID（AMLL TTML 词库按这个 ID 存文件）。"""
    st = _search_title(title)
    if not st:
        return None
    primary = _primary_artist(artist)
    full = clean_artist(artist)
    queries = []
    for q in (f"{st} {primary}".strip(), f"{st} {full}".strip(), st):
        if q and q not in queries:
            queries.append(q)
    for ci, country in enumerate(_ITUNES_COUNTRIES):
        best_score, best_id = 0.0, None
        net_failed = False
        for qi, q in enumerate(queries):
            # tw 最多试 3 种查询；us 只试第一种，避免网络慢时拖太久
            if ci > 0 and qi >= 1:
                break
            res = _itunes_search(q, country)
            if res is None:
                net_failed = True
                break
            for it in res:
                if not isinstance(it, dict) or not it.get("trackId"):
                    continue
                sc = _itunes_score(it, title, artist, album, duration_s)
                if sc > best_score:
                    best_score, best_id = sc, str(it.get("trackId"))
            if best_score >= 14.0:
                break
        if best_id and best_score >= 12.0:
            return best_id
        if net_failed:
            return None
    return None


def _fetch_amll_ttml(aid: str):
    for tpl in _AMLL_HOSTS:
        url = tpl.format(aid=aid)
        try:
            raw = _get(url, timeout=4.5)
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return None      # 词库里没有这首，换镜像也没用
            continue
        except Exception:
            continue
        if raw:
            return raw.decode("utf-8", "replace")
    return None


def _ttml_lines_from_text(ttml: str):
    """把 TTML 文本转成统一歌词行结构（简体、清理空白/制作信息、保留逐字与声部）。"""
    try:
        raw_lines = ttml_codec.parse_ttml(ttml)
    except Exception:
        return None
    lines = []
    for ln in raw_lines:
        text = _to_simplified(str(ln.get("text") or "")).strip()
        if not text or _is_qq_credit(text):
            continue
        tr = _to_simplified(str(ln.get("tr") or "")).strip()
        if tr and _norm_s(tr) == _norm_s(text):
            tr = ""      # 繁体原文的简体翻译和原文相同，不重复显示
        words = ln.get("w")
        if isinstance(words, list) and words:
            clean = []
            for w in words:
                if isinstance(w, (list, tuple)) and len(w) >= 3:
                    wt = _to_simplified(str(w[2]))
                    if wt:
                        try:
                            clean.append([int(w[0]), int(max(w[1], w[0])), wt])
                        except Exception:
                            continue
            words = clean or None
        else:
            words = None
        lines.append({
            "t": int(ln.get("t") or 0),
            "e": int(max(int(ln.get("e") or 0), int(ln.get("t") or 0))),
            "text": text, "tr": tr, "w": words,
            "agent": str(ln.get("agent") or ""),
            "bg": bool(ln.get("bg")),
        })
    return lines or None


def _search_amll(title: str, artist: str, duration_s: float | None, album: str = ""):
    aid = _itunes_find_id(title, artist, album, duration_s)
    if not aid:
        return None
    ttml = _fetch_amll_ttml(aid)
    if not ttml:
        return None
    lines = _ttml_lines_from_text(ttml)
    if not lines:
        return None
    return {"source": "Apple Music TTML", "kind": "word", "lines": lines}


# ---------------------------------------------------------------- Apple Music 官方 TTML（进程内存）

# AppleMusic.exe 自己会把当前加载的官方 syllable-lyrics TTML 放在私有堆内存里。
# 这里只读扫描内存里的 <tt>...</tt>，配合时长 + 歌词文本相似度确认是当前歌；
# 比 AMLL 镜像覆盖更全（例如周杰伦《说好不哭》AMLL 没收录，Apple Music 自己却有）。
_APPLE_MEM_LOCK = threading.Lock()
_APPLE_MEM_PREV = {"key": None, "hashes": set()}
# 无本地参照文本时暂存的候选：等 fetch_lyrics 拿到回退源歌词后再做一次文本校验。
# 按 cache_key 隔离：快速切歌时旧歌的搜索不会覆盖当前歌的暂存候选
_APPLE_PENDING: dict[str, list] = {}
_APPLE_MEM_TIMEOUT_TRIES = 4
_APPLE_MEM_RETRY_SLEEP = 0.25
_APPLE_TTML_DUR_TOL = 2.5      # SMTC 时长常按秒取整，预留 2.5 秒误差（闭区间：恰好 2.5s 通过）
APPLE_MATCH_MIN_DICE = 0.35    # 官方 TTML 与参照文本的最低 bigram Dice 相似度
APPLE_MATCH_MIN_MARGIN = 0.08  # 多份不同文本候选时，最优必须领先次优的最小差值


def _norm_lyric_blob(text: str) -> str:
    """整首歌词比较用：转简体、去括号/标点/空白，拼成一个长串。"""
    return _norm_s(text or "")


def _lines_text_blob(lines) -> str:
    parts = []
    for x in lines or []:
        if isinstance(x, dict):
            parts.append(str(x.get("text") or ""))
        elif isinstance(x, (list, tuple)) and len(x) >= 2:
            parts.append(str(x[1]))
    return _norm_lyric_blob("".join(parts))


def _bigram_dice(a: str, b: str) -> float:
    if len(a) < 2 or len(b) < 2:
        return 0.0
    if len(a) == 2:
        sa = {a}
    else:
        sa = {a[i:i + 2] for i in range(len(a) - 1)}
    if len(b) == 2:
        sb = {b}
    else:
        sb = {b[i:i + 2] for i in range(len(b) - 1)}
    total = len(sa) + len(sb)
    if not total:
        return 0.0
    return 2.0 * len(sa & sb) / total


def _load_any_cache_lines(title: str, artist: str):
    """读任意旧版本的歌词缓存文本（只用于给内存 TTML 做相似度参照）。"""
    try:
        p = cache_path(title, artist)
        if p.exists():
            d = json.loads(p.read_text("utf-8"))
            lines = d.get("lines") if isinstance(d, dict) else None
            if isinstance(lines, list) and lines:
                return lines
    except Exception:
        pass
    return None


def _duration_matches(cands: list[dict], duration_s: float | None):
    """返回 [(时长差, 候选)]，按时长差升序。

    已知当前歌时长时，直接过滤掉时长未知（0/缺失）的候选——它们无法用时长佐证，
    仅凭文本相似度胜出会放大错配风险；当前歌时长未知时才保留全部候选。
    """
    out = []
    for c in cands:
        dur_ms = int(c.get("duration_ms") or 0)
        if duration_s:
            if not dur_ms:
                continue
            diff = abs(dur_ms / 1000.0 - float(duration_s))
            if diff > _APPLE_TTML_DUR_TOL:
                continue
        else:
            diff = 0.0
        out.append((diff, c))
    out.sort(key=lambda x: x[0])
    return out


def _pick_verified_apple_candidate(matches: list, rb: str, verbose: bool = True):
    """对候选 TTML 做文本校验，绝不凭时长直接认领（不同歌曲可能同为 4:16）。

    matches 为 [(时长差, 候选)]。同一首歌的多份序列化（sha1 不同但正文相同）先按文本去重，
    不参与「领先次优」比较；排序键 (-相似度, 时长差)，相似度接近时时长更接近者优先。
    """
    scored = []
    for diff, c in matches[:8]:
        lines = _ttml_lines_from_text(c["raw"])
        if not lines:
            continue
        blob = _lines_text_blob(lines)
        sim = _bigram_dice(blob, rb)
        scored.append((sim, diff, c, lines, blob))
    if not scored:
        return None
    by_blob = {}
    for item in scored:
        cur = by_blob.get(item[4])
        if cur is None or item[1] < cur[1]:
            by_blob[item[4]] = item
    uniq = sorted(by_blob.values(), key=lambda x: (-x[0], x[1]))
    best_sim, _best_diff, best_c, best_lines, _blob = uniq[0]
    second = uniq[1][0] if len(uniq) > 1 else 0.0
    if best_sim >= APPLE_MATCH_MIN_DICE and (len(uniq) == 1 or best_sim - second >= APPLE_MATCH_MIN_MARGIN):
        if verbose:
            logging.info("AppleMusic 内存 TTML 文本校验通过：候选 %d 份（不同文本 %d），相似度 %.2f/%.2f",
                         len(matches), len(uniq), best_sim, second)
        return _make_apple_result(best_lines, best_c)
    if verbose:
        logging.info("AppleMusic 内存 TTML 文本校验不通过：候选 %d 份，最高相似度 %.2f（可能是上一首残留）",
                     len(matches), best_sim)
    return None


def _verify_pending_apple(title: str, artist: str, ref_lines, consume: bool = True):
    """后置校验：无本地参照时暂存的官方候选，等回退源歌词到手后再核对一次。

    consume=False 时保留暂存候选，供仅官方模式依次尝试多个参照源。
    """
    key = cache_key(title, artist)
    with _APPLE_MEM_LOCK:
        if consume:
            matches = _APPLE_PENDING.pop(key, None) or []
        else:
            matches = list(_APPLE_PENDING.get(key) or [])
    rb = _lines_text_blob(ref_lines)
    if not rb or not matches:
        return None
    res = _pick_verified_apple_candidate(matches, rb, verbose=True)
    if res:
        logging.info("AppleMusic 官方 TTML 后置校验成功（以回退源歌词为参照）")
    return res


def _verify_pending_apple_refs(title: str, artist: str, refs_lines: list):
    """用多个参照依次校验暂存的官方候选，全部失败后丢弃暂存。"""
    key = cache_key(title, artist)
    with _APPLE_MEM_LOCK:
        matches = _APPLE_PENDING.pop(key, None) or []
    if not matches:
        return None
    for ref_lines in refs_lines:
        rb = _lines_text_blob(ref_lines)
        if not rb:
            continue
        res = _pick_verified_apple_candidate(matches, rb, verbose=True)
        if res:
            logging.info("AppleMusic 官方 TTML 后置校验成功（多参照尝试）")
            return res
    return None


def _recover_apple_only(title: str, artist: str, artist_disp: str, duration_s,
                        album: str, should_continue=None):
    """仅启用官方歌词库时：借其他源取参照文本校验暂存的官方 TTML（不返回参照源歌词）。"""
    key = cache_key(title, artist)
    with _APPLE_MEM_LOCK:
        has_pending = bool(_APPLE_PENDING.get(key))
    if not has_pending:
        return None
    attempted = False
    for ref_key in ("amll", "qq", "lrclib", "netease"):
        if should_continue is not None and not should_continue():
            return None
        try:
            cand = _invoke_source(ref_key, title, artist, artist_disp, duration_s,
                                  album, should_continue=should_continue)
        except Exception as e:
            logging.debug("官方歌词校验参照源 %s 失败: %r", ref_key, e)
            cand = None
        if cand and cand.get("lines"):
            attempted = True
            logging.info("仅官方歌词库：用 %s 文本作参照校验官方 TTML",
                         SOURCE_LABELS.get(ref_key, ref_key))
            official = _normalize_candidate(
                _verify_pending_apple(title, artist_disp, cand["lines"], consume=False), "apple")
            if official:
                return official
    if attempted:
        with _APPLE_MEM_LOCK:
            _APPLE_PENDING.pop(key, None)
    return None


def search_apple_mem_with_ref(title: str, artist: str, duration_s: float | None,
                              ref_lines: list, attempts: int = 4, sleep_s: float = 0.45,
                              should_continue=None):
    """后台用已显示的歌词作参照，再找一次当前歌的官方 TTML（处理切歌后才加载完的情况）。

    should_continue：可选回调，每轮尝试前检查（代际过期时提前中止）。
    """
    rb = _lines_text_blob(ref_lines)
    if not rb:
        return None
    for i in range(max(1, int(attempts))):
        if should_continue is not None and not should_continue():
            return None
        try:
            # scan_ttml 只读目标进程、无共享状态，不必持锁（避免与主搜索互相阻塞）
            scan = amlyrics.scan_ttml()
            if scan:
                matches = _duration_matches(scan, duration_s)
                if matches:
                    res = _pick_verified_apple_candidate(matches, rb, verbose=False)
                    if res:
                        logging.info("AppleMusic 官方 TTML 后台补校成功：%s - %s", title, artist)
                        return res
        except Exception as e:
            logging.debug("官方 TTML 后台补校异常 %s - %s: %r", title, artist, e)
        if i < attempts - 1:
            time.sleep(sleep_s)
    return None


def _search_apple_mem(title: str, artist: str, duration_s: float | None, album: str = "",
                      should_continue=None):
    """最高优先级：只读提取 AppleMusic.exe 内存里的官方 TTML。

    参照文本只读本地缓存（任意版本），不在这里发网络请求：
    离线 / QQ 不可用时不再卡住官方源；无参照的候选暂存到 _APPLE_PENDING，
    由 fetch_lyrics 拿到回退源歌词后做后置校验（绝不无参照直接认领）。
    should_continue：可选回调，每轮尝试前检查（代际过期时提前中止）。
    """
    key = cache_key(title, artist)
    with _APPLE_MEM_LOCK:
        prev_key = _APPLE_MEM_PREV.get("key")
        prev_hashes = set(_APPLE_MEM_PREV.get("hashes") or set())
    changed_song = bool(prev_key) and prev_key != key
    tries = (_APPLE_MEM_TIMEOUT_TRIES if changed_song else 2)
    rb = _lines_text_blob(_load_any_cache_lines(title, artist) or [])

    last_hashes = set()
    pending = None
    aborted = False
    try:
        for attempt in range(tries):
            if should_continue is not None and not should_continue():
                aborted = True
                return None
            scan = amlyrics.scan_ttml()
            if scan is None:
                return None
            last_hashes = {c.get("sha1") for c in scan}

            if changed_song:
                fresh = [c for c in scan if c.get("sha1") not in prev_hashes]
                if fresh:
                    matches = _duration_matches(fresh, duration_s)
                    if matches:
                        if rb:
                            res = _pick_verified_apple_candidate(matches, rb, verbose=True)
                            if res:
                                return res
                            # 新候选校验失败（可能是上一首残留/预加载的别首歌）→ 继续等下一轮
                            # 但旧缓存参照本身可能错版/残缺：先暂存候选，供其它来源参照复验
                            if pending is None:
                                pending = matches
                        else:
                            pending = matches
                elif attempt < tries - 1:
                    time.sleep(_APPLE_MEM_RETRY_SLEEP)
                    continue

            # 没有“新出现”的 TTML（可能是预加载/回放/首次启动），对全量候选做校验
            matches = _duration_matches(scan, duration_s)
            if matches:
                if rb:
                    res = _pick_verified_apple_candidate(matches, rb, verbose=True)
                    if res:
                        return res
                    # 旧缓存参照校验不通过时不能直接丢弃：暂存候选，让回退源/其它参照复验，
                    # 否则仅选官方且旧缓存是错版时会永远拿不到 pending、无歌词可回退
                    if pending is None:
                        pending = matches
                        logging.info("AppleMusic 内存 TTML 本地缓存参照校验未通过，暂存 %d 份候选待复验",
                                     len(matches))
                elif pending is None:
                    pending = matches
                    logging.info("AppleMusic 内存 TTML 有 %d 份时长接近但无本地参照，暂存待后置校验", len(matches))
            if attempt < tries - 1 and (changed_song or not scan):
                # 当前歌的 TTML 可能还在从 Apple 服务器加载；继续等下一轮
                time.sleep(_APPLE_MEM_RETRY_SLEEP)
                continue
            return None
        return None
    finally:
        with _APPLE_MEM_LOCK:
            _APPLE_MEM_PREV["key"] = key
            _APPLE_MEM_PREV["hashes"] = last_hashes
            # 因代际取消而中止时不动 pending：同 key 的新代际可能刚写入候选，
            # 旧代际无权清掉/覆盖（PREV 只影响新鲜度启发式，照旧更新）。
            # 再确认一次代际：scan 期间被取消的提前返回口（scan=None/校验命中）也不动 pending。
            still_current = should_continue is None or should_continue()
            if not aborted and still_current:
                if pending:
                    _APPLE_PENDING[key] = pending
                    # 只留最近 4 首的暂存，防止长时间运行累积
                    while len(_APPLE_PENDING) > 4:
                        _APPLE_PENDING.pop(next(iter(_APPLE_PENDING)))
                else:
                    _APPLE_PENDING.pop(key, None)


def _make_apple_result(lines: list, c: dict):
    logging.info("AppleMusic 内存 TTML 命中：时长 %.1fs，%d 行",
                 int(c.get("duration_ms") or 0) / 1000.0, len(lines))
    return {"source": "Apple Music 官方TTML", "kind": "word", "lines": lines}


# ---------------------------------------------------------------- QQ 音乐 QRC（逐字）

_QQ_HEADERS = {"Referer": "https://y.qq.com/"}
_QQ_MUSICU = "https://u.y.qq.com/cgi-bin/musicu.fcg"

# QRC 行文本里的制作人员信息（中/英），这些行要过滤掉，不进入歌词轮播
_QQ_CREDIT_CN_RE = re.compile(
    r"^(作词|词|作曲|曲|编曲|制作人|监制|出品|发行|录音|混音|母带|和声|吉他|贝斯|鼓|弦乐|"
    r"统筹|企划|策划|营销|制作助理|制作统筹|配唱制作人|人声编辑|录音师|录音室|混音师|混音室|"
    r"母带工程师|母带后期处理|出品人|总策划|总监制|音乐统筹|项目统筹|宣发|营销推广|发行公司|"
    r"出品公司|版权|词曲|词/曲|作词/作曲|演唱|制作|配唱|录音棚|后期|词曲作者|曲/词)"
    r"\s*[:：]"
)
_QQ_CREDIT_EN_RE = re.compile(
    r"^(lyrics?\s+by|composed\s+by|produced\s+by|arranged\s+by|written\s+by|mixed\s+by|"
    r"mastered\s+by|music\s+by|words\s+by|recorded\s+by|engineered\s+by|produced|"
    r"o\.?\s?s\.?|op|sp|arranger|mixer|mastering)\s*[:：]", re.I)


def _is_qq_credit(text: str) -> bool:
    s = (text or "").strip()
    if not s:
        return True
    return bool(_CREDIT_RE.match(s) or _QQ_CREDIT_CN_RE.match(s) or _QQ_CREDIT_EN_RE.match(s))


# QQ QRC 的合唱标注：单独成行的「男：」「女：」「合：」，以及行首的「男：歌词」
_QQ_ROLE_ONLY_RE = re.compile(r"^(男声|女声|男歌手|女歌手|男生|女生|男|女|合|合唱)\s*[:：]?$")
_QQ_ROLE_PREFIX_RE = re.compile(r"^(男声|女声|男歌手|女歌手|男生|女生|男|女|合|合唱)\s*[:：]\s*(.+)$")
# 不少 QRC 还会把歌手名单独做一行（「周杰伦：」「阿信：」），或写在歌词前（「周杰伦：歌词」）。
# 注意：只有冒号前缀确实命中当前歌手 token 时才剥离/丢弃，否则「我对你说：我爱你」这类
# 正常歌词会被切掉前半句（任意 ≤16 字前缀泛匹配是旧版的 bug）。
_QQ_NAME_LABEL_ONLY_RE = re.compile(r"^([^\s:：，。！？、,.!?;；]{1,16})\s*[:：]$")
_QQ_NAME_LABEL_PREFIX_RE = re.compile(r"^([^\s:：，。！？、,.!?;；]{1,16})\s*[:：]\s*(.+)$")


def _role_code(label: str) -> str:
    s = (label or "").strip()
    if s.startswith("女"):
        return "女"
    if s.startswith("男"):
        return "男"
    if s.startswith("合"):
        return "合"
    return ""


def _strip_word_prefix(words: list, n_chars: int) -> list:
    """从逐字列表开头去掉 n 个字符（用于剥离「男：」前缀但保留逐字时间）。"""
    out = []
    remain = int(n_chars)
    for ws, we, wt in words:
        if remain <= 0:
            out.append([ws, we, wt])
            continue
        if len(wt) <= remain:
            remain -= len(wt)
            continue
        out.append([ws, we, wt[remain:]])
        remain = 0
    while out and not out[0][2].strip():
        out.pop(0)
    return out


def _qq_smartbox(key: str):
    url = "https://c.y.qq.com/splcloud/fcgi-bin/smartbox_new.fcg?" + urllib.parse.urlencode(
        {"key": key, "g_tk": 5381, "format": "json",
         "inCharset": "utf-8", "outCharset": "utf-8"})
    j = _get_json(url, _QQ_HEADERS, timeout=8)
    data = j.get("data") if isinstance(j, dict) else None
    song = data.get("song") if isinstance(data, dict) else None
    items = song.get("itemlist") if isinstance(song, dict) else None
    return items if isinstance(items, list) else []


def _qq_song_detail(mid: str):
    url = ("https://c.y.qq.com/v8/fcg-bin/fcg_play_single_song.fcg?" + urllib.parse.urlencode(
        {"songmid": mid, "tpl": "yqq_song_detail", "format": "json", "platform": "yqq"}))
    j = _get_json(url, _QQ_HEADERS, timeout=6)
    arr = j.get("data") if isinstance(j, dict) else None
    if isinstance(arr, list) and arr and isinstance(arr[0], dict):
        s0 = arr[0]
        try:
            interval = float(s0.get("interval") or 0)
        except Exception:
            interval = 0.0
        names = [str(sg.get("name")) for sg in (s0.get("singer") or [])
                 if isinstance(sg, dict) and sg.get("name")]
        return {"name": str(s0.get("name") or ""), "singers": "/".join(names),
                "duration_s": interval}
    return None


_QQ_VARIANT_RE = re.compile(
    r"(live|现场|現場|演唱会|演唱會|音乐会|音樂會|翻唱|cover|伴奏|纯音乐|純音樂|"
    r"instrumental|karaoke|remix|dj版|钢琴版|吉他版|加速版|降速版|片段|剪辑)", re.I)


def _qq_pick_song(title: str, artist: str, duration_s: float | None):
    """smartbox 搜歌 + 单曲详情校验时长，返回最匹配的 songmid；没把握返回 None。"""
    tnorm = _norm_s(title)
    tokens = _artist_tokens(artist)
    # Apple Music 歌名常带 "(feat. 梁心颐)" 之类后缀，直接搜 smartbox 会返回空；
    # 所以先用去括号的搜索歌名 + 第一歌手搜，再退到完整歌手、纯歌名。
    # 注意：所有搜索词都要跑一遍——只搜「歌名 主歌手」会漏掉带合作歌手后缀的录音室版，
    # 例如《说好不哭》会只返回一个时长 208s 的现场版条目，而不是 222s 的 (with 五月天阿信) 版。
    st = _search_title(title)
    primary = _primary_artist(artist)
    full = clean_artist(artist)
    queries = []
    for q in (f"{st} {primary}".strip(), f"{st} {full}".strip(), st):
        if q and q not in queries:
            queries.append(q)

    want_variant = bool(_QQ_VARIANT_RE.search(title or ""))
    scored = []
    seen = set()
    for q in queries:
        try:
            items = _qq_smartbox(q)
        except Exception:
            items = []
        for it in items[:12]:
            if not isinstance(it, dict):
                continue
            mid = str(it.get("mid") or "")
            if not mid or mid in seen:
                continue
            raw_name = str(it.get("name") or "")
            cname = _norm_s(raw_name)
            if not cname:
                continue
            if cname == tnorm:
                score = 6.0
            elif tnorm and (tnorm in cname or cname in tnorm):
                score = 2.0
            else:
                continue
            singer = str(it.get("singer") or "")
            if tokens:
                if not _artist_match(tokens, singer):
                    continue
                score += 5.0
            if not want_variant and _QQ_VARIANT_RE.search(raw_name):
                score -= 5.0
            seen.add(mid)
            scored.append((score, mid, singer, raw_name))
    scored.sort(key=lambda x: -x[0])
    cands = scored[:6]
    if not cands:
        return None

    best = None
    for base_score, mid, singer, raw_name in cands:
        score = base_score
        try:
            det = _qq_song_detail(mid)
        except Exception:
            det = None
        if det:
            if tokens and det["singers"] and not _artist_match(tokens, det["singers"]):
                score -= 3.0
            dur = det["duration_s"] or None
            if duration_s and dur:
                diff = abs(dur - duration_s)
                if diff <= 3:
                    score += 6.0
                elif diff <= 6:
                    score += 3.0
                elif diff <= 10:
                    score += 1.0
                elif diff <= 20:
                    score -= 2.0
                else:
                    score -= 6.0
            det_name = det["name"]
            if _norm_s(det_name) == tnorm:
                score += 1.0
            if not want_variant and _QQ_VARIANT_RE.search(det_name):
                score -= 5.0
        if best is None or score > best[0]:
            best = (score, mid)
    if best is None or best[0] < 3.0:
        return None
    return best[1]


def _qq_play_lyric(mid: str) -> dict:
    payload = {
        "comm": {"ct": "24", "cv": 0, "g_tk": 5381},
        "req": {"module": "music.musichallSong.PlayLyricInfo",
                "method": "GetPlayLyricInfo",
                "param": {"songMID": mid, "songID": 0, "qrc": 1, "trans": 1, "roma": 0}},
    }
    j = _post_json(_QQ_MUSICU, payload, _QQ_HEADERS, timeout=8)
    req = j.get("req") if isinstance(j, dict) else None
    data = req.get("data") if isinstance(req, dict) else None
    return data if isinstance(data, dict) else {}


def _qq_word_lines(data: dict, title: str = "", artist: str = ""):
    """把 musicu 返回的加密 QRC 解成逐字歌词行；失败返回 None。"""
    lyric = str(data.get("lyric") or "")
    if not lyric:
        return None
    qrc_text = None
    if lyric.lstrip().startswith("<") or (lyric.lstrip().startswith("[") and "\n" in lyric):
        qrc_text = lyric
    else:
        try:
            qrc_text = qrc_codec.decrypt_qrc_hex(lyric)
        except Exception:
            qrc_text = lyric if _TIME_TAG.search(lyric) else None
    if not qrc_text:
        return None
    try:
        parsed = qrc_codec.parse_qrc(qrc_codec.extract_qrc_lines_text(qrc_text))
    except Exception:
        return None
    if not parsed:
        return None

    # 翻译：musicu 的 trans 字段是 base64 编码的普通 LRC 文本
    tr_map: dict[int, str] = {}
    trans_b64 = str(data.get("trans") or "")
    if trans_b64:
        try:
            raw = base64.b64decode(trans_b64 + "=" * (-len(trans_b64) % 4)).decode("utf-8", "replace")
            for t, s in parse_lrc(raw):
                s = s.strip()
                if not s or set(s) <= set("/／-— "):
                    continue
                tr_map[t] = _to_simplified(s)
        except Exception:
            tr_map = {}
    tr_keys = sorted(tr_map)

    # 歌手名标注只认当前歌手 token：前缀与 token 互为子串且都 ≥2 字才算命中
    name_tokens = _artist_tokens(artist) if artist else []

    def _is_singer_label(prefix: str) -> bool:
        n = _norm_s(prefix)
        if len(n) < 2 or not name_tokens:
            return False
        return any(len(t) >= 2 and (n == t or n in t or t in n) for t in name_tokens)

    lines = []
    pending_role = ""
    for line_start, line_end, words, is_bg in parsed:
        clean_words = []
        for ws, we, wt in words:
            wt = _to_simplified(str(wt))
            if wt:
                clean_words.append([int(ws), int(max(we, ws)), wt])
        while clean_words and not clean_words[0][2].strip():
            clean_words.pop(0)
        while clean_words and not clean_words[-1][2].strip():
            clean_words.pop()
        if not clean_words:
            continue
        text = "".join(w[2] for w in clean_words)
        if _is_qq_credit(text):
            continue
        stripped_text = text.strip()
        # QQ QRC 第 0 行常是「歌名 - 歌手」的元数据行，不该当歌词显示
        if (int(line_start) == 0 and title and " - " in stripped_text
                and _norm_s(stripped_text).startswith(_norm_s(title))):
            continue
        # 「男：」「女：」「合：」是 QQ 的声部标注，不是歌词：不单独占一行，只记给下一句
        rm = _QQ_ROLE_ONLY_RE.match(stripped_text)
        if rm and not is_bg:
            pending_role = _role_code(rm.group(1))
            continue
        # 「周杰伦：」「阿信：」这类歌手名标注行不是歌词，跳过（否则前奏/间奏会被它占住）；
        # 前缀必须命中当前歌手，避免把「致青春：」这类正常短歌词整行丢掉
        lm = _QQ_NAME_LABEL_ONLY_RE.match(stripped_text)
        if lm and _is_singer_label(lm.group(1)):
            continue
        role = pending_role
        pending_role = ""
        pm = _QQ_ROLE_PREFIX_RE.match(text.lstrip())
        if pm:
            role = _role_code(pm.group(1))
            lead_ws = len(text) - len(text.lstrip())
            prefix_len = lead_ws + len(pm.group(1)) + (len(text.lstrip()) - len(pm.group(2).lstrip()))
            clean_words = _strip_word_prefix(clean_words, prefix_len)
            if not clean_words:
                continue
            text = "".join(w[2] for w in clean_words)
        else:
            nm = _QQ_NAME_LABEL_PREFIX_RE.match(text.lstrip())
            if nm and not is_bg and _is_singer_label(nm.group(1)):
                lead_ws = len(text) - len(text.lstrip())
                lyric_tail = nm.group(2).lstrip()
                start2 = text.find(lyric_tail, lead_ws + len(nm.group(1)) + 1)
                if start2 > 0:
                    clean_words = _strip_word_prefix(clean_words, start2)
                    if not clean_words:
                        continue
                    text = "".join(w[2] for w in clean_words)
        tr = ""
        if tr_keys:
            i = bisect.bisect_left(tr_keys, line_start)
            best = None
            for jj in (i - 1, i):
                if 0 <= jj < len(tr_keys):
                    d = abs(tr_keys[jj] - line_start)
                    if d <= 150 and (best is None or d < best[0]):
                        best = (d, tr_keys[jj])
            if best is not None:
                tr = tr_map[best[1]]
        raw_end = int(max(line_end, line_start))
        last_word_end = max(int(w[1]) for w in clean_words)
        # QRC 的行 duration 常把后面的纯伴奏/间奏也包进去（如《说好不哭》「…让我走」后还有 12 秒伴奏），
        # 若直接当 e 用，最后一句会在间奏里一直保持全亮；收尾到最后一个字的结束时间更符合实际演唱。
        if last_word_end > int(line_start):
            end_eff = min(raw_end, last_word_end) if raw_end > int(line_start) else last_word_end
        else:
            end_eff = raw_end
        item = {"t": int(line_start), "e": int(end_eff),
                "text": text, "tr": tr, "w": clean_words,
                "bg": bool(is_bg)}
        if role:
            item["role"] = role
        lines.append(item)
    return lines or None


def _qq_lrc(mid: str):
    url = "https://c.y.qq.com/lyric/fcgi-bin/fcg_query_lyric_new.fcg?" + urllib.parse.urlencode(
        {"songmid": mid, "format": "json", "nobase64": 1, "g_tk": 5381})
    j = _get_json(url, _QQ_HEADERS, timeout=8)
    if not isinstance(j, dict):
        return "", ""
    return (html.unescape(str(j.get("lyric") or "")),
            html.unescape(str(j.get("trans") or "")))


def _search_qq(title: str, artist: str, duration_s: float | None, album: str = ""):
    mid = _qq_pick_song(title, artist, duration_s)
    if not mid:
        return None
    try:
        data = _qq_play_lyric(mid)
    except Exception:
        data = {}
    lines = _qq_word_lines(data, title, artist) if data else None
    if lines:
        return {"source": "QQ音乐QRC", "kind": "word", "lines": lines}
    # 这首歌没有逐字 QRC 时，退而用 QQ 的普通 LRC
    try:
        lrc, trans = _qq_lrc(mid)
    except Exception:
        return None
    if not lrc or not _TIME_TAG.search(lrc):
        return None
    return {"source": "QQ音乐", "kind": "line", "lyric": lrc, "trans": trans}


# ---------------------------------------------------------------- 歌词库选择 / 最全比对（T1.1.13）

def normalize_sources(sources) -> tuple:
    """把设置里的歌词库列表规范成固定优先级顺序的非空 tuple。

    None / 非法值 / 空列表统一回退为全部歌词库，避免旧设置或损坏配置导致完全没有歌词源。
    """
    if sources is None:
        return tuple(SOURCE_KEYS)
    if isinstance(sources, str):
        sources = [sources]
    picked = []
    try:
        wanted = {str(x).strip().lower() for x in sources}
    except Exception:
        wanted = set()
    for k in SOURCE_KEYS:
        if k in wanted:
            picked.append(k)
    return tuple(picked) if picked else tuple(SOURCE_KEYS)


def config_signature(sources, compare: bool) -> str:
    """歌词库配置签名：用于缓存校验（选源集合 + 是否开启最全比对）。"""
    return ",".join(normalize_sources(sources)) + ("|compare" if compare else "|first")


def _source_key_of(source_name: str, fallback: str = "") -> str:
    s = str(source_name or "").strip()
    if s == "Apple Music 官方TTML":
        return "apple"
    if s == "Apple Music TTML":
        return "amll"
    if s.startswith("QQ音乐"):
        return "qq"
    if s == "LRCLIB":
        return "lrclib"
    if s == "网易云音乐":
        return "netease"
    return fallback or "apple"


def _lrc_result_to_lines(res: dict):
    """LRC 来源统一转换为内部歌词行结构（与旧 fetch_lyrics 行为一致）。"""
    lines = parse_lrc(res.get("lyric") or "")
    if not lines:
        return None
    full = _attach_translation(lines, res.get("trans") or "")
    out = []
    for t, s, tr in full:
        s = _to_simplified(s)
        tr = _to_simplified(tr) if tr else ""
        out.append({"t": int(t), "e": 0, "text": s, "tr": tr, "w": None})
    return out or None


def _normalize_candidate(res, source_key: str = ""):
    """把来源返回结构统一成 {"source","kind","lines","source_key"}。"""
    if not res:
        return None
    key = source_key or _source_key_of(res.get("source"))
    if res.get("kind") == "word":
        lines = res.get("lines") or []
    else:
        lines = _lrc_result_to_lines(res)
    if not lines:
        return None
    kind = res.get("kind") or ("word" if any(ln.get("w") for ln in lines) else "line")
    source_label = res.get("source") or SOURCE_LABELS.get(key, key)
    if key == "amll":
        # 第三方 AMLL 镜像，避免和官方 Apple Music TTML 混淆
        source_label = SOURCE_LABELS["amll"]
    return {
        "source": source_label,
        "kind": kind,
        "lines": lines,
        "source_key": key,
    }


def _invoke_source(key: str, title: str, artist: str, artist_disp: str,
                   duration_s, album: str, should_continue=None):
    """调用单个歌词库并返回统一候选结构；异常向上抛，由调用方决定回退/记录。"""
    if should_continue is not None and not should_continue():
        return None
    if key == "apple":
        r = _search_apple_mem(title, artist_disp, duration_s, album,
                              should_continue=should_continue)
    elif key == "amll":
        r = _search_amll(title, artist_disp, duration_s, album)
    elif key == "qq":
        r = _search_qq(title, artist_disp, duration_s, album)
    elif key == "lrclib":
        r = _search_lrclib(title, artist_disp, duration_s, album)
    elif key == "netease":
        r = _search_netease(title, artist_disp, duration_s, album)
    else:
        return None
    return _normalize_candidate(r, key)


def _candidate_metrics(cand: dict, duration_ms=None, union_bigrams=None):
    """计算候选歌词的完整度指标（用于多来源比较）。"""
    lines = [ln for ln in (cand.get("lines") or []) if isinstance(ln, dict)]
    main = [ln for ln in lines if not ln.get("bg")]
    bg = [ln for ln in lines if ln.get("bg")]
    main_text = "".join(_norm_s(ln.get("text") or "") for ln in main)
    if len(main_text) >= 2:
        bigrams = {main_text[i:i + 2] for i in range(len(main_text) - 1)}
    elif main_text:
        bigrams = {main_text}
    else:
        bigrams = set()
    if union_bigrams:
        main_cov = len(bigrams & union_bigrams) / float(len(union_bigrams))
    else:
        main_cov = 1.0 if bigrams else 0.0

    bg_count = sum(1 for ln in bg if _norm_s(ln.get("text") or ""))
    word_lines = sum(1 for ln in lines if ln.get("w"))
    word_ratio = (word_lines / float(len(lines))) if lines else 0.0
    agents = {
        str(ln.get("agent") or ln.get("role") or "").strip()
        for ln in lines
        if str(ln.get("agent") or ln.get("role") or "").strip()
    }
    trans_count = sum(1 for ln in lines if str(ln.get("tr") or "").strip())

    ts = []
    for ln in lines:
        try:
            ts.append(int(ln.get("t") or 0))
        except Exception:
            ts.append(0)
    timing_ok = True
    if ts:
        if min(ts) < -1000:
            timing_ok = False
        if duration_ms and max(ts) > int(duration_ms) + 8000:
            timing_ok = False
        inversions = sum(1 for a, b in zip(ts, ts[1:]) if b < a - 50)
        if inversions > max(2, len(ts) // 5):
            timing_ok = False

    return {
        "source_key": cand.get("source_key") or _source_key_of(cand.get("source")),
        "source": cand.get("source") or "",
        "main_cov": main_cov,
        "main_chars": len(main_text),
        "bigrams": bigrams,
        "bg_count": bg_count,
        "word_ratio": word_ratio,
        "agent_count": len(agents),
        "trans_count": trans_count,
        "timing_ok": timing_ok,
        "total_lines": len(lines),
    }


def _is_better_candidate(a: dict, b: dict) -> bool:
    """候选 a 是否比 b 更完整（指标已含 main_cov 等）。"""
    if a["main_cov"] - b["main_cov"] > _COMPARE_COVERAGE_TOL:
        return True
    if b["main_cov"] - a["main_cov"] > _COMPARE_COVERAGE_TOL:
        return False
    if a["bg_count"] != b["bg_count"]:
        return a["bg_count"] > b["bg_count"]
    wa, wb = round(a["word_ratio"], 2), round(b["word_ratio"], 2)
    if wa != wb:
        return wa > wb
    if a["agent_count"] != b["agent_count"]:
        return a["agent_count"] > b["agent_count"]
    if a["trans_count"] != b["trans_count"]:
        return a["trans_count"] > b["trans_count"]
    return (_SOURCE_PRIORITY.get(a["source_key"], 99)
            < _SOURCE_PRIORITY.get(b["source_key"], 99))


def pick_most_complete(candidates: list, duration_ms=None):
    """在多个候选歌词之间选出最完整的一份。

    规则：
      1. 过滤时间轴异常候选（全部异常时退回不筛）
      2. 仅用合法候选的主歌词 bigram 并集算覆盖率，淘汰明显错歌/残片
      3. 多候选时先按“多数共享文本”剔除与大家几乎无关的离群长文；
         仅剩两份且文本几乎无交集、长度悬殊时不按并集覆盖率选长文
      4. 主歌词覆盖率差 < 2% 视为同档；再比 bg 和声数 → 逐字覆盖率 →
         演唱人数 → 翻译数 → 固定来源优先级
    返回值是候选 dict（含 source/lines/source_key）。
    """
    cands = [c for c in (candidates or []) if isinstance(c, dict) and c.get("lines")]
    if not cands:
        return None
    if len(cands) == 1:
        return cands[0]

    base = [(c, _candidate_metrics(c, duration_ms)) for c in cands]
    timing_valid = [(c, m) for c, m in base if m["timing_ok"]]
    valid = timing_valid or base

    # 多候选：先找至少被 2 个候选共享的“共识 bigram”，剔除几乎不沾共识的离群长文，
    # 避免一个无关长版本抬高并集分母、把正确短版当残片淘汰。
    if timing_valid and len(valid) >= 3:
        counts = {}
        for _, m in valid:
            for bg in m["bigrams"]:
                counts[bg] = counts.get(bg, 0) + 1
        core = {bg for bg, n in counts.items() if n >= 2}
        if core:
            keep = [(c, m) for c, m in valid
                    if len(m["bigrams"] & core) / float(len(core)) >= 0.5]
            if len(keep) >= 2:
                valid = keep

    # 只剩两个候选且几乎无共享文本、长度差 ≥2 倍：并集覆盖率必然偏向长文，
    # 改按固定来源可信度选择，避免“长的错版”直接胜出。
    disagree = False
    if len(valid) == 2:
        b1, b2 = valid[0][1]["bigrams"], valid[1][1]["bigrams"]
        short = min(len(b1), len(b2))
        if short:
            overlap = len(b1 & b2) / float(short)
            bg_ratio = max(len(b1), len(b2)) / float(short)
            c1, c2 = valid[0][1]["main_chars"], valid[1][1]["main_chars"]
            char_ratio = max(c1, c2) / float(max(1, min(c1, c2)))
            disagree = overlap < 0.25 and (bg_ratio >= 2.0 or char_ratio >= 2.0)

    # 并集只统计通过时间轴过滤（及共识过滤）后的候选
    all_bg = set()
    for _, m in valid:
        all_bg |= m["bigrams"]
    valid_ids = {id(c) for c, _ in valid}
    scored = [(c, _candidate_metrics(c, duration_ms, all_bg)) for c, _ in base]
    valid_scored = [(c, m) for c, m in scored if id(c) in valid_ids]

    if disagree:
        valid_scored.sort(key=lambda cm: _SOURCE_PRIORITY.get(cm[1]["source_key"], 99))
        pool = [valid_scored[0]]
    else:
        max_cov = max(m["main_cov"] for _, m in valid_scored)
        pool = [(c, m) for c, m in valid_scored
                if m["main_cov"] >= max_cov - _COMPARE_DROP_GAP]
        if len(pool) > 1:
            filtered = [(c, m) for c, m in pool if m["main_cov"] >= _COMPARE_MIN_COVERAGE]
            if filtered:
                pool = filtered

    best_c, best_m = pool[0]
    for c, m in pool[1:]:
        if _is_better_candidate(m, best_m):
            best_c, best_m = c, m

    try:
        logging.info("歌词库比对: %s（%d 个候选）", ", ".join(
            "%s cov=%.2f bg=%d word=%.2f agent=%d trans=%d%s" % (
                m["source_key"], m["main_cov"], m["bg_count"], m["word_ratio"],
                m["agent_count"], m["trans_count"],
                "" if m["timing_ok"] else " timing=bad")
            for _, m in scored), len(scored))
        logging.info("歌词库比对选中: %s | %s | %d 行", best_c.get("source"),
                     best_m.get("source_key"), len(best_c.get("lines") or []))
    except Exception:
        pass
    return best_c


def _invoke_source_safe(key, title, artist, artist_disp, duration_s, album, should_continue):
    try:
        return _invoke_source(key, title, artist, artist_disp, duration_s, album,
                              should_continue=should_continue), True, None
    except Exception as e:
        return None, False, e


# 常驻有界 daemon 线程池：超时/取消后阻塞在 urllib 的线程不会阻塞 Python 退出，
# 快速切歌也不会每次新建一批线程（最多 5 个 worker，排队中的过期任务可取消）。
_COMPARE_JOB_QUEUE = queue.Queue()
_COMPARE_POOL_LOCK = threading.Lock()
_COMPARE_POOL_SIZE = 0
_COMPARE_POOL_MAX = 5


def _compare_worker():
    while True:
        item = _COMPARE_JOB_QUEUE.get()
        if item is None:
            return
        fut, fn = item
        if not fut.set_running_or_notify_cancel():
            continue
        try:
            fut.set_result(fn())
        except BaseException as e:
            fut.set_exception(e)


def _compare_submit(fn, need_workers: int = 5):
    """提交比对任务到常驻 daemon 池；返回可取消的 Future。"""
    global _COMPARE_POOL_SIZE
    target = min(_COMPARE_POOL_MAX, max(1, int(need_workers)))
    with _COMPARE_POOL_LOCK:
        while _COMPARE_POOL_SIZE < target:
            _COMPARE_POOL_SIZE += 1
            threading.Thread(
                target=_compare_worker,
                name=f"lyrics-src-{_COMPARE_POOL_SIZE}",
                daemon=True,
            ).start()
    fut = Future()
    _COMPARE_JOB_QUEUE.put((fut, fn))
    return fut


def _pick_compare_refs(candidates: list, duration_ms, limit: int = 3):
    """给待校验的官方 TTML 挑参照文本：优先与其他候选共识高、来源可信的，最多 limit 份。"""
    cands = [c for c in (candidates or []) if isinstance(c, dict) and c.get("lines")]
    if not cands:
        return []
    scored = [(c, _candidate_metrics(c, duration_ms)) for c in cands]
    valid = [(c, m) for c, m in scored if m["timing_ok"]] or scored

    def _support(idx):
        bi = valid[idx][1]["bigrams"]
        if not bi:
            return 0.0
        vals = [len(bi & valid[j][1]["bigrams"]) / float(len(bi))
                for j in range(len(valid)) if j != idx and valid[j][1]["bigrams"]]
        return max(vals) if vals else 0.0

    order = sorted(
        range(len(valid)),
        key=lambda i: (-round(_support(i), 2),
                       _SOURCE_PRIORITY.get(valid[i][1]["source_key"], 99)),
    )
    refs = []
    for i in order[:max(1, int(limit))]:
        lines = valid[i][0].get("lines")
        if lines:
            refs.append(lines)
    return refs


def _fetch_compare(title, artist_disp, dur_s, album, keys, should_continue=None):
    """并行抓取全部已选歌词库，并用 pick_most_complete 选最全的一份。"""
    keys = tuple(keys)
    if not keys:
        return None
    futs = {}
    for k in keys:
        fn = (lambda key=k: _invoke_source_safe(
            key, title, artist_disp, artist_disp, dur_s, album, should_continue))
        futs[_compare_submit(fn, len(keys))] = k
    done = set()
    cancelled = False
    deadline = time.monotonic() + _COMPARE_TIMEOUT_S
    try:
        while len(done) < len(futs):
            if should_continue is not None and not should_continue():
                cancelled = True
                break
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            # 分片等待，代际取消时最多 0.2s 就能退出，不用等满 5 秒
            d, _ = wait(set(futs) - done, timeout=min(remaining, 0.2),
                        return_when=FIRST_COMPLETED)
            if d:
                done.update(d)
    finally:
        for fut in futs:
            if not fut.done():
                fut.cancel()

    if cancelled or (should_continue is not None and not should_continue()):
        return None

    candidates = []
    responded = False
    last_err = None
    for fut in done:
        try:
            cand, ok, err = fut.result()
        except Exception as e:
            cand, ok, err = None, False, e
        if ok:
            responded = True
        elif err is not None:
            last_err = err
            logging.debug("歌词库 %s 抓取异常: %r", futs.get(fut), err)
        if cand:
            candidates.append(cand)

    # 官方 TTML 无本地参照时会暂存候选：拿到其他来源歌词后做后置文本校验
    if "apple" in keys and not any(c.get("source_key") == "apple" for c in candidates):
        refs = _pick_compare_refs(
            candidates, (float(dur_s) * 1000.0) if dur_s else 0)
        if refs:
            oc = _normalize_candidate(
                _verify_pending_apple_refs(title, artist_disp, refs), "apple")
            if oc:
                candidates.append(oc)

    if not candidates:
        if not responded and last_err is not None:
            raise last_err
        return None
    best = pick_most_complete(candidates, duration_ms=(float(dur_s) * 1000.0) if dur_s else 0)
    return best


def fetch_lyrics(title: str, artist: str, duration_ms: float = 0, album: str = "",
                 should_continue=None, sources=None, compare: bool = False):
    """返回 {"v", "source", "kind", "lines": [...]}；确无歌词返回 None；网络异常抛出。

    行里可能带 bg=True（背景和声）与 agent/role（演唱人），用于合唱时同时显示两行。
    sources：启用的歌词库 key 列表（None=全部）；compare=True 时抓取全部已选来源并选最全。
    should_continue：可选回调，每个源尝试前检查（代际过期时提前中止）。
    """
    artist_disp = clean_artist(artist)
    dur_s = (duration_ms / 1000.0) if duration_ms else None
    keys = normalize_sources(sources)
    sig = config_signature(keys, compare)
    res = None

    if compare and len(keys) > 1:
        res = _fetch_compare(title, artist_disp, dur_s, album, keys, should_continue)
    else:
        responded = False
        last_err = None
        for key in keys:
            if should_continue is not None and not should_continue():
                return None
            try:
                r = _invoke_source(key, title, artist, artist_disp, dur_s, album,
                                   should_continue=should_continue)
                responded = True
                if r:
                    res = r
                    break
            except Exception as e:  # 单个源失败换下一个
                last_err = e
        if res is None:
            if not responded and last_err is not None:
                raise last_err
            if keys == ("apple",):
                # 用户只选了官方歌词库：官方内存 TTML 必须有文本参照才能防错配，
                # 这里临时借其他歌词库取参照文本做校验，校验通过仍只返回官方结果。
                res = _recover_apple_only(title, artist, artist_disp, dur_s, album,
                                          should_continue)
            if res is None:
                return None
        # 官方源无本地参照时暂存过候选：拿到回退源歌词后做一次后置校验
        if res.get("source_key") != "apple" and "apple" in keys:
            official = _normalize_candidate(
                _verify_pending_apple(title, artist_disp, res.get("lines") or []), "apple")
            if official:
                res = official

    if not res or not res.get("lines"):
        return None
    return {
        "v": CACHE_VERSION,
        "source": res.get("source") or SOURCE_LABELS.get(res.get("source_key"), ""),
        "kind": res.get("kind") or "word",
        "lines": res["lines"],
        "source_key": res.get("source_key") or _source_key_of(res.get("source")),
        "cfg_sig": sig,
    }


# ---------------------------------------------------------------- 缓存

_CACHE_IO_LOCK = threading.Lock()


def _key_norm(s: str) -> str:
    """缓存/偏移 key 归一化：保留括号里的版本信息（Live/feat/remix 不同版本不撞 key），
    只统一繁简、大小写、异体字与空白。搜索比较仍用 _norm（去括号）。"""
    s = _to_simplified(s or "").lower()
    for a, b in _VARIANT_FIXES.items():
        s = s.replace(a, b)
    return re.sub(r"\s+", " ", s).strip()


def cache_key(title: str, artist: str) -> str:
    raw = _key_norm(title) + "|" + _key_norm(clean_artist(artist))
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()


def cache_path(title: str, artist: str):
    return config.LYRICS_DIR / f"{cache_key(title, artist)}.json"


def load_cache(title: str, artist: str, require_sig: str | None = None):
    try:
        p = cache_path(title, artist)
        if p.exists():
            d = json.loads(p.read_text("utf-8"))
            if (isinstance(d, dict) and d.get("lines") and not d.get("not_found")
                    and d.get("v") == CACHE_VERSION):
                if require_sig is not None:
                    cached_sig = d.get("cfg_sig")
                    # 旧版缓存没有 cfg_sig：仅在当前配置就是默认「全选+不比对」时兼容
                    if cached_sig != require_sig:
                        default_sig = config_signature(None, False)
                        if not (cached_sig is None and require_sig == default_sig):
                            return None
                return d
    except Exception:
        pass
    return None


def save_cache(title: str, artist: str, data: dict) -> None:
    tmp = None
    try:
        # 不缓存「暂无歌词」：网络抖动或匹配失败一次后，换源/修好后不该永远读旧失败结果
        if not isinstance(data, dict) or data.get("not_found") or data.get("error") or not data.get("lines"):
            return
        config.ensure_dirs()
        p = cache_path(title, artist)
        # 原子替换：先写同目录临时文件再 os.replace，并发读不会看到半个 JSON
        tmp = p.with_name(p.name + f".tmp{threading.get_ident()}")
        tmp.write_text(json.dumps(data, ensure_ascii=False), "utf-8")
        with _CACHE_IO_LOCK:
            os.replace(tmp, p)
        tmp = None
    except Exception:
        pass
    finally:
        if tmp is not None:
            try:
                tmp.unlink()
            except Exception:
                pass


def delete_cache(title: str, artist: str) -> None:
    try:
        p = cache_path(title, artist)
        with _CACHE_IO_LOCK:
            if p.exists():
                p.unlink()
    except Exception:
        pass