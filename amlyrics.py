# -*- coding: utf-8 -*-
"""从 AppleMusic.exe 进程内存里只读提取当前加载的官方 TTML 歌词。

Apple Music 自己播放歌词时，会把服务器返回的 syllable-lyrics TTML 字符串放在
AppleMusic.exe 的私有堆内存里。这里用 ReadProcessMemory 只读扫描（不注入、不修改
目标进程），把其中的 <tt ...>...</tt> 取出来；同一份 XML 只保留一次。

只扫描 MEM_PRIVATE + PAGE_READWRITE、8KB~4MB 的小块堆区域：
实测全量扫 1.2GB 需要约 7 秒，而 TTML 字符串位于普通堆块里，过滤后约 0.3 秒。
"""
import ctypes
import ctypes.wintypes as wintypes
import hashlib
import re

import ttml_codec

PROCESS_NAME = "AppleMusic.exe"
PROCESS_QUERY_INFORMATION = 0x0400
PROCESS_VM_READ = 0x0010
TH32CS_SNAPPROCESS = 0x00000002

MEM_COMMIT = 0x1000
MEM_PRIVATE = 0x20000
PAGE_GUARD = 0x100
PAGE_READWRITE = 0x04

MIN_REGION_BYTES = 8 * 1024
MAX_REGION_BYTES = 4 * 1024 * 1024
MAX_TTML_BYTES = 1024 * 1024
MAX_TTML_COUNT = 64

_BODY_DUR_RE = re.compile(r'<body\b[^>]*\bdur="([^"]+)"')
_P_END_RE = re.compile(r'<p\b[^>]*\bend="([^"]+)"')

try:
    _k32 = ctypes.WinDLL("kernel32", use_last_error=True)
except Exception:  # pragma: no cover - 非 Windows 环境下仅用于导入不报错
    _k32 = None


class _MBI64(ctypes.Structure):
    _fields_ = [
        ("BaseAddress", ctypes.c_ulonglong),
        ("AllocationBase", ctypes.c_ulonglong),
        ("AllocationProtect", wintypes.DWORD),
        ("__alignment1", wintypes.DWORD),
        ("RegionSize", ctypes.c_ulonglong),
        ("State", wintypes.DWORD),
        ("Protect", wintypes.DWORD),
        ("Type", wintypes.DWORD),
        ("__alignment2", wintypes.DWORD),
    ]


class _PROCESSENTRY32W(ctypes.Structure):
    _fields_ = [
        ("dwSize", wintypes.DWORD),
        ("cntUsage", wintypes.DWORD),
        ("th32ProcessID", wintypes.DWORD),
        ("th32DefaultHeapID", ctypes.c_size_t),
        ("th32ModuleID", wintypes.DWORD),
        ("cntThreads", wintypes.DWORD),
        ("th32ParentProcessID", wintypes.DWORD),
        ("pcPriClassBase", wintypes.LONG),
        ("dwFlags", wintypes.DWORD),
        ("szExeFile", wintypes.WCHAR * 260),
    ]


def _bind_api():
    if _k32 is None:
        return
    _k32.OpenProcess.restype = wintypes.HANDLE
    _k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    _k32.CloseHandle.restype = wintypes.BOOL
    _k32.CloseHandle.argtypes = [wintypes.HANDLE]
    _k32.VirtualQueryEx.restype = ctypes.c_size_t
    _k32.VirtualQueryEx.argtypes = [
        wintypes.HANDLE, ctypes.c_void_p, ctypes.POINTER(_MBI64), ctypes.c_size_t,
    ]
    _k32.ReadProcessMemory.restype = wintypes.BOOL
    _k32.ReadProcessMemory.argtypes = [
        wintypes.HANDLE, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_size_t,
        ctypes.POINTER(ctypes.c_size_t),
    ]
    _k32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    _k32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
    _k32.Process32FirstW.restype = wintypes.BOOL
    _k32.Process32FirstW.argtypes = [wintypes.HANDLE, ctypes.POINTER(_PROCESSENTRY32W)]
    _k32.Process32NextW.restype = wintypes.BOOL
    _k32.Process32NextW.argtypes = [wintypes.HANDLE, ctypes.POINTER(_PROCESSENTRY32W)]


_bind_api()


