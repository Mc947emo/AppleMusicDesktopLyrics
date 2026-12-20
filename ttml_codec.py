# -*- coding: utf-8 -*-
"""Apple Music TTML 逐字歌词解析（纯 Python，无第三方依赖）。

AMLL TTML 词库里保存的是 Apple Music 原生逐字歌词：
  - 每个 <p> 是一句，带 begin / end / ttm:agent（v1、v2 表示不同演唱人）
  - <p> 里的 <span begin end> 是逐字/逐词时间轴
  - 合唱时两个 <p> 的时间会重叠（例如男声一句还没唱完、女声已经接进来），
    解析后保留重叠与 agent，让悬浮窗可以同时显示两行
  - <span ttm:role="x-bg"> 是背景和声，单独拆成一条会与主句重叠的歌词行
"""
import re
import xml.etree.ElementTree as ET

__all__ = ["parse_ttml", "parse_time_ms"]


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1] if isinstance(tag, str) else ""


def _attr(el, name: str) -> str:
    """兼容带命名空间/不带命名空间的属性（ttm:agent、nsprefix:role 等）。"""
    if el is None:
        return ""
    for k, v in el.attrib.items():
        if k == name or k.rsplit("}", 1)[-1] == name or k.rsplit(":", 1)[-1] == name:
            return v or ""
    return ""


def parse_time_ms(value: str):
    """把 TTML 时间解析成毫秒。支持 HH:MM:SS.mmm、MM:SS.mmm、SS.mmm，也支持带帧号。"""
    s = (value or "").strip()
    if not s:
        return None
    # 去掉 TTML 可选的帧/子帧（HH:MM:SS:FF）
    parts = s.split(":")
    try:
        if len(parts) == 1:
            sec = float(parts[0].replace(",", "."))
            return int(round(sec * 1000))
        if len(parts) == 2:
            m, sec = int(parts[0]), float(parts[1].replace(",", "."))
            return int(round((m * 60 + sec) * 1000))
        if len(parts) >= 3:
            h = int(parts[0])
            m = int(parts[1])
            sec = float(parts[2].replace(",", "."))
            ms = int(round((h * 3600 + m * 60 + sec) * 1000))
            if len(parts) >= 4 and parts[3].isdigit():
                ms += int(round(int(parts[3]) * 1000.0 / 30.0))
            return ms
    except Exception:
        return None
    return None


def _plain_text(el, skip_roles=("x-bg", "x-translation", "x-roman")) -> str:
    """取元素内文字，跳过指定 role 的子元素；保留正常的空格/换行。"""
    if el is None:
        return ""
    out = []
    if el.text:
        out.append(el.text)
    for child in list(el):
        if _local(child.tag) != "span":
            if child.tail:
                out.append(child.tail)
            continue
        role = _attr(child, "role")
        if role not in skip_roles:
            out.append(_plain_text(child, skip_roles=skip_roles))
        if child.tail:
            out.append(child.tail)
    return "".join(out)


def _append_tail(text: str, tail: str) -> str:
    if tail and not text.strip() and not tail.strip():
        return text + tail
    return text + (tail or "")


def _collect_timed_words(el, words: list):
    """把普通 <span> 子节点收集成 [[ws_ms, we_ms, text], ...]。"""
    b = parse_time_ms(_attr(el, "begin"))
    e = parse_time_ms(_attr(el, "end"))
    role = _attr(el, "role")
    if role in ("x-bg", "x-translation", "x-roman"):
        return
    if b is not None and e is not None:
        txt = _plain_text(el, skip_roles=("x-bg", "x-translation", "x-roman"))
        if txt:
            words.append([b, max(e, b), txt])
        return
    # 没有时间信息的容器 span：继续往里找
    for child in list(el):
        if _local(child.tag) != "span":
            continue
        _collect_timed_words(child, words)
        if child.tail and words and not child.tail.strip():
            words[-1][2] += child.tail


