# -*- coding: utf-8 -*-
"""歌词抓取 / LRC / QRC 解析 / 本地缓存。

数据源（按优先级）：
  1. QQ 音乐 QRC（逐字时间轴，直接解密 musicu 接口返回的加密串）—— 主力，卡拉OK逐字高亮
  2. QQ 音乐普通 LRC（QRC 拿不到时的兜底）
  3. LRCLIB（开放接口，无需鉴权）
  4. 网易云音乐（公开检索接口）
歌词统一转换成简体中文后展示。
"""
import base64
import bisect
import hashlib
import html
import json
import re
import ssl
import urllib.parse
import urllib.request

import config
import qrc_codec

# 缓存结构版本：旧版（只有行级 [[ms,text,trans]]）的缓存直接作废，重新走 QRC 逐字源
CACHE_VERSION = 2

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


def _norm(s: str) -> str:
    s = _BRACKET_RE.sub(" ", s or "").lower()
    return _PUNCT_RE.sub(" ", s).strip()


def clean_artist(artist: str) -> str:
    """Apple Music 的 SMTC artist 常是 “歌手 — 专辑”，取前半段。"""
    a = (artist or "").strip()
    for sep in (" — ", " – ", " - ", "—"):
        if sep in a:
            head = a.split(sep)[0].strip()
            if head:
                return head
    return a


def _artist_tokens(artist: str) -> list[str]:
    raw = clean_artist(artist)
    parts = re.split(r"\s*(?:&|/|、|,|，|feat\.?|ft\.?|×|x)\s*", raw, flags=re.I)
    out = []
    for p in parts:
        n = _norm(p)
        if n and n not in out:
            out.append(n)
    return out


def _artist_match(tokens: list[str], cand_artist: str) -> bool:
    c = _norm(cand_artist)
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
    tnorm = _norm(title)
    tokens = _artist_tokens(artist)
    best, best_score = None, 0
    for it in arr:
        synced = (it.get("syncedLyrics") or "").strip()
        if not synced:
            continue
        ctitle = _norm(it.get("trackName") or "")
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
        if _norm(best.get("trackName") or "") != tnorm:
            return None
    return {"source": "LRCLIB", "lyric": best["syncedLyrics"], "trans": ""}


def _search_lrclib(title: str, artist: str, duration_s: float | None):
    params = {"track_name": title, "artist_name": artist}
    arr = _get_json("https://lrclib.net/api/search?" + urllib.parse.urlencode(params), timeout=8)
    r = _pick_lrclib(arr, title, artist, duration_s, require_artist=False)
    if r:
        return r
    # 歌手字段对不上（比如合唱、多艺人写法）时只按歌名搜，但强校验歌手
    arr = _get_json(
        "https://lrclib.net/api/search?" + urllib.parse.urlencode({"track_name": title}),
        timeout=8,
    )
    return _pick_lrclib(arr, title, artist, duration_s, require_artist=True)


def _search_netease(title: str, artist: str, duration_s: float | None):
    q = f"{title} {artist}".strip()
    url = "https://music.163.com/api/search/get/web?" + urllib.parse.urlencode(
        {"s": q, "type": 1, "limit": 10, "offset": 0}
    )
    j = _get_json(url, {"Referer": "https://music.163.com/"}, timeout=8)
    songs = (j.get("result") or {}).get("songs") or []
    tnorm = _norm(title)
    tokens = _artist_tokens(artist)
    best, best_score = None, 0
    for s in songs:
        if _norm(s.get("name") or "") != tnorm:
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
    if not _TIME_TAG.search(lrc):
        return None
    return {"source": "网易云音乐", "lyric": lrc, "trans": tlrc if tlrc.strip() else ""}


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