def find_pids(name: str = PROCESS_NAME) -> list[int]:
    """用 Toolhelp 快照找同名进程 PID（不依赖第三方库）。"""
    if _k32 is None:
        return []
    snap = _k32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
    if not snap or snap == wintypes.HANDLE(-1).value:
        return []
    pids: list[int] = []
    try:
        entry = _PROCESSENTRY32W()
        entry.dwSize = ctypes.sizeof(_PROCESSENTRY32W)
        ok = _k32.Process32FirstW(snap, ctypes.byref(entry))
        target = (name or "").lower()
        while ok:
            if str(entry.szExeFile or "").lower() == target:
                pids.append(int(entry.th32ProcessID))
            ok = _k32.Process32NextW(snap, ctypes.byref(entry))
    finally:
        _k32.CloseHandle(snap)
    return pids


def ttml_duration_ms(raw: str) -> int:
    """取 TTML 的整曲时长（优先 <body dur>，否则最后一句的 end）。"""
    m = _BODY_DUR_RE.search(raw or "")
    if m:
        v = ttml_codec.parse_time_ms(m.group(1))
        if v:
            return int(v)
    best = 0
    for end in _P_END_RE.findall(raw or ""):
        v = ttml_codec.parse_time_ms(end)
        if v and v > best:
            best = int(v)
    return best


def _scan_process(pid: int, seen: dict[str, dict]) -> bool:
    """扫描单个进程；成功打开返回 True（即使没找到 TTML）。"""
    h = _k32.OpenProcess(PROCESS_QUERY_INFORMATION | PROCESS_VM_READ, False, pid)
    if not h:
        return False
    try:
        mbi = _MBI64()
        buf = ctypes.create_string_buffer(MAX_REGION_BYTES)
        got = ctypes.c_size_t(0)
        addr = 0
        limit = 0x7FFFFFFFFFFF
        while addr < limit and len(seen) < MAX_TTML_COUNT:
            if not _k32.VirtualQueryEx(h, ctypes.c_void_p(addr),
                                       ctypes.byref(mbi), ctypes.sizeof(mbi)):
                break
            base = int(mbi.BaseAddress)
            size = int(mbi.RegionSize)
            if size <= 0:
                break
            addr = base + size
            if (mbi.State != MEM_COMMIT or mbi.Type != MEM_PRIVATE
                    or (mbi.Protect & 0xFF) != PAGE_READWRITE
                    or (mbi.Protect & PAGE_GUARD)):
                continue
            if size < MIN_REGION_BYTES or size > MAX_REGION_BYTES:
                continue
            got.value = 0
            if not _k32.ReadProcessMemory(h, ctypes.c_void_p(base), buf, size,
                                          ctypes.byref(got)):
                continue
            if not got.value:
                continue
            data = bytes(buf[:got.value])
            pos = 0
            while len(seen) < MAX_TTML_COUNT:
                i = data.find(b"<tt ", pos)
                if i < 0:
                    break
                pos = i + 4
                if b"xmlns" not in data[i:i + 180]:
                    continue
                j = data.find(b"</tt>", i)
                if j < 0:
                    continue
                j += 5
                if j - i > MAX_TTML_BYTES:
                    continue
                blob = data[i:j]
                if b"<body" not in blob or b"<p" not in blob:
                    continue
                try:
                    raw = blob.decode("utf-8")
                except Exception:
                    continue
                hsh = hashlib.sha1(blob).hexdigest()
                if hsh in seen:
                    pos = j
                    continue
                seen[hsh] = {
                    "raw": raw,
                    "sha1": hsh,
                    "duration_ms": ttml_duration_ms(raw),
                    "addr": int(base + i),
                }
                pos = j
    finally:
        _k32.CloseHandle(h)
    return True


def scan_ttml() -> list[dict] | None:
    """扫描当前 AppleMusic.exe 内存里所有不同的 TTML。

    返回 None：没有找到/无法打开 Apple Music 进程；
    返回 []：进程存在但当前内存里没有 TTML 字符串（可能歌词尚未加载或这首歌无歌词）；
    返回 [{"raw","sha1","duration_ms","addr"}, ...]：按内存里出现顺序。
    """
    if _k32 is None:
        return None
    pids = find_pids(PROCESS_NAME)
    if not pids:
        return None
    seen: dict[str, dict] = {}
    opened = False
    for pid in pids[:2]:
        try:
            if _scan_process(pid, seen):
                opened = True
        except Exception:
            continue
    if not opened:
        return None
    return list(seen.values())