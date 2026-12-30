# -*- coding: utf-8 -*-
"""Apple Music 内部播放时钟（CMTimebase）读取。

原理（T1.0.02 新增）：
  Apple Music（Windows 版）真正的音频播放引擎不在 AppleMusic.exe 里，而在随它启动的
  AMPLibraryAgent.exe 进程中（CoreMedia.dll = Apple CoreMedia 的 Windows 移植，FigPlayer 播放栈）。
  该引擎的播放时钟是一个 CMTimebase 对象，对外只通过导出函数 CMTimebaseGetTime 暴露当前播放位置
  （CMTime：value / timescale 秒，timescale=1e9，即纳秒级；实测与系统时钟严格 1.0000 同步）。
  Apple Music 自己的歌词面板用的就是这个时钟。

  本模块做的事（只读时钟，不改 Apple Music 任何行为）：
    1. 在 AMPLibraryAgent.exe 里对 CoreMedia!CMTimebaseGetTime 入口做一个 inline hook
       （跳板保留原指令，调用原函数后把返回的 CMTime 和当时的 QPC 时间戳写进一块共享数据区）；
    2. 本进程每 20ms 通过 ReadProcessMemory 读那块数据（seqlock 风格校验，避免撕裂读）；
    3. get_position_ms() 用「样本位置 + (当前 QPC − 样本 QPC)」外推，每次新样本（约 1 秒一批，
       每次 4 连发）自动重锚 —— 相当于直接读 Apple Music 内部播放时钟，误差在毫秒级。
  附加处理：
    - 暂停时由 SMTC 播放状态判定：冻结在最后一个样本位置，不外推（SMTC 状态最多滞后约 0.35 秒）；
    - 拖动/切歌：样本位置跳变，直接跟随样本；
    - 超过 1.8 秒没有新样本、进程退出、无权限等情况：get_position_ms() 返回 None，调用方回退到 SMTC 时钟；
    - AMPLibraryAgent 重启后自动重新寻找 PID 并挂接；
    - 退出时恢复原函数入口字节（写后读回校验）；共享块故意不释放（8KB，目标进程退出时回收）：
      恢复入口的瞬间可能有目标线程正在跳板里执行，立即释放会让它访问已释放内存而崩溃。
      若上次异常退出遗留了已挂好的 hook（带 MAGIC），则直接复用旧 hook，不改动目标进程。
"""
import ctypes
import logging
import struct
import threading
import time
from ctypes import wintypes, c_size_t, c_void_p

# ---- 常量 -----------------------------------------------------------------
PROC_NAME = "AMPLibraryAgent.exe"
MODULE_NAME = "coremedia.dll"
EXPORT_NAME = "CMTimebaseGetTime"
MAGIC = 0x4B4C4D41            # 'AMLK' 小端：共享块 data+0x38 处，用于识别遗留 hook
BLOCK_SIZE = 0x2000
TRAMP_OFF = 0x200
DATA_OFF = 0x400
MAGIC_OFF = 0x38
MAX_EXTRAP_S = 4 * 3600.0     # 样本只来一批时也可按 QPC 持续外推（内部时钟与 QPC 严格同步）；超过 4 小时才判失效
POLL_INTERVAL = 0.02
MIN_TIMESCALE = 100           # 过滤切歌瞬间 1Hz/异常低 timescale 的伪 timebase 样本
ZERO_STUCK_S = 0.15           # 连续两次 0 位置间隔超过此值视为“卡死在 0”的伪 timebase
SMTC_MATCH_TOL_S = 4.0        # 候选/锁定 timebase 位置须与 SMTC 进度一致（防切到歌词动画等伪 timebase）
REATTACH_EVERY = 2.0
TB_LOCK_CONFIRM_N = 2         # 连续 2 个同 tb 样本才锁定主播放 timebase
TB_SWITCH_STALE_S = 1.5       # 锁定 tb 静默超过此时长才允许切换
TB_SWITCH_CONFIRM_N = 2       # 新 tb 连续 2 个样本才切换

# hook 代码模板（keystone 预编译，长度 117）：
#   mov rax, TRAMP ; call rax ; ... QPC ... ; mov rdx, DATA ; 写 seq/qpc/value/timescale/flags/epoch/tb
HOOK_TEMPLATE = bytes.fromhex(
    "5356574883ec404889cb4889d648b88877665544332211ffd04889c7488d4c2420"
    "48b800ffeeddccbbaa99ffd048ba78695a4b3c2d1e0f488b44242048894208488b03"
    "488942108b4308488942188b430c48894220488b43104889422848897230488b0248"
    "ffc04889024889f84883c4405f5e5bc3")
TPL_TRAMP_OFF = 15
TPL_QPC_OFF = 35
TPL_DATA_OFF = 47

# 已知 CoreMedia.dll（AppleMusicWin 1.1795.14598.0）CMTimebaseGetTime 序言：
#   48 8b c4             mov rax, rsp
#   53                   push rbx
#   55                   push rbp
#   48 81 ec 98 00 00 00 sub rsp, 0x98
#   f2 0f 10 0d xx xx xx xx  movsd xmm1, qword ptr [rip+disp32]   ← 需要重定位（偏移 12，长度 8，disp 在 +16）
KNOWN_PREFIX = bytes.fromhex("488bc453554881ec98000000f20f100d")
KNOWN_STOLEN = 20
KNOWN_DISP_OFF = 16
KNOWN_INSN_END = 20

