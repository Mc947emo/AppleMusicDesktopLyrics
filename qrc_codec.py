# -*- coding: utf-8 -*-
"""QQ 音乐 QRC 加密歌词的解密与解析（纯 Python，无第三方依赖）。

- 加密算法：QQ 音乐私有的非标准 3DES 变体（按 8 字节分块，零填充，不做 CBC 链接），
  解密后是一段 zlib 压缩的数据，解压得到带 XML 头的 QRC 文本。
- 该实现移植自 @applemusic-like-lyrics/lyric（amll-lyric.mjs / qrc-decoder），
  仅用于把 QQ 音乐返回的逐字歌词解出来做本地显示。
"""
import html
import re
import zlib

__all__ = ["decrypt_qrc_hex", "parse_qrc", "extract_qrc_lines_text"]

KEY_1 = b"!@#)(*$%"
KEY_2 = b"123ZXC!@"
KEY_3 = b"!@#)(NHL"

S_BOXES = [[14, 4, 13, 1, 2, 15, 11, 8, 3, 10, 6, 12, 5, 9, 0, 7, 0, 15, 7, 4, 14, 2, 13, 1, 10, 6, 12, 11, 9, 5, 3, 8,
 4, 1, 14, 8, 13, 6, 2, 11, 15, 12, 9, 7, 3, 10, 5, 0, 15, 12, 8, 2, 4, 9, 1, 7, 5, 11, 3, 14, 10, 0, 6, 13],
 [15, 1, 8, 14, 6, 11, 3, 4, 9, 7, 2, 13, 12, 0, 5, 10, 3, 13, 4, 7, 15, 2, 8, 15, 12, 0, 1, 10, 6, 9, 11, 5,
 0, 14, 7, 11, 10, 4, 13, 1, 5, 8, 12, 6, 9, 3, 2, 15, 13, 8, 10, 1, 3, 15, 4, 2, 11, 6, 7, 12, 0, 5, 14, 9],
 [10, 0, 9, 14, 6, 3, 15, 5, 1, 13, 12, 7, 11, 4, 2, 8, 13, 7, 0, 9, 3, 4, 6, 10, 2, 8, 5, 14, 12, 11, 15, 1,
 13, 6, 4, 9, 8, 15, 3, 0, 11, 1, 2, 12, 5, 10, 14, 7, 1, 10, 13, 0, 6, 9, 8, 7, 4, 15, 14, 3, 11, 5, 2, 12],
 [7, 13, 14, 3, 0, 6, 9, 10, 1, 2, 8, 5, 11, 12, 4, 15, 13, 8, 11, 5, 6, 15, 0, 3, 4, 7, 2, 12, 1, 10, 14, 9,
 10, 6, 9, 0, 12, 11, 7, 13, 15, 1, 3, 14, 5, 2, 8, 4, 3, 15, 0, 6, 10, 10, 13, 8, 9, 4, 5, 11, 12, 7, 2, 14],
 [2, 12, 4, 1, 7, 10, 11, 6, 8, 5, 3, 15, 13, 0, 14, 9, 14, 11, 2, 12, 4, 7, 13, 1, 5, 0, 15, 10, 3, 9, 8, 6,
 4, 2, 1, 11, 10, 13, 7, 8, 15, 9, 12, 5, 6, 3, 0, 14, 11, 8, 12, 7, 1, 14, 2, 13, 6, 15, 0, 9, 10, 4, 5, 3],
 [12, 1, 10, 15, 9, 2, 6, 8, 0, 13, 3, 4, 14, 7, 5, 11, 10, 15, 4, 2, 7, 12, 9, 5, 6, 1, 13, 14, 0, 11, 3, 8,
 9, 14, 15, 5, 2, 8, 12, 3, 7, 0, 4, 10, 1, 13, 11, 6, 4, 3, 2, 12, 9, 5, 15, 10, 11, 14, 1, 7, 6, 0, 8, 13],
 [4, 11, 2, 14, 15, 0, 8, 13, 3, 12, 9, 7, 5, 10, 6, 1, 13, 0, 11, 7, 4, 9, 1, 10, 14, 3, 5, 12, 2, 15, 8, 6,
 1, 4, 11, 13, 12, 3, 7, 14, 10, 15, 6, 8, 0, 5, 9, 2, 6, 11, 13, 8, 1, 4, 10, 7, 9, 5, 0, 15, 14, 2, 3, 12],
 [13, 2, 8, 4, 6, 15, 11, 1, 10, 9, 3, 14, 5, 0, 12, 7, 1, 15, 13, 8, 10, 3, 7, 4, 12, 5, 6, 11, 0, 14, 9, 2,
 7, 11, 4, 1, 9, 12, 14, 2, 0, 6, 10, 13, 15, 3, 5, 8, 2, 1, 14, 7, 4, 10, 8, 13, 15, 12, 9, 0, 3, 5, 6, 11]]