def _collect_bg(el):
    """解析 <span ttm:role="x-bg"> 背景和声；返回 (words, translation)。"""
    words = []
    tr = ""
    # 背景和声自己的 begin/end 有时有、有时只给内层
    b_outer = parse_time_ms(_attr(el, "begin"))
    e_outer = parse_time_ms(_attr(el, "end"))
    if el.text and el.text.strip():
        # 极少数情况下 x-bg 直接带文字（没有内层 span）
        if b_outer is not None and e_outer is not None:
            words.append([b_outer, max(e_outer, b_outer), el.text])
    for child in list(el):
        if _local(child.tag) != "span":
            continue
        role = _attr(child, "role")
        if role in ("x-translation", "x-roman"):
            if role == "x-translation" and not tr:
                tr = _plain_text(child, skip_roles=()).strip()
            continue
        _collect_timed_words(child, words)
        if child.tail and not child.tail.strip() and words:
            words[-1][2] += child.tail
    if not words:
        txt = _plain_text(el, skip_roles=("x-translation", "x-roman"))
        if txt.strip() and b_outer is not None and e_outer is not None:
            words.append([b_outer, max(e_outer, b_outer), txt])
    return words, tr


def _trim_words(words: list):
    """去掉首尾空白字/空白；返回清理后的 words 与拼接文本。"""
    if not words:
        return [], ""
    words = [[int(w[0]), int(max(w[1], w[0])), str(w[2])] for w in words if str(w[2])]
    while words and not words[0][2].strip():
        words.pop(0)
    while words and not words[-1][2].strip():
        words.pop()
    if not words:
        return [], ""
    words[0][2] = words[0][2].lstrip()
    words[-1][2] = words[-1][2].rstrip()
    while words and not words[0][2]:
        words.pop(0)
    while words and not words[-1][2]:
        words.pop()
    text = "".join(w[2] for w in words).strip()
    return words, text


def _strip_parens(words: list):
    """背景和声常写 "(What can I do)"：去掉最外层括号。"""
    if not words:
        return words
    first = words[0][2].lstrip()
    last = words[-1][2].rstrip()
    if first.startswith(("(", "（")) and last.endswith((")", "）")):
        # 从第一个非空字的开头去掉一个左括号、最后一个字末尾去掉一个右括号
        for w in words:
            s = w[2].lstrip()
            if s:
                idx = w[2].index(s)
                if s[0] in "(（":
                    w[2] = w[2][:idx] + s[1:]
                break
        for w in reversed(words):
            stripped = w[2].rstrip()
            if stripped:
                if stripped.endswith((")", "）")):
                    w[2] = stripped[:-1] + w[2][len(stripped):]
                break
        words[:] = [w for w in words if w[2]]
    return words


def _collect_head_translations(root):
    """Apple Music 官方 TTML 把翻译放在 <head> 的 <translations> 里，
    以 <text for="L1"> 对应 <p itunes:key="L1">；优先取简体中文翻译。"""
    maps = []
    for el in root.iter():
        if _local(el.tag) != "translations":
            continue
        for tr_el in list(el):
            if _local(tr_el.tag) != "translation":
                continue
            lang = (_attr(tr_el, "lang") or "").lower()
            mp = {}
            for t_el in list(tr_el):
                if _local(t_el.tag) != "text":
                    continue
                key = _attr(t_el, "for")
                if not key:
                    continue
                txt = _plain_text(t_el, skip_roles=()).strip()
                if txt:
                    mp[key] = txt
            if mp:
                maps.append((lang, mp))
    if not maps:
        return {}
    for want in ("zh-hans", "zh-cn", "zh-hans-cn", "zh"):
        for lang, mp in maps:
            if lang == want or lang.startswith(want):
                return mp
    return maps[0][1]