# ---- Win32 -----------------------------------------------------------------
k32 = ctypes.WinDLL("kernel32", use_last_error=True)
k32.OpenProcess.restype = wintypes.HANDLE
k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
k32.CloseHandle.argtypes = [wintypes.HANDLE]
k32.ReadProcessMemory.restype = wintypes.BOOL
k32.ReadProcessMemory.argtypes = [wintypes.HANDLE, c_void_p, c_void_p, c_size_t, ctypes.POINTER(c_size_t)]
k32.WriteProcessMemory.restype = wintypes.BOOL
k32.WriteProcessMemory.argtypes = [wintypes.HANDLE, c_void_p, c_void_p, c_size_t, ctypes.POINTER(c_size_t)]
k32.VirtualAllocEx.restype = c_void_p
k32.VirtualAllocEx.argtypes = [wintypes.HANDLE, c_void_p, c_size_t, wintypes.DWORD, wintypes.DWORD]
k32.VirtualFreeEx.restype = wintypes.BOOL
k32.VirtualFreeEx.argtypes = [wintypes.HANDLE, c_void_p, c_size_t, wintypes.DWORD]
k32.VirtualProtectEx.restype = wintypes.BOOL
k32.VirtualProtectEx.argtypes = [wintypes.HANDLE, c_void_p, c_size_t, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD)]
k32.FlushInstructionCache.restype = wintypes.BOOL
k32.FlushInstructionCache.argtypes = [wintypes.HANDLE, c_void_p, c_size_t]
k32.QueryPerformanceCounter.restype = wintypes.BOOL
k32.QueryPerformanceCounter.argtypes = [ctypes.POINTER(ctypes.c_int64)]
k32.QueryPerformanceFrequency.restype = wintypes.BOOL
k32.QueryPerformanceFrequency.argtypes = [ctypes.POINTER(ctypes.c_int64)]
k32.K32EnumProcessModulesEx.restype = wintypes.BOOL
k32.K32EnumProcessModulesEx.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.HMODULE), wintypes.DWORD,
                                        ctypes.POINTER(wintypes.DWORD), wintypes.DWORD]
k32.K32GetModuleFileNameExW.restype = wintypes.DWORD
k32.K32GetModuleFileNameExW.argtypes = [wintypes.HANDLE, wintypes.HMODULE, wintypes.LPWSTR, wintypes.DWORD]

_freq = ctypes.c_int64()
k32.QueryPerformanceFrequency(ctypes.byref(_freq))
QPC_FREQ = float(_freq.value or 10_000_000)

_PROCESS_RIGHTS = 0x0001 | 0x0002 | 0x0004 | 0x0008 | 0x0010 | 0x0020 | 0x0400 | 0x1000


def qpc_now() -> int:
    c = ctypes.c_int64()
    k32.QueryPerformanceCounter(ctypes.byref(c))
    return c.value


class _PROCESSENTRY32W(ctypes.Structure):
    _fields_ = [
        ("dwSize", wintypes.DWORD), ("cntUsage", wintypes.DWORD), ("th32ProcessID", wintypes.DWORD),
        ("th32DefaultHeapID", ctypes.c_size_t), ("th32ModuleID", wintypes.DWORD),
        ("cntThreads", wintypes.DWORD), ("th32ParentProcessID", wintypes.DWORD),
        ("pcPriClassBase", ctypes.c_long), ("dwFlags", wintypes.DWORD),
        ("szExeFile", wintypes.WCHAR * 260),
    ]


def find_process_pid(exe_name: str = PROC_NAME):
    """Toolhelp32 找进程 PID（同名取第一个）。"""
    try:
        k32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
        k32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
        k32.Process32FirstW.argtypes = [wintypes.HANDLE, ctypes.POINTER(_PROCESSENTRY32W)]
        k32.Process32NextW.argtypes = [wintypes.HANDLE, ctypes.POINTER(_PROCESSENTRY32W)]
        snap = k32.CreateToolhelp32Snapshot(0x2, 0)
        if snap in (None, 0) or snap == wintypes.HANDLE(-1).value:
            return None
        try:
            pe = _PROCESSENTRY32W()
            pe.dwSize = ctypes.sizeof(_PROCESSENTRY32W)
            ok = k32.Process32FirstW(snap, ctypes.byref(pe))
            while ok:
                if pe.szExeFile.lower() == exe_name.lower():
                    return int(pe.th32ProcessID)
                ok = k32.Process32NextW(snap, ctypes.byref(pe))
        finally:
            k32.CloseHandle(snap)
    except Exception:
        pass
    return None


class _AttachError(Exception):
    pass


def _rpm(h, addr, n):
    buf = ctypes.create_string_buffer(n)
    got = c_size_t(0)
    if k32.ReadProcessMemory(h, c_void_p(addr), buf, n, ctypes.byref(got)) and got.value == n:
        return buf.raw
    return None


def _wpm(h, addr, data):
    got = c_size_t(0)
    if not k32.WriteProcessMemory(h, c_void_p(addr), data, len(data), ctypes.byref(got)) or got.value != len(data):
        raise _AttachError("WriteProcessMemory 失败 @0x%X err=%d" % (addr, ctypes.get_last_error()))