P_BOX = [16, 7, 20, 21, 29, 12, 28, 17, 1, 15, 23, 26, 5, 18, 31, 10, 2, 8, 24, 14, 32, 27, 3, 9, 19, 13, 30, 6, 22,
 11, 4, 25]

E_BOX_TABLE = [32, 1, 2, 3, 4, 5, 4, 5, 6, 7, 8, 9, 8, 9, 10, 11, 12, 13, 12, 13, 14, 15, 16, 17, 16, 17, 18, 19, 20, 21,
 20, 21, 22, 23, 24, 25, 24, 25, 26, 27, 28, 29, 28, 29, 30, 31, 32, 1]

KEY_RND_SHIFT = [1, 1, 2, 2, 2, 2, 2, 2, 1, 2, 2, 2, 2, 2, 2, 1]

KEY_PERM_C = [56, 48, 40, 32, 24, 16, 8, 0, 57, 49, 41, 33, 25, 17, 9, 1, 58, 50, 42, 34, 26, 18, 10, 2, 59, 51, 43, 35]

KEY_PERM_D = [62, 54, 46, 38, 30, 22, 14, 6, 61, 53, 45, 37, 29, 21, 13, 5, 60, 52, 44, 36, 28, 20, 12, 4, 27, 19, 11, 3]

KEY_COMPRESSION = [13, 16, 10, 23, 0, 4, 2, 27, 14, 5, 20, 9, 22, 18, 11, 3, 25, 7, 15, 6, 26, 19, 12, 1, 40, 51, 30, 36, 46,
 54, 29, 39, 50, 44, 32, 47, 43, 48, 38, 55, 33, 52, 45, 41, 49, 35, 28, 31]

IP_RULE = [34, 42, 50, 58, 2, 10, 18, 26, 36, 44, 52, 60, 4, 12, 20, 28, 38, 46, 54, 62, 6, 14, 22, 30, 40, 48, 56, 64,
 8, 16, 24, 32, 33, 41, 49, 57, 1, 9, 17, 25, 35, 43, 51, 59, 3, 11, 19, 27, 37, 45, 53, 61, 5, 13, 21, 29,
 39, 47, 55, 63, 7, 15, 23, 31]

INV_IP_RULE = [37, 5, 45, 13, 53, 21, 61, 29, 38, 6, 46, 14, 54, 22, 62, 30, 39, 7, 47, 15, 55, 23, 63, 31, 40, 8, 48, 16,
 56, 24, 64, 32, 33, 1, 41, 9, 49, 17, 57, 25, 34, 2, 42, 10, 50, 18, 58, 26, 35, 3, 43, 11, 51, 19, 59, 27,
 36, 4, 44, 12, 52, 20, 60, 28]


_MASK32 = 0xFFFFFFFF


def _permute_from_key_bytes(key: bytes, table) -> int:
    """把 8 字节密钥按 QQ 音乐特有的位序（两个小端 32 位整数）取出成 bit 串。"""
    output = 0
    n = len(table)
    for i, pos in enumerate(table):
        word_index = pos >> 5
        bit_in_word = pos & 31
        byte_in_word = bit_in_word >> 3
        bit_in_byte = bit_in_word & 7
        if (key[word_index * 4 + 3 - byte_in_word] >> (7 - bit_in_byte)) & 1:
            output |= 1 << (n - 1 - i)
    return output


def _rotl28(v: int, amount: int) -> int:
    mask = 0xFFFFFFF0
    v &= mask
    return ((v << amount) | (v >> (28 - amount))) & mask


def _key_schedule(key: bytes, mode: int):
    schedule = [0] * 32
    c0 = _permute_from_key_bytes(key, KEY_PERM_C)
    d0 = _permute_from_key_bytes(key, KEY_PERM_D)
    c = c0 << 4
    d = d0 << 4
    for i in range(16):
        shift = KEY_RND_SHIFT[i]
        c = _rotl28(c, shift)
        d = _rotl28(d, shift)
        to_gen = 15 - i if mode == 1 else i
        sub = 0
        for k, pos in enumerate(KEY_COMPRESSION):
            if pos < 28:
                bit = (c >> (31 - pos)) & 1
            else:
                bit = (d >> (31 - (pos - 27))) & 1
            if bit:
                sub |= 1 << (47 - k)
        b5 = (sub >> 40) & 255
        b4 = (sub >> 32) & 255
        b3 = (sub >> 24) & 255
        high24 = (b5 << 16) | (b4 << 8) | b3
        b2 = (sub >> 16) & 255
        b1 = (sub >> 8) & 255
        b0 = sub & 255
        low24 = (b2 << 16) | (b1 << 8) | b0
        schedule[to_gen * 2] = high24
        schedule[to_gen * 2 + 1] = low24
    return schedule