def _qq_pick_song(title: str, artist: str, duration_s: float | None):
    """smartbox 搜歌 + 单曲详情校验时长，返回最匹配的 songmid；没把握返回 None。"""
    tnorm = _norm(title)
    tokens = _artist_tokens(artist)
    items = _qq_smartbox(f"{title} {artist}".strip())
    scored = []
    seen = set()
    for it in items[:12]:
        if not isinstance(it, dict):
            continue
        mid = str(it.get("mid") or "")
        if not mid or mid in seen:
            continue
        cname = _norm(str(it.get("name") or ""))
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
        seen.add(mid)
        scored.append((score, mid, singer))
    scored.sort(key=lambda x: -x[0])
    cands = scored[:3]
    if not cands:
        return None

    best = None
    for base_score, mid, singer in cands:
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
                    score += 4.0
                elif diff <= 8:
                    score += 2.0
                elif diff > 20:
                    score -= 3.0
            if _norm(det["name"]) == tnorm:
                score += 1.0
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


def _qq_word_lines(data: dict):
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

    lines = []
    for line_start, line_end, words, _is_bg in parsed:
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
        lines.append({"t": int(line_start), "e": int(max(line_end, line_start)),
                      "text": text, "tr": tr, "w": clean_words})
    return lines or None


def _qq_lrc(mid: str):
    url = "https://c.y.qq.com/lyric/fcgi-bin/fcg_query_lyric_new.fcg?" + urllib.parse.urlencode(
        {"songmid": mid, "format": "json", "nobase64": 1, "g_tk": 5381})
    j = _get_json(url, _QQ_HEADERS, timeout=8)
    if not isinstance(j, dict):
        return "", ""
    return (html.unescape(str(j.get("lyric") or "")),
            html.unescape(str(j.get("trans") or "")))


def _search_qq(title: str, artist: str, duration_s: float | None):
    mid = _qq_pick_song(title, artist, duration_s)
    if not mid:
        return None
    try:
        data = _qq_play_lyric(mid)
    except Exception:
        data = {}
    lines = _qq_word_lines(data) if data else None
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


def fetch_lyrics(title: str, artist: str, duration_ms: float = 0):
    """返回 {"v", "source", "lines": [{"t","e","text","tr","w"}, ...]}；确无歌词返回 None；网络异常抛出。

    w（逐字时间轴）为 [[word_start_ms, word_end_ms, 文本], ...] 或 None（逐行 LRC 源）。
    """
    artist_disp = clean_artist(artist)
    dur_s = (duration_ms / 1000.0) if duration_ms else None
    res = None
    responded = False
    last_err = None
    for fn in (_search_qq, _search_lrclib, _search_netease):
        try:
            r = fn(title, artist_disp, dur_s)
            responded = True
            if r:
                res = r
                break
        except Exception as e:  # 单个源失败换下一个
            last_err = e
    if res is None:
        if not responded and last_err is not None:
            raise last_err
        return None

    if res.get("kind") == "word":
        return {"v": CACHE_VERSION, "source": res["source"], "lines": res["lines"]}

    lines = parse_lrc(res["lyric"])
    if not lines:
        return None
    full = _attach_translation(lines, res.get("trans") or "")
    out = []
    # 统一简体
    for t, s, tr in full:
        s = _to_simplified(s)
        tr = _to_simplified(tr) if tr else ""
        out.append({"t": int(t), "e": 0, "text": s, "tr": tr, "w": None})
    return {"v": CACHE_VERSION, "source": res["source"], "lines": out}


# ---------------------------------------------------------------- 缓存

def cache_key(title: str, artist: str) -> str:
    raw = _norm(title) + "|" + _norm(clean_artist(artist))
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()


def cache_path(title: str, artist: str):
    return config.LYRICS_DIR / f"{cache_key(title, artist)}.json"


def load_cache(title: str, artist: str):
    try:
        p = cache_path(title, artist)
        if p.exists():
            d = json.loads(p.read_text("utf-8"))
            if isinstance(d, dict) and "lines" in d and d.get("v") == CACHE_VERSION:
                return d
    except Exception:
        pass
    return None


def save_cache(title: str, artist: str, data: dict) -> None:
    try:
        config.ensure_dirs()
        p = cache_path(title, artist)
        p.write_text(json.dumps(data, ensure_ascii=False), "utf-8")
    except Exception:
        pass


def delete_cache(title: str, artist: str) -> None:
    try:
        p = cache_path(title, artist)
        if p.exists():
            p.unlink()
    except Exception:
        pass