def _module_bases(h):
    arr = (wintypes.HMODULE * 2048)()
    need = wintypes.DWORD()
    out = {}
    if not k32.K32EnumProcessModulesEx(h, arr, ctypes.sizeof(arr), ctypes.byref(need), 0x03):
        return out
    for i in range(min(2048, need.value // ctypes.sizeof(wintypes.HMODULE))):
        b = ctypes.create_unicode_buffer(520)
        k32.K32GetModuleFileNameExW(h, arr[i], b, 520)
        out[b.value.split("\\")[-1].lower()] = arr[i]
    return out


def _find_export_rva(h, mod_base, func_name):
    """在目标进程已加载的模块映像里解析 PE 导出表，返回函数 RVA。"""
    hdr = _rpm(h, mod_base, 0x1000)
    if not hdr or hdr[:2] != b"MZ":
        raise _AttachError("模块头读取失败")
    e_lfanew = struct.unpack_from("<I", hdr, 0x3C)[0]
    nt = _rpm(h, mod_base + e_lfanew, 0x120)
    if not nt or nt[:4] != b"PE\0\0":
        raise _AttachError("PE 头异常")
    opt = 24
    magic = struct.unpack_from("<H", nt, opt)[0]
    if magic != 0x20B:
        raise _AttachError("不是 PE32+ 模块")
    exp_rva, exp_size = struct.unpack_from("<II", nt, opt + 0x70)
    if not exp_rva:
        raise _AttachError("无导出表")
    ed = _rpm(h, mod_base + exp_rva, 0x28)
    if not ed:
        raise _AttachError("导出目录读取失败")
    num_names = struct.unpack_from("<I", ed, 0x18)[0]
    funcs_rva = struct.unpack_from("<I", ed, 0x1C)[0]
    names_rva = struct.unpack_from("<I", ed, 0x20)[0]
    ords_rva = struct.unpack_from("<I", ed, 0x24)[0]
    if num_names > 60000:
        raise _AttachError("导出数量异常")
    names_tbl = _rpm(h, mod_base + names_rva, num_names * 4)
    ords_tbl = _rpm(h, mod_base + ords_rva, num_names * 2)
    if not names_tbl or not ords_tbl:
        raise _AttachError("导出名字表读取失败")
    want = func_name.encode("ascii")
    target_l = want.lower()
    for i in range(num_names):
        name_rva = struct.unpack_from("<I", names_tbl, i * 4)[0]
        raw = _rpm(h, mod_base + name_rva, len(want) + 2)
        if not raw:
            continue
        if raw[:len(want)].lower() == target_l and raw[len(want):len(want) + 1] == b"\0":
            ord_idx = struct.unpack_from("<H", ords_tbl, i * 2)[0]
            fn_rva = _rpm(h, mod_base + funcs_rva + ord_idx * 4, 4)
            if not fn_rva:
                raise _AttachError("导出地址读取失败")
            return struct.unpack("<I", fn_rva)[0]
    raise _AttachError("找不到导出函数 %s" % func_name)


def _alloc_near(h, target_addr, size, stop_evt=None):
    """在目标函数 ±2GB 内找一块空闲内存（RIP 相对指令重定位后仍可达）。"""
    k32.VirtualAllocEx.restype = c_void_p
    base0 = target_addr & ~0xFFFF
    for k in range(1, 6000):
        if stop_evt is not None and stop_evt.is_set():
            return None
        for sgn in (1, -1):
            cand = base0 + sgn * k * 0x10000
            if cand <= 0x10000:
                continue
            r = k32.VirtualAllocEx(h, c_void_p(cand), size, 0x3000, 0x40)
            if r:
                if abs(r - target_addr) < 0x60000000:
                    return r
                k32.VirtualFreeEx(h, c_void_p(r), 0, 0x8000)
    return None


def _analyze_prologue(code: bytes, target_va: int, use_known: bool = True):
    """返回 (stolen_len, fixups)；fixups = [(disp_off_in_stolen, insn_len, insn_va)]。

    已知版本直接走硬编码（快、零依赖）；未知版本（Apple Music 更新了 CoreMedia.dll）用 capstone
    动态反汇编序言：找到 ≥14 字节的完整指令边界，并记录每条 RIP 相对寻址指令的 disp32 位置，
    之后在跳板里重定位。遇到分支/无法识别的 disp 布局则抛 _AttachError（调用方回退 SMTC）。
    """
    if use_known and code[:len(KNOWN_PREFIX)] == KNOWN_PREFIX:
        return KNOWN_STOLEN, [(KNOWN_DISP_OFF, 8, target_va + 12)]
    # 未知版本：用 capstone 动态分析（T1.0.05 起已打包进 exe）
    try:
        from capstone import Cs, CS_ARCH_X86, CS_MODE_64
        from capstone.x86 import X86_OP_MEM, X86_REG_RIP
    except Exception:
        raise _AttachError("CoreMedia 版本/序言与预期不符，且没有 capstone 可动态分析")
    md = Cs(CS_ARCH_X86, CS_MODE_64)
    md.detail = True
    stolen = 0
    fixups = []
    for ins in md.disasm(code, target_va):
        off = stolen
        if ins.mnemonic.startswith("j") or ins.mnemonic in ("call", "ret", "retf", "iret", "syscall", "int", "int3", "loop"):
            raise _AttachError("序言含分支/控制流指令，放弃 inline hook")
        stolen += ins.size
        for op in ins.operands:
            if op.type == X86_OP_MEM and op.mem.base == X86_REG_RIP:
                disp_off = off + ins.size - 4
                try:
                    enc_disp = struct.unpack_from("<i", code, disp_off)[0]
                except Exception:
                    enc_disp = None
                if enc_disp != op.mem.disp:
                    raise _AttachError("RIP 相对指令的 disp32 不在指令末尾，暂不支持自动重定位")
                fixups.append((disp_off, ins.size, ins.address))
        if stolen >= 14:
            break
    if stolen < 14:
        raise _AttachError("序言长度不足")
    return stolen, fixups


def selftest_prologue() -> str:
    """--diag 自检：强制走 capstone 动态路径解析已知版本序言，验证打包后的反汇编链路可用。"""
    try:
        import capstone as _cs
        sample = KNOWN_PREFIX + b"\x00\x00\x00\x00" + b"\x00" * 12
        stolen, fixups = _analyze_prologue(sample, 0x180000000, use_known=False)
        ok = (stolen == KNOWN_STOLEN and len(fixups) == 1 and fixups[0][0] == KNOWN_DISP_OFF)
        return "OK stolen=%d fixups=%r (%s %s)" % (stolen, fixups, "match-known" if ok else "DIFF", getattr(_cs, "__version__", ""))
    except Exception as e:
        return "FAIL %r" % (e,)


class InternalClock:
    """后台线程挂接 AMPLibraryAgent 的 CMTimebase 时钟，供歌词窗口每帧查询。"""

    def __init__(self):
        self._lock = threading.RLock()
        self._stop_evt = threading.Event()
        self._thread = None
        # 样本状态
        self._has_sample = False
        self._pos_s = 0.0
        self._qpc = 0
        self._seq = 0
        self._seen = 0
        self._track_gen = 0        # 切歌代数：防止 reset 瞬间正在处理的旧歌样本写回
        # 播放 timebase 锁定：CMTimebaseGetTime 是公共导出，需忽略其他 CMTimebase 的调用样本
        self._tb_lock = None
        self._tb_last_t = 0.0
        self._tb_pending = None
        self._tb_pending_n = 0
        self._tb_pending_pos = None
        self._tb_pending_q = 0
        self._tb_switch = None
        self._tb_switch_n = 0
        self._tb_switch_pos = None
        self._tb_switch_q = 0
        # 候选 timebase 池：{tb: {"pos", "q", "seq", "n", "at"}}
        # 真实播放 timebase 往往只在拖动/切歌时被 Apple Music 采样一次（连发 2~4 帧），
        # 而 SMTC 进度在快速拖动后可能滞后几十秒；因此候选不因瞬时不一致丢弃，
        # 等 SMTC 追上后再复核并锁定。伪 timebase（歌词动画/卡死 0）永远不会被 SMTC 追上。
        self._tb_cands = {}
        self._locked_pos = None
        self._locked_q = 0
        self._last_sample_t = 0.0
        self._smtc_status = ""
        self._smtc_pos_s = None
        self._smtc_pos_q = 0
        self._smtc_first_t = 0.0
        # 连接状态
        self._h = None
        self._pid = None
        self._blk = None
        self._data_va = None
        self._orig_prefix = None
        self._we_installed = False
        self._state_text = "未连接"
        self._last_attach_try = 0.0
        self._last_err = ""

    # ---------------- 对外接口

    def start(self):
        if self._thread and self._thread.is_alive():
            return
        self._stop_evt.clear()
        self._thread = threading.Thread(target=self._run, name="amclock", daemon=True)
        self._thread.start()

    def stop(self):
        self._stop_evt.set()
        if self._thread:
            self._thread.join(timeout=3.0)
            if self._thread.is_alive():
                # 清理只由后台线程在 _run 的 finally 里做（单一所有者）：
                # 这里若抢先关句柄/清字段，会和仍在挂接中的后台线程互相踩。
                logging.warning("内部时钟线程未在 3 秒内退出，交由其自行清理")
        else:
            self._cleanup(detach_target=True)

    def status_text(self) -> str:
        with self._lock:
            return self._state_text

    def get_position_ms(self):
        """返回当前播放位置（毫秒，float）；内部时钟不可用时返回 None（调用方回退 SMTC）。"""
        with self._lock:
            if not self._has_sample:
                return None
            pos_s = self._pos_s
            q = self._qpc
            smtc = self._smtc_status
        dt = (qpc_now() - q) / QPC_FREQ
        if dt < -0.08:
            return None
        if dt < 0:
            dt = 0.0
        # 暂停/停止：SMTC 状态优先（最多滞后一个 SMTC 轮询周期），冻结在最后一个样本位置，不外推
        if smtc and smtc != "playing":
            return max(0.0, pos_s * 1000.0)
        if dt > MAX_EXTRAP_S:
            return None
        return max(0.0, (pos_s + dt) * 1000.0)

    def note_status(self, status: str, pos_ms=None):
        """SMTC 播放状态/位置（playing / paused / stopped …），由控制器在每次 SMTC 更新时调用。

        内部样本可能只在界面交互时批量出现；用 SMTC 状态在暂停/恢复瞬间冻结或续跑外推，
        并在外部拖动进度导致与估算偏差超过 2.5 秒时用 SMTC 位置重新锚定。
        """
        now_q = qpc_now()
        with self._lock:
            prev = self._smtc_status
            if status:
                fresh_sample = bool(
                    self._has_sample and self._last_sample_t
                    and time.monotonic() - self._last_sample_t <= 2.0
                )
                if self._has_sample:
                    if prev == "playing" and status != "playing":
                        dt = max(0.0, (now_q - self._qpc) / QPC_FREQ)
                        if dt <= MAX_EXTRAP_S:
                            self._pos_s += dt
                        self._qpc = now_q
                    elif prev != "playing" and status == "playing":
                        self._qpc = now_q
                    if pos_ms is not None and not fresh_sample:
                        sm = max(0.0, float(pos_ms) / 1000.0)
                        if status == "playing" and prev == "playing":
                            dt = max(0.0, (now_q - self._qpc) / QPC_FREQ)
                            cur = self._pos_s + dt if dt <= MAX_EXTRAP_S else self._pos_s
                            if abs(sm - cur) > 2.5:
                                self._pos_s = sm
                                self._qpc = now_q
                        elif status != "playing" and abs(sm - self._pos_s) > 2.0:
                            self._pos_s = sm
                            self._qpc = now_q
                self._smtc_status = status
                if pos_ms is not None:
                    if self._smtc_pos_s is None:
                        self._smtc_first_t = time.monotonic()
                    self._smtc_pos_s = max(0.0, float(pos_ms) / 1000.0)
                    self._smtc_pos_q = now_q
        if status and pos_ms is not None and self._tb_cands:
            # SMTC 首次/后续位置到达后立刻复核候选，避免 need_smtc 候选在 SMTC 尚未
            # 初始化时因 15 秒过期被丢掉（复用旧挂接且暂无新样本的场景）。
            try:
                self._verify_pending()
            except Exception:
                pass

    def _smtc_expected_s(self, at_qpc=None):
        with self._lock:
            if self._smtc_pos_s is None:
                return None
            exp = self._smtc_pos_s
            if self._smtc_status == "playing" and self._smtc_pos_q:
                q = qpc_now() if at_qpc is None else at_qpc
                exp += (q - self._smtc_pos_q) / QPC_FREQ
            return max(0.0, exp)

    def sample_count(self):
        with self._lock:
            return self._seen

    def reset_for_track(self):
        """切歌：丢弃上一首的样本与 timebase 锁定，避免旧歌位置继续外推到新歌。

        共享块里已存在的历史样本属于上一首/旧状态：把 _seq 对齐到共享块当前序号
        跳过它们（未挂接/测试场景保持原 _seq）；等新歌产生新样本后，再走候选池 +
        SMTC 复核重新锁定。SMTC 状态与位置保留给回退使用。
        """
        with self._lock:
            self._track_gen += 1
            self._has_sample = False
            self._pos_s = 0.0
            self._qpc = 0
            self._last_sample_t = 0.0
            self._reset_timebase_lock()
            if self._h and self._data_va:
                try:
                    head = _rpm(self._h, self._data_va, 16)
                    if head:
                        self._seq = struct.unpack_from("<Q", head, 0)[0]
                except Exception:
                    pass

    def sample_age(self):
        """距最近一次有效内部时钟样本的秒数；无样本返回 None。"""
        with self._lock:
            if not self._has_sample or not self._last_sample_t:
                return None
            return max(0.0, time.monotonic() - self._last_sample_t)

    def is_fresh(self, max_age=MAX_EXTRAP_S):
        age = self.sample_age()
        return age is not None and age <= max_age

    # ---------------- 后台线程

    def _set_state(self, text, log=False, warn=False):
        changed = text != self._state_text
        self._state_text = text
        if changed and log:
            (logging.warning if warn else logging.info)("内部时钟: %s", text)

    def _run(self):
        try:
            while not self._stop_evt.is_set():
                if self._h is None:
                    now = time.monotonic()
                    if now - self._last_attach_try >= REATTACH_EVERY:
                        self._last_attach_try = now
                        self._try_attach()
                    self._stop_evt.wait(0.15)
                    continue
                # 已连接：轮询共享数据块
                raw = _rpm(self._h, self._data_va, 0x40)
                if raw is None:
                    self._handle_detached()
                    continue
                seq, q, val, ts, flags, epoch, tb, magic = struct.unpack_from("<QQqQQqQI", raw, 0)
                with self._lock:
                    seq_cur = self._seq
                    gen = self._track_gen
                if seq != seq_cur:
                    self._on_sample(seq, q, val, ts, flags, tb, gen=gen)
                if self._tb_cands:
                    self._verify_pending()
                self._stop_evt.wait(POLL_INTERVAL)
        finally:
            # 单一所有者清理：无论正常停止还是异常退出，都由本线程恢复入口/关句柄
            self._cleanup(detach_target=True)

    def _reset_timebase_lock(self):
        with self._lock:
            self._tb_lock = None
            self._tb_last_t = 0.0
            self._tb_pending = None
            self._tb_pending_n = 0
            self._tb_pending_pos = None
            self._tb_pending_q = 0
            self._tb_switch = None
            self._tb_switch_n = 0
            self._tb_switch_pos = None
            self._tb_switch_q = 0
            self._tb_cands = {}
            self._locked_pos = None
            self._locked_q = 0

    @staticmethod
    def _zero_stuck(prev_pos, prev_q, pos_s, q):
        """同一 timebase 连续两次都停在 0 且间隔足够长 → 伪 timebase。"""
        if pos_s != 0.0 or prev_pos != 0.0 or not prev_q or not q:
            return False
        return (q - prev_q) / QPC_FREQ >= ZERO_STUCK_S

    def _stuck(self, prev_pos, prev_q, pos_s, q):
        """同一 timebase 连续样本位置几乎不变且跨过阈值：卡死伪时钟。

        0 值无论播放状态都算卡死（兼容旧行为）；非零值只在 SMTC 明确为 playing
        时才算卡死，避免暂停期间把正常冻结的播放时钟误判为伪时钟。
        """
        if prev_pos is None or not prev_q or not q:
            return False
        if (q - prev_q) / QPC_FREQ < ZERO_STUCK_S:
            return False
        if abs(pos_s - prev_pos) > 0.02:
            return False
        if pos_s == 0.0 and prev_pos == 0.0:
            return True
        with self._lock:
            return self._smtc_status == "playing"

    def _candidate_matches_smtc(self, c, at_qpc=None):
        """候选样本按 QPC 外推到 at_qpc 后，是否与 SMTC 进度吻合（允许 SMTC 未知）。"""
        exp = self._smtc_expected_s(at_qpc)
        if exp is None:
            return not c.get("need_smtc", False)
        q = qpc_now() if at_qpc is None else at_qpc
        with self._lock:
            playing = self._smtc_status == "playing"
        cur = c["pos"] + (max(0.0, (q - c["q"]) / QPC_FREQ) if playing else 0.0)
        return abs(cur - exp) <= SMTC_MATCH_TOL_S

    def _promote_timebase(self, tb, c, now, switched=False):
        """把已通过 SMTC 复核的候选 timebase 提升为锁定主时钟。"""
        old = self._tb_lock
        if switched and old is not None:
            logging.warning("内部时钟：timebase 切换 0x%X -> 0x%X（原 tb 超过 %.1fs 无样本，SMTC 复核通过）",
                            old, tb, TB_SWITCH_STALE_S)
        else:
            exp = self._smtc_expected_s(c["q"])
            if exp is not None:
                logging.info("内部时钟：锁定 timebase 0x%X（SMTC 复核偏差 %+.2fs）",
                             tb, c["pos"] - exp)
            else:
                logging.info("内部时钟：锁定 timebase 0x%X", tb)
        self._tb_lock = tb
        self._tb_last_t = now
        self._tb_cands = {}
        self._locked_pos = c["pos"]
        self._locked_q = c["q"]
        self._tb_switch = None
        self._tb_switch_n = 0
        self._tb_switch_pos = None
        self._tb_switch_q = 0
        with self._lock:
            self._seen += 1
            self._has_sample = True
            # 只单调推进序号：候选的 seq 可能早于已处理过的最新样本，
            # 回写旧值会让共享块里的新样本被误判为重复/重放。
            self._seq = max(self._seq, int(c.get("seq", self._seq)))
            self._qpc = c["q"]
            self._pos_s = c["pos"]
            self._last_sample_t = now

    def _verify_pending(self, at_qpc=None):
        with self._lock:
            self._verify_pending_locked(at_qpc)

    def _verify_pending_locked(self, at_qpc=None):
        """周期性复核候选 timebase：等 SMTC 追上拖动后的真实位置再锁定，避免永久回退 SMTC。"""
        now = time.monotonic()
        now_q = qpc_now() if at_qpc is None else at_qpc
        smtc_known = self._smtc_pos_s is not None
        # 清理过老候选（伪 timebase 等不到 SMTC 吻合）；need_smtc 候选在 SMTC
        # 尚未给过任何位置前不按 15 秒过期，等 note_status 首帧到达后立即复核。
        for k in list(self._tb_cands.keys()):
            c = self._tb_cands[k]
            if c.get("need_smtc"):
                if not smtc_known:
                    continue
                # 等到 SMTC 首帧后才开始计算这 15 秒等待期
                ref = max(c.get("at", now), self._smtc_first_t or 0.0)
                if now - ref > 15.0:
                    self._tb_cands.pop(k, None)
            elif now - c.get("at", now) > 15.0:
                self._tb_cands.pop(k, None)
        lock = self._tb_lock
        for tb, c in list(self._tb_cands.items()):
            if lock is not None:
                if tb == lock:
                    continue
                if now - self._tb_last_t < TB_SWITCH_STALE_S:
                    continue
            if c.get("n", 0) < TB_LOCK_CONFIRM_N:
                continue
            if self._candidate_matches_smtc(c, now_q):
                self._promote_timebase(tb, c, now, switched=(lock is not None))
                return

    def _on_sample(self, seq, q, val, ts, flags, tb=0, gen=None):
        with self._lock:
            if gen is not None and gen != self._track_gen:
                return
            self._on_sample_locked(seq, q, val, ts, flags, tb)

    def _on_sample_locked(self, seq, q, val, ts, flags, tb=0):
        # 无论样本是否可用都推进已处理序号：候选阶段不能在 _run 里被同一 seq 反复喂入，
        # 否则 c 的位置/QPC 永远停在第一帧；SMTC 追上后也不会刷新，候选池无法锁定。
        self._seq = seq
        if ts < MIN_TIMESCALE or (flags & 1) == 0:   # kCMTimeFlags_Valid + 合理 timescale
            return
        pos_s = val / float(ts)
        if pos_s < -0.5 or pos_s > 24 * 3600.0:
            return
        if pos_s < 0:
            pos_s = 0.0
        now = time.monotonic()
        if self._tb_lock is not None and tb == self._tb_lock:
            # 已锁定的真实播放时钟：样本位置是权威；SMTC 在快速拖动后会整体滞后，
            # 不能再用 SMTC 即时位置否决/清空已锁定 timebase。
            if self._stuck(self._locked_pos, self._locked_q, pos_s, q):
                # 已锁定的 timebase 卡死在某个位置（0 或非零）：不刷新样本时间，
                # 让它超龄后回退 SMTC / 等待真实 timebase 成为候选。
                return
            if self._smtc_expected_s(q) is not None:
                exp = self._smtc_expected_s(q)
                if abs(pos_s - exp) > SMTC_MATCH_TOL_S:
                    logging.debug("内部时钟：锁定 tb 0x%X 位置 %.2fs 与 SMTC %.2fs 偏差（拖动滞后，继续信任内部时钟）",
                                  tb, pos_s, exp)
            self._tb_last_t = now
            self._locked_pos = pos_s
            self._locked_q = q
            self._tb_cands.clear()
            self._tb_switch = None
            self._tb_switch_n = 0
            self._tb_switch_pos = None
            self._tb_switch_q = 0
            with self._lock:
                self._seen += 1
                self._has_sample = True
                self._seq = seq
                self._qpc = q
                self._pos_s = pos_s
                self._last_sample_t = now
            return

        # 未锁定，或锁定的 timebase 静默后出现其他 tb：登记为候选，等 SMTC 复核后再锁定
        if self._tb_lock is not None and now - self._tb_last_t < TB_SWITCH_STALE_S:
            # 锁定 tb 仍活跃，其他 tb 的零散样本忽略
            return
        c = self._tb_cands.get(tb)
        if c is None:
            c = {"pos": pos_s, "q": q, "seq": seq, "n": 1, "at": now}
            self._tb_cands[tb] = c
        else:
            if self._stuck(c.get("pos"), c.get("q"), pos_s, q):
                self._tb_cands.pop(tb, None)
                return
            c.update({"pos": pos_s, "q": q, "seq": seq, "n": c.get("n", 0) + 1, "at": now})
        # 最多保留最近 4 个候选，防止异常 tb 地址无限增长
        if len(self._tb_cands) > 4:
            for k in sorted(self._tb_cands, key=lambda x: self._tb_cands[x]["at"])[:-4]:
                self._tb_cands.pop(k, None)
        self._verify_pending()

    def _handle_detached(self):
        self._cleanup(detach_target=False)
        self._set_state("目标进程已退出或连接丢失（等待重新连接）", log=True, warn=True)
        # 重置样本，避免用到旧时钟
        with self._lock:
            self._has_sample = False
            self._last_sample_t = 0.0
            self._seq = 0
            self._seen = 0
        self._reset_timebase_lock()
        self._last_attach_try = 0.0
        self._last_err = ""

    def _try_attach(self):
        pid = find_process_pid(PROC_NAME)
        if not pid:
            self._set_state("未找到 %s（Apple Music 未在播放？）" % PROC_NAME)
            return
        try:
            self._attach(pid)
        except Exception as e:
            msg = str(e)
            self._cleanup(detach_target=False)
            if msg != self._last_err:
                self._last_err = msg
                self._set_state("挂接失败 pid=%d: %s（回退 SMTC 时钟）" % (pid, msg), log=True, warn=True)
            else:
                self._state_text = "挂接失败: %s" % msg

    def _attach(self, pid):
        h = k32.OpenProcess(_PROCESS_RIGHTS, False, pid)
        if not h:
            raise _AttachError("OpenProcess 失败 err=%d（权限不足）" % ctypes.get_last_error())
        handed_over = False   # self._h 接管之前，任何异常都必须在这里关掉句柄（防泄漏）
        try:
            mods = _module_bases(h)
            cm_base = mods.get(MODULE_NAME)
            k32_base = mods.get("kernel32.dll")
            if not cm_base:
                raise _AttachError("目标进程未加载 CoreMedia.dll")
            if not k32_base:
                raise _AttachError("找不到 kernel32.dll")
            exp_rva = _find_export_rva(h, cm_base, EXPORT_NAME)
            target = cm_base + exp_rva
            code = _rpm(h, target, 32)
            if not code:
                raise _AttachError("目标函数内存不可读")

            # 情况 A：上次遗留的 hook（入口已是我们写的绝对跳转）
            if code[:6] == b"\xFF\x25\x00\x00\x00\x00":
                blk = struct.unpack_from("<Q", code, 6)[0]
                data_va = blk + DATA_OFF
                d = _rpm(h, data_va, 0x40)
                if d and struct.unpack_from("<I", d, MAGIC_OFF)[0] == MAGIC:
                    with self._lock:
                        self._h = h
                        handed_over = True
                        self._pid = pid
                        self._blk = blk
                        self._data_va = data_va
                        self._orig_prefix = None
                        self._we_installed = False
                        self._has_sample = False
                        self._seen = 0
                        self._reset_timebase_lock()
                        initial, hq, hval, hts, hflags, hepoch, htb, _hm = struct.unpack_from("<QQqQQqQI", d, 0)
                        self._seq = initial   # 跳过历史样本，但若样本仍新鲜可交给 SMTC 复核后复用
                        try:
                            if (htb and hts >= MIN_TIMESCALE and (hflags & 1) and
                                    0 <= hval / float(hts) <= 24 * 3600.0):
                                age = (qpc_now() - hq) / QPC_FREQ
                                # 只复用最近 3 秒内的历史样本；更老的样本可能属于上一首/旧会话，
                                # 即使位置碰巧与当前 SMTC 吻合也会带入错误偏移。
                                pos_seed = max(0.0, hval / float(hts))
                                if 0.0 <= age <= min(MAX_EXTRAP_S, 3.0):
                                    self._tb_cands[htb] = {
                                        "pos": pos_seed, "q": hq, "seq": initial,
                                        "n": TB_LOCK_CONFIRM_N, "at": time.monotonic(), "need_smtc": True,
                                    }
                                else:
                                    # 旧样本本身过了 3 秒，但只要它仍与当前 SMTC 进度吻合（例如暂停
                                    # 后重启程序 / 歌词页关闭不再采样），就以当前 QPC 重新锚定并锁定，
                                    # 不再因为“复用旧 hook 无新样本”整首歌退化为 SMTC 粗估。
                                    exp_now = self._smtc_expected_s()
                                    if exp_now is not None and abs(pos_seed - exp_now) <= SMTC_MATCH_TOL_S:
                                        self._tb_cands[htb] = {
                                            "pos": pos_seed, "q": qpc_now(), "seq": initial,
                                            "n": TB_LOCK_CONFIRM_N, "at": time.monotonic(), "need_smtc": False,
                                        }
                        except Exception:
                            self._tb_cands = {}
                    self._set_state("已连接 pid=%d（复用已有挂接，共享块 0x%X）" % (pid, blk), log=True)
                    return
                raise _AttachError("入口已被其他程序修改")

            # 情况 B：全新的挂接
            self_qpc_va = ctypes.cast(k32.QueryPerformanceCounter, c_void_p).value
            hm = ctypes.WinDLL("kernel32").GetModuleHandleW
            hm.restype = c_void_p
            hm.argtypes = [wintypes.LPCWSTR]
            self_k32 = hm("kernel32.dll")
            qpc_rva = self_qpc_va - self_k32
            tqpc = k32_base + qpc_rva

            stolen_len, fixups = _analyze_prologue(code, target)
            blk = _alloc_near(h, target, BLOCK_SIZE, stop_evt=self._stop_evt)
            if not blk:
                raise _AttachError("目标进程内找不到可用的近地址内存")
            if self._stop_evt.is_set():
                # 退出中：入口还没改，释放刚分配的空块是安全的
                k32.VirtualFreeEx(h, c_void_p(blk), 0, 0x8000)
                raise _AttachError("停止中，放弃挂接")
            hook_va = blk
            tramp_va = blk + TRAMP_OFF
            data_va = blk + DATA_OFF
            patched = False   # 入口字节是否已被改写（决定失败回滚策略）
            try:
                # 跳板：重定位 stolen 字节 + 绝对跳回
                stolen_adj = bytearray(code[:stolen_len])
                for disp_off, insn_len, insn_va in fixups:
                    orig_disp = struct.unpack_from("<i", stolen_adj, disp_off)[0]
                    # 修正：disp_new = disp_old + (insn_va − trampoline_insn_va)
                    insn_off_in_stolen = insn_va - target
                    new_disp = orig_disp + insn_va - (tramp_va + insn_off_in_stolen)
                    if not (-2147483648 <= new_disp <= 2147483647):
                        raise _AttachError("跳板重定位超出 ±2GB")
                    struct.pack_into("<i", stolen_adj, disp_off, new_disp)
                back = b"\xFF\x25\x00\x00\x00\x00" + struct.pack("<Q", target + stolen_len)
                tramp = bytes(stolen_adj) + back
                # hook 模板
                hook = bytearray(HOOK_TEMPLATE)
                struct.pack_into("<Q", hook, TPL_TRAMP_OFF, tramp_va)
                struct.pack_into("<Q", hook, TPL_QPC_OFF, tqpc)
                struct.pack_into("<Q", hook, TPL_DATA_OFF, data_va)
                # 写目标进程内存
                _wpm(h, tramp_va, tramp)
                _wpm(h, hook_va, bytes(hook))
                init_data = bytearray(0x40)
                struct.pack_into("<I", init_data, MAGIC_OFF, MAGIC)
                _wpm(h, data_va, bytes(init_data))
                # 改入口：绝对跳转 jmp qword ptr [rip+0] -> hook_va
                patch = b"\xFF\x25\x00\x00\x00\x00" + struct.pack("<Q", hook_va)
                page = target & ~0xFFF
                old_prot = wintypes.DWORD(0)
                if not k32.VirtualProtectEx(h, c_void_p(page), 0x2000, 0x40, ctypes.byref(old_prot)):
                    raise _AttachError("VirtualProtectEx 失败 err=%d" % ctypes.get_last_error())
                try:
                    _wpm(h, target, patch)
                    patched = True
                    k32.FlushInstructionCache(h, c_void_p(target), len(patch))
                finally:
                    tmp = wintypes.DWORD(0)
                    k32.VirtualProtectEx(h, c_void_p(page), 0x2000, old_prot.value, ctypes.byref(tmp))
                self._orig_prefix = code[:stolen_len]
            except Exception:
                if patched:
                    # 入口已改写：先尽力恢复原字节；无论恢复与否都不释放共享块
                    # （可能有目标线程正在跳板里执行，释放即崩溃；8KB 留给进程退出回收）
                    self._restore_entry(h, target, code[:stolen_len])
                else:
                    # 入口从未改写，共享块无人引用，释放是安全的
                    try:
                        k32.VirtualFreeEx(h, c_void_p(blk), 0, 0x8000)
                    except Exception:
                        pass
                raise

            self._h = h
            handed_over = True
            self._pid = pid
            self._blk = blk
            self._data_va = data_va
            self._we_installed = True
            self._has_sample = False
            self._seq = 0
            self._seen = 0
            self._reset_timebase_lock()
            self._set_state("已连接 pid=%d（%s RVA=0x%X，共享块 0x%X）" % (pid, EXPORT_NAME, exp_rva, blk), log=True)
        except Exception:
            if not handed_over:
                try:
                    k32.CloseHandle(h)
                except Exception:
                    pass
            raise

    @staticmethod
    def _restore_entry(h, target, prefix) -> bool:
        """把目标函数入口恢复为原字节，写后读回校验；返回是否确认恢复成功。"""
        try:
            page = target & ~0xFFF
            old_prot = wintypes.DWORD(0)
            if not k32.VirtualProtectEx(h, c_void_p(page), 0x2000, 0x40, ctypes.byref(old_prot)):
                logging.warning("恢复入口：VirtualProtectEx 失败 err=%d", ctypes.get_last_error())
                return False
            try:
                _wpm(h, target, prefix)
                k32.FlushInstructionCache(h, c_void_p(target), len(prefix))
            finally:
                tmp = wintypes.DWORD(0)
                k32.VirtualProtectEx(h, c_void_p(page), 0x2000, old_prot.value, ctypes.byref(tmp))
            back = _rpm(h, target, len(prefix))
            if back == prefix:
                return True
            logging.warning("恢复入口：读回校验不一致，保留共享块不释放")
            return False
        except Exception as e:
            logging.warning("恢复入口失败（保留共享块，hook 仍可被下次启动复用）: %r", e)
            return False

    def _cleanup(self, detach_target: bool = True):
        """关闭句柄；detach_target=True 时把目标函数入口恢复原字节。

        共享块故意不释放：恢复入口的瞬间可能有目标线程正在跳板里执行，
        立即 VirtualFreeEx 会让它访问已释放内存导致 Apple Music 崩溃。
        8KB 由目标进程退出时回收；正常退出后该块成为孤儿（不再复用），
        只有异常退出遗留的已挂接 hook（入口仍指向块）才会在下次启动被复用。
        """
        h, pid, blk, prefix = self._h, self._pid, self._blk, self._orig_prefix
        we = self._we_installed
        self._h = None
        self._pid = None
        self._blk = None
        self._data_va = None
        self._orig_prefix = None
        self._we_installed = False
        if not h:
            return
        try:
            if detach_target and we and prefix and pid and blk:
                # 重新算 target：CoreMedia base + 导出 RVA
                try:
                    mods = _module_bases(h)
                    cm_base = mods.get(MODULE_NAME)
                    if cm_base:
                        exp_rva = _find_export_rva(h, cm_base, EXPORT_NAME)
                        target = cm_base + exp_rva
                        if self._restore_entry(h, target, prefix):
                            logging.info("内部时钟：入口已恢复，共享块 0x%X 保留（进程退出时回收）", blk)
                    else:
                        logging.warning("内部时钟：找不到 CoreMedia 模块，入口未恢复（共享块保留）")
                except Exception as e:
                    logging.warning("内部时钟：恢复入口异常（共享块保留，hook 可复用）: %r", e)
        finally:
            try:
                k32.CloseHandle(h)
            except Exception:
                pass


def diag_lines(wait_s: float = 1.6):
    """--diag 用：尝试挂接片刻，返回诊断文本行列表。"""
    lines = []
    try:
        import capstone as _cs
        lines.append("capstone: OK %s" % getattr(_cs, "__version__", ""))
    except Exception as e:
        lines.append("capstone: ERROR %r" % (e,))
    lines.append("prologue_analyze_selftest: " + selftest_prologue())
    pid = find_process_pid(PROC_NAME)
    lines.append("internal_clock: %s pid=%s" % (PROC_NAME, pid))
    clk = InternalClock()
    try:
        clk.start()
        time.sleep(wait_s)
        lines.append("internal_clock state: " + clk.status_text())
        p = clk.get_position_ms()
        lines.append("internal_clock samples=%d pos=%s" % (clk.sample_count(), ("%.1fms" % p) if p is not None else "None"))
    except Exception as e:
        lines.append("internal_clock ERROR: %r" % (e,))
    finally:
        try:
            clk.stop()
        except Exception:
            pass
    return lines