def _apply_permutation(inp: int, rule) -> int:
    output = 0
    for i in range(64):
        src = rule[i]
        if (inp >> (64 - src)) & 1:
            output |= 1 << (63 - i)
    return output


def _calc_sbox_index(a: int) -> int:
    return (a & 32) | ((a & 31) >> 1) | ((a & 1) << 4)


def _apply_pbox_permutation(inp: int) -> int:
    inp &= _MASK32
    output = 0
    for i in range(32):
        src = P_BOX[i]
        if inp & (1 << (32 - src)):
            output |= 1 << (31 - i)
    return output & _MASK32


def _build_tables():
    ip_left = [0] * 2048
    ip_right = [0] * 2048
    inv_left = [0] * 2048
    inv_right = [0] * 2048
    for byte_pos in range(8):
        for byte_val in range(256):
            permuted = _apply_permutation(byte_val << (56 - byte_pos * 8), IP_RULE)
            idx = (byte_pos << 8) | byte_val
            ip_left[idx] = (permuted >> 32) & _MASK32
            ip_right[idx] = permuted & _MASK32
    for byte_pos in range(8):
        for byte_val in range(256):
            permuted = _apply_permutation(byte_val << (56 - byte_pos * 8), INV_IP_RULE)
            idx = (byte_pos << 8) | byte_val
            inv_left[idx] = (permuted >> 32) & _MASK32
            inv_right[idx] = permuted & _MASK32

    sp_table = [0] * 512
    for s_idx in range(8):
        for s_input in range(64):
            sbox_index = _calc_sbox_index(s_input)
            pre = (S_BOXES[s_idx][sbox_index] << (28 - s_idx * 4)) & _MASK32
            sp_table[(s_idx << 6) | s_input] = _apply_pbox_permutation(pre)

    ebox_high = [0] * 1024
    ebox_low = [0] * 1024
    for chunk_idx in range(4):
        shift = (3 - chunk_idx) * 8
        for byte_val in range(256):
            high24 = 0
            low24 = 0
            inp = (byte_val << shift) & _MASK32
            for i in range(24):
                if (inp >> (32 - E_BOX_TABLE[i])) & 1:
                    high24 |= 1 << (23 - i)
            for i in range(24, 48):
                if (inp >> (32 - E_BOX_TABLE[i])) & 1:
                    low24 |= 1 << (47 - i)
            idx = (chunk_idx << 8) | byte_val
            ebox_high[idx] = high24
            ebox_low[idx] = low24
    return ip_left, ip_right, inv_left, inv_right, sp_table, ebox_high, ebox_low


(IP_LEFT, IP_RIGHT, INV_IP_LEFT, INV_IP_RIGHT,
 SP_TABLE, EBOX_HIGH, EBOX_LOW) = _build_tables()

_DECRYPT_SCHEDULE = [
    _key_schedule(KEY_3, 1),
    _key_schedule(KEY_2, 0),
    _key_schedule(KEY_1, 1),
]


def _f_function(state: int, key_high24: int, key_low24: int) -> int:
    b0 = (state >> 24) & 255
    b1 = (state >> 16) & 255
    b2 = (state >> 8) & 255
    b3 = state & 255
    ehigh = EBOX_HIGH[b0] | EBOX_HIGH[256 | b1] | EBOX_HIGH[512 | b2] | EBOX_HIGH[768 | b3]
    elow = EBOX_LOW[b0] | EBOX_LOW[256 | b1] | EBOX_LOW[512 | b2] | EBOX_LOW[768 | b3]
    xh = ehigh ^ key_high24
    xl = elow ^ key_low24
    return (SP_TABLE[(xh >> 18) & 63]
            | SP_TABLE[64 | ((xh >> 12) & 63)]
            | SP_TABLE[128 | ((xh >> 6) & 63)]
            | SP_TABLE[192 | (xh & 63)]
            | SP_TABLE[256 | ((xl >> 18) & 63)]
            | SP_TABLE[320 | ((xl >> 12) & 63)]
            | SP_TABLE[384 | ((xl >> 6) & 63)]
            | SP_TABLE[448 | (xl & 63)]) & _MASK32