def parse_ttml(ttml_text: str):
    """解析 TTML，返回按时间排序的歌词行列表。

    每行：{
        "t": line_start_ms, "e": line_end_ms,
        "text": 行文本, "tr": 翻译, "w": [[ws, we, 文本], ...] 或 None,
        "agent": 演唱人 id（v1/v2...）, "bg": bool（是否背景和声）
    }
    """
    raw = (ttml_text or "").lstrip("\ufeff").strip()
    if not raw:
        return []
    # 去掉非法控制字符（少数词库文件里可能出现）
    raw = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", "", raw)
    try:
        root = ET.fromstring(raw)
    except Exception:
        # 个别文件带未转义的 &，退一步做最小转义再试
        try:
            fixed = re.sub(r"&(?!(?:amp|lt|gt|quot|apos|#\d+|#x[0-9a-fA-F]+);)", "&amp;", raw)
            root = ET.fromstring(fixed)
        except Exception:
            return []

    head_trans = _collect_head_translations(root)
    lines = []
    for p in root.iter():
        if _local(p.tag) != "p":
            continue
        p_begin = parse_time_ms(_attr(p, "begin"))
        p_end = parse_time_ms(_attr(p, "end"))
        agent = _attr(p, "agent")
        p_key = _attr(p, "key")
        words = []
        tr = ""
        bg_items = []
        for child in list(p):
            if _local(child.tag) != "span":
                continue
            role = _attr(child, "role")
            if role == "x-bg":
                bg_words, bg_tr = _collect_bg(child)
                bg_words, bg_text = _trim_words(bg_words)
                if bg_words:
                    _strip_parens(bg_words)
                    bg_text = "".join(w[2] for w in bg_words).strip()
                    bg_b = parse_time_ms(_attr(child, "begin"))
                    bg_e = parse_time_ms(_attr(child, "end"))
                    if bg_b is None:
                        bg_b = bg_words[0][0]
                    if bg_e is None:
                        bg_e = bg_words[-1][1]
                    bg_items.append({
                        "t": int(bg_b), "e": int(max(bg_e, bg_b)),
                        "text": bg_text, "tr": bg_tr,
                        "w": bg_words, "agent": agent, "bg": True,
                    })
                if child.tail and not child.tail.strip() and words:
                    words[-1][2] += child.tail
                continue
            if role in ("x-translation", "x-roman"):
                if role == "x-translation" and not tr:
                    tr = _plain_text(child, skip_roles=()).strip()
                if child.tail and not child.tail.strip() and words:
                    words[-1][2] += child.tail
                continue
            _collect_timed_words(child, words)
            if child.tail:
                if not child.tail.strip():
                    if words:
                        words[-1][2] += child.tail
                # 非空 tail 一般是缩进/换行，忽略
            if role == "x-bg":
                continue

        if not tr and p_key:
            tr = head_trans.get(p_key, "")

        # 行级文字：如果没有任何带时间的 span，用 p 的纯文本当整行（逐行退回）
        if not words:
            plain = _plain_text(p, skip_roles=("x-bg", "x-translation", "x-roman")).strip()
            if plain and p_begin is not None:
                t0 = p_begin
                e0 = p_end if p_end is not None else p_begin + 4000
                lines.append({
                    "t": int(t0), "e": int(max(e0, t0)), "text": plain, "tr": tr,
                    "w": None, "agent": agent, "bg": False,
                })
            lines.extend(bg_items)
            continue

        words, text = _trim_words(words)
        if not words or not text:
            lines.extend(bg_items)
            continue
        if p_begin is None:
            p_begin = words[0][0]
        if p_end is None:
            p_end = words[-1][1]
        lines.append({
            "t": int(p_begin), "e": int(max(p_end, p_begin)), "text": text, "tr": tr,
            "w": words, "agent": agent, "bg": False,
        })
        lines.extend(bg_items)

    lines.sort(key=lambda x: (x["t"], 1 if x.get("bg") else 0))
    # 去重（同一行有时在 TTML 里重复一次）
    out = []
    seen = set()
    for ln in lines:
        if not str(ln.get("text") or "").strip():
            continue
        key = (ln["t"], ln["e"], ln["text"], bool(ln.get("bg")))
        if key in seen:
            continue
        seen.add(key)
        out.append(ln)
    return out