def _des_crypt(inp: bytes, schedule) -> bytes:
    left = 0
    right = 0
    for i in range(8):
        idx = (i << 8) | inp[i]
        left |= IP_LEFT[idx]
        right |= IP_RIGHT[idx]
    left &= _MASK32
    right &= _MASK32
    for i in range(15):
        temp = right
        right = (left ^ _f_function(right, schedule[i * 2], schedule[i * 2 + 1])) & _MASK32
        left = temp
    left = (left ^ _f_function(right, schedule[30], schedule[31])) & _MASK32

    out_left = 0
    out_right = 0
    for i in range(4):
        idx_l = (i << 8) | ((left >> (24 - i * 8)) & 255)
        out_left |= INV_IP_LEFT[idx_l]
        out_right |= INV_IP_RIGHT[idx_l]
        idx_r = ((i + 4) << 8) | ((right >> (24 - i * 8)) & 255)
        out_left |= INV_IP_LEFT[idx_r]
        out_right |= INV_IP_RIGHT[idx_r]
    out_left &= _MASK32
    out_right &= _MASK32
    return bytes((
        (out_left >> 24) & 255, (out_left >> 16) & 255,
        (out_left >> 8) & 255, out_left & 255,
        (out_right >> 24) & 255, (out_right >> 16) & 255,
        (out_right >> 8) & 255, out_right & 255,
    ))


def _inflate(data: bytes) -> bytes:
    last = None
    for wbits in (zlib.MAX_WBITS, -zlib.MAX_WBITS, zlib.MAX_WBITS | 32):
        try:
            return zlib.decompress(data, wbits)
        except zlib.error as e:  # 换一种头格式再试
            last = e
    raise ValueError(f"zlib 解压失败: {last}")


def decrypt_qrc_hex(encrypted_hex: str) -> str:
    """把 QQ 音乐 musicu 接口返回的十六进制 QRC 串解成带 XML 头的 QRC 明文。"""
    hex_str = re.sub(r"[^0-9a-fA-F]", "", encrypted_hex or "")
    if len(hex_str) % 2:
        raise ValueError("十六进制串长度不是偶数")
    raw = bytes.fromhex(hex_str)
    if len(raw) % 8:
        raise ValueError("加密数据长度不是 8 的倍数")
    out = bytearray(len(raw))
    s0, s1, s2 = _DECRYPT_SCHEDULE
    for i in range(0, len(raw), 8):
        block = raw[i:i + 8]
        block = _des_crypt(block, s0)
        block = _des_crypt(block, s1)
        block = _des_crypt(block, s2)
        out[i:i + 8] = block
    dec = _inflate(bytes(out))
    if dec[:3] == b"\xef\xbb\xbf":
        dec = dec[3:]
    return dec.decode("utf-8", "replace")


_TAG_RE = re.compile(r"<\s*(?:\?xml|QrcInfos|Lyric_\d|/?QrcInfos)[^>]*>", re.S)


def extract_qrc_lines_text(decrypted: str) -> str:
    """解密结果外面常包一层 XML（<Lyric_1 LyricContent=\"...\"/>），抽出里层的 QRC 行文本。

    没有 XML 包装时原样返回。QRC 行文本形如：
        [ti:歌名]
        [12340,3200](12340,300)字(12640,280)字...
    """
    s = decrypted
    m = re.search(r'LyricContent\s*=\s*"([^"]*)"', s, re.S)
    if m:
        s = html.unescape(m.group(1))
    else:
        # CDATA 形式
        m = re.search(r"<!\[CDATA\[(.*?)\]\]>", s, re.S)
        if m:
            s = m.group(1)
    return s.replace("\r\n", "\n").replace("\r", "\n")


_WORD_RE = re.compile(r"(.*?)\((\d+),(\d+)\)")
_LINE_RE = re.compile(r"^\[(\d+),(\d+)\]")
_BG_OPEN_RE = re.compile(r"^[(（]")
_BG_CLOSE_RE = re.compile(r"[）)]$")


def parse_qrc(qrc_text: str):
    """解析 QRC 逐字歌词。

    返回按行首时间排序的列表，每行：
        [line_start_ms, line_end_ms, words, is_bg]
    其中 words 为 [[word_start_ms, word_end_ms, 文本], ...]。
    """
    lines = []
    for raw in (qrc_text or "").splitlines():
        line = raw.strip()
        if not line:
            continue
        m = _LINE_RE.match(line)
        if not m:
            continue
        line_start = int(m.group(1))
        line_dur = int(m.group(2))
        content = line[m.end():].strip()
        if not content:
            continue
        words = []
        for wm in _WORD_RE.finditer(content):
            text = wm.group(1)
            ws = int(wm.group(2))
            wd = int(wm.group(3))
            if text == "":
                continue
            words.append([ws, ws + wd, text])
        if not words:
            continue
        is_bg = bool(_BG_OPEN_RE.search(words[0][2]) and _BG_CLOSE_RE.search(words[-1][2]))
        if is_bg:
            words[0][2] = _BG_OPEN_RE.sub("", words[0][2], count=1)
            words[-1][2] = _BG_CLOSE_RE.sub("", words[-1][2], count=1)
            words = [w for w in words if w[2] != ""]
            if not words:
                continue
        lines.append([line_start, line_start + line_dur, words, is_bg])
    lines.sort(key=lambda x: x[0])
    return lines
