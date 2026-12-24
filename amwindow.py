# -*- coding: utf-8 -*-
"""Apple Music 主窗口的隐藏 / 恢复（隐藏后后台继续播放，任务栏不再占位）。

Apple Music 的顶层主窗口：class = WinUIDesktopWin32WindowClass，title = "Apple Music"。
隐藏用 ShowWindow(SW_HIDE)：窗口从任务栏和 Alt+Tab 消失，但进程与 AMPLibraryAgent 播放引擎继续跑。
恢复用 ShowWindow(SW_SHOW / SW_RESTORE) + SetForegroundWindow。
注意：用任务栏「关闭」是关进程（音乐会停），本模块只负责隐藏，不碰关闭。
"""
import ctypes
import logging
import threading
import time
from ctypes import wintypes

from amclock import find_process_pid

user32 = ctypes.WinDLL("user32", use_last_error=True)
_EnumProc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

SW_HIDE = 0
SW_SHOW = 5
SW_SHOWMINNOACTIVE = 7
SW_RESTORE = 9

# 读取队列时临时「最小化可见」的窗口集合：避免被自动取消隐藏逻辑误判为用户重新打开了 Apple Music
_temp_lock = threading.Lock()
_temp_revealed: set[int] = set()
_temp_counts: dict[int, int] = {}   # hwnd -> 临时显示引用计数（最后一个结束者才重新隐藏）
# WS_EX_NOACTIVATE 事务：引用计数 + 首个 owner 保存的原样式，防并发重入互相提前恢复
_na_lock = threading.RLock()
_na_state: dict[int, list] = {}     # hwnd -> [refcount, original_exstyle]

HWND_TOPMOST = -1
HWND_NOTOPMOST = -2
SWP_NOSIZE = 0x0001
SWP_NOMOVE = 0x0002
SWP_SHOWWINDOW = 0x0040

MAIN_CLASS = "WinUIDesktopWin32WindowClass"
MAIN_TITLE = "Apple Music"
MINI_TITLES = {"迷你播放程序", "迷你播放器", "Mini Player", "MiniPlayer"}
NON_APP_TITLES = {"", "WinUI Desktop"}

kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
kernel32.GetCurrentThreadId.restype = wintypes.DWORD
kernel32.K32EnumProcesses.argtypes = [ctypes.POINTER(wintypes.DWORD), wintypes.DWORD,
                                      ctypes.POINTER(wintypes.DWORD)]
kernel32.K32EnumProcesses.restype = wintypes.BOOL
kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
kernel32.OpenProcess.restype = wintypes.HANDLE
kernel32.QueryFullProcessImageNameW.argtypes = [wintypes.HANDLE, wintypes.DWORD,
                                                 wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD)]
kernel32.QueryFullProcessImageNameW.restype = wintypes.BOOL
kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
kernel32.CloseHandle.restype = wintypes.BOOL

PROCESS_QUERY_LIMITED_INFORMATION = 0x1000


def list_process_ids() -> set[int]:
    """快速返回当前所有进程 PID（EnumProcesses，单次约 0.1ms）。

    用于隐藏状态下监测「用户重新打开 Apple Music」：Apple Music 单实例机制在
    用户点击任务栏固定图标 / 开始菜单 / 快捷方式时会短暂启动第二个
    AppleMusic.exe（约 0.4 秒）做激活转发，但不会把已 SW_HIDE 的旧窗口显示出来。
    """
    try:
        buf = (wintypes.DWORD * 4096)()
        need = wintypes.DWORD(0)
        if not kernel32.K32EnumProcesses(buf, ctypes.sizeof(buf), ctypes.byref(need)):
            return set()
        n = min(need.value // ctypes.sizeof(wintypes.DWORD), len(buf))
        return {int(buf[i]) for i in range(n) if buf[i]}
    except Exception:
        return set()


def process_image_name(pid: int) -> str:
    """返回进程完整 exe 路径；打不开/已退出返回空串。"""
    h = None
    try:
        h = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
        if not h:
            return ""
        b = ctypes.create_unicode_buffer(1024)
        sz = wintypes.DWORD(len(b))
        if kernel32.QueryFullProcessImageNameW(h, 0, b, ctypes.byref(sz)):
            return b.value
    except Exception:
        pass
    finally:
        try:
            if h:
                kernel32.CloseHandle(h)
        except Exception:
            pass
    return ""


def is_applemusic_process(pid: int) -> bool:
    name = process_image_name(pid).replace("/", "\\").rsplit("\\", 1)[-1].lower()
    return name == "applemusic.exe"

user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
user32.ShowWindow.restype = wintypes.BOOL
user32.SetForegroundWindow.argtypes = [wintypes.HWND]
user32.SetForegroundWindow.restype = wintypes.BOOL
user32.GetForegroundWindow.argtypes = []
user32.GetForegroundWindow.restype = wintypes.HWND
user32.BringWindowToTop.argtypes = [wintypes.HWND]
user32.BringWindowToTop.restype = wintypes.BOOL
user32.SetWindowPos.argtypes = [wintypes.HWND, wintypes.HWND, ctypes.c_int, ctypes.c_int,
                                ctypes.c_int, ctypes.c_int, wintypes.UINT]
user32.SetWindowPos.restype = wintypes.BOOL
user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
user32.GetWindowThreadProcessId.restype = wintypes.DWORD
user32.AttachThreadInput.argtypes = [wintypes.DWORD, wintypes.DWORD, wintypes.BOOL]
user32.AttachThreadInput.restype = wintypes.BOOL
user32.GetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int]
user32.GetWindowLongW.restype = ctypes.c_long
user32.SetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int, ctypes.c_long]
user32.SetWindowLongW.restype = ctypes.c_long

GWL_EXSTYLE = -20
WS_EX_NOACTIVATE = 0x08000000


def _signed32(v: int) -> int:
    v = int(v) & 0xFFFFFFFF
    return v - 0x100000000 if v >= 0x80000000 else v


def get_window_pid(hwnd) -> int:
    if not hwnd:
        return 0
    p = wintypes.DWORD(0)
    try:
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(p))
    except Exception:
        return 0
    return int(p.value)


def begin_no_activate(hwnd):
    """读取队列前临时加 WS_EX_NOACTIVATE，防止 UIA Toggle 把 Apple Music 抢到前台。

    引用计数：首个调用者保存原样式并设置标志位，最后一个结束者才恢复。
    返回原 GWL_EXSTYLE（兼容旧调用签名）；失败返回 None。
    """
    if not hwnd:
        return None
    hwnd = int(hwnd)
    with _na_lock:
        try:
            st = _na_state.get(hwnd)
            if st:
                st[0] += 1
                return st[1]
            old = int(user32.GetWindowLongW(hwnd, GWL_EXSTYLE)) & 0xFFFFFFFF
            new = old | WS_EX_NOACTIVATE
            user32.SetWindowLongW(hwnd, GWL_EXSTYLE, _signed32(new))
            _na_state[hwnd] = [1, old]
            return old
        except Exception as e:
            logging.warning("临时设置 WS_EX_NOACTIVATE 失败: %r", e)
            return None


def end_no_activate(hwnd, old_style=None) -> None:
    if not hwnd:
        return
    hwnd = int(hwnd)
    with _na_lock:
        st = _na_state.get(hwnd)
        if not st:
            return
        st[0] -= 1
        if st[0] > 0:
            return
        orig = st[1]
        del _na_state[hwnd]
        try:
            # 只清我们设置的位：读回当前样式，原样式没有 NOACTIVATE 才清掉
            cur = int(user32.GetWindowLongW(hwnd, GWL_EXSTYLE)) & 0xFFFFFFFF
            if not (orig & WS_EX_NOACTIVATE):
                cur &= ~WS_EX_NOACTIVATE
            user32.SetWindowLongW(hwnd, GWL_EXSTYLE, _signed32(cur))
        except Exception as e:
            logging.warning("恢复 GWL_EXSTYLE 失败: %r", e)


def get_foreground_window() -> int:
    try:
        return int(user32.GetForegroundWindow() or 0)
    except Exception:
        return 0


def force_foreground(hwnd) -> bool:
    """后台进程尝试把 hwnd 恢复为前台窗口（读取队列后的兜底，会 BringWindowToTop 置顶）。"""
    if not hwnd or not user32.IsWindow(hwnd):
        return False
    try:
        if user32.GetForegroundWindow() == hwnd:
            return True
        cur = user32.GetForegroundWindow()
        cur_tid = kernel32.GetCurrentThreadId()
        fg_tid = user32.GetWindowThreadProcessId(cur, None) if cur else 0
        tgt_tid = user32.GetWindowThreadProcessId(hwnd, None)
        att1 = bool(fg_tid and fg_tid != cur_tid and
                    user32.AttachThreadInput(cur_tid, fg_tid, True))
        att2 = bool(tgt_tid and tgt_tid != cur_tid and tgt_tid != fg_tid and
                    user32.AttachThreadInput(cur_tid, tgt_tid, True))
        try:
            user32.BringWindowToTop(hwnd)
            user32.SetForegroundWindow(hwnd)
        finally:
            if att2:
                user32.AttachThreadInput(cur_tid, tgt_tid, False)
            if att1:
                user32.AttachThreadInput(cur_tid, fg_tid, False)
        return user32.GetForegroundWindow() == hwnd
    except Exception as e:
        logging.warning("恢复原前台窗口失败: %r", e)
        return False


def restore_foreground(prev_hwnd, only_if_pid: int | None = None) -> bool:
    """兜底：若当前前台被 Apple Music 抢走，且原前台窗口仍可见，就把焦点还回去。"""
    if not prev_hwnd or prev_hwnd == user32.GetForegroundWindow():
        return False
    if not user32.IsWindow(prev_hwnd) or not user32.IsWindowVisible(prev_hwnd):
        return False
    cur = user32.GetForegroundWindow()
    if only_if_pid is not None and get_window_pid(cur) != int(only_if_pid):
        return False
    return force_foreground(prev_hwnd)


def list_app_windows(pid: int | None = None) -> list[dict]:
    """列出 Apple Music 的全部应用顶层窗口（主窗口 + 迷你播放程序）。

    同一进程里主窗口和迷你播放器都是 WinUIDesktopWin32WindowClass；隐藏/恢复必须
    逐个窗口处理，否则只会隐藏其中一个。名称为 WinUI Desktop 的隐藏辅助窗口排除。
    """
    if pid is None:
        pid = find_process_pid("AppleMusic.exe")
    if not pid:
        return []
    out = []

    def _cb(hwnd, _lp):
        try:
            p = wintypes.DWORD(0)
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(p))
            if p.value != pid:
                return True
            cls = ctypes.create_unicode_buffer(128)
            title = ctypes.create_unicode_buffer(256)
            user32.GetClassNameW(hwnd, cls, 128)
            user32.GetWindowTextW(hwnd, title, 256)
            if cls.value != MAIN_CLASS or title.value in NON_APP_TITLES:
                return True
            r = wintypes.RECT()
            user32.GetWindowRect(hwnd, ctypes.byref(r))
            area = max(0, r.right - r.left) * max(0, r.bottom - r.top)
            out.append({
                "hwnd": int(hwnd),
                "title": title.value,
                "visible": bool(user32.IsWindowVisible(hwnd)),
                "minimized": bool(user32.IsIconic(hwnd)),
                "area": area,
            })
        except Exception:
            pass
        return True

    try:
        user32.EnumWindows(_EnumProc(_cb), 0)
    except Exception:
        return []
    return out


def find_main_window(pid: int | None = None):
    """返回 Apple Music 主窗口 HWND（隐藏/最小化状态也能找到）；未运行返回 None。

    不能按窗口面积挑：主窗口最小化/隐藏时面积为 0 或图标尺寸，而「迷你播放程序」
    反而更大。优先精确匹配 title="Apple Music"，再排除迷你播放器标题。
    """
    wins = list_app_windows(pid)
    if not wins:
        return None
    exact = [w for w in wins if w["title"] == MAIN_TITLE]
    if exact:
        return max(exact, key=lambda w: w["area"])["hwnd"]
    non_mini = [w for w in wins if w["title"] not in MINI_TITLES and "迷你" not in w["title"]
               and "mini" not in w["title"].lower()]
    if non_mini:
        return max(non_mini, key=lambda w: w["area"])["hwnd"]
    return max(wins, key=lambda w: w["area"])["hwnd"]


def find_mini_window(pid: int | None = None):
    """返回迷你播放程序窗口 HWND；未打开返回 None。"""
    for w in list_app_windows(pid):
        t = w["title"]
        if t in MINI_TITLES or "迷你" in t or "mini" in t.lower():
            return w["hwnd"]
    return None


def is_window_visible(hwnd) -> bool:
    return bool(hwnd and user32.IsWindowVisible(hwnd))


def is_minimized(hwnd) -> bool:
    return bool(hwnd and user32.IsIconic(hwnd))


def any_window_visible_excluding_temp(pid: int | None = None) -> bool:
    """是否有 Apple Music 应用窗口可见（排除读队列时的临时最小化显示）。"""
    for w in list_app_windows(pid):
        if w["visible"] and not is_temp_revealed(w["hwnd"]):
            return True
    return False


def hide_app_windows(hwnd=None) -> bool:
    """隐藏 Apple Music 的全部应用窗口（主窗口 + 迷你播放程序）。"""
    wins = list_app_windows()
    targets = [w["hwnd"] for w in wins]
    if hwnd and int(hwnd) not in targets and user32.IsWindow(hwnd):
        targets.append(int(hwnd))
    if not targets:
        return False
    for h in targets:
        if is_window_visible(h):
            user32.ShowWindow(h, SW_HIDE)
    # WinUI 有时需要第二次 SW_HIDE 才真正生效
    for h in targets:
        if is_window_visible(h):
            time.sleep(0.02)
            user32.ShowWindow(h, SW_HIDE)
    return not any(is_window_visible(h) for h in targets)


def hide_main_window(hwnd=None) -> bool:
    """兼容旧调用：隐藏 Apple Music 所有应用窗口。"""
    return hide_app_windows(hwnd)


def begin_temp_reveal(hwnd=None):
    """隐藏状态下读取 UIA 前，临时把窗口以「最小化、不激活」显示出来。

    SW_HIDE 后 WinUI 的 UIA 树会整体消失；最小化状态 UIA 可用，窗口本身不会弹到前台。
    引用计数：只有首个调用者真正显示窗口，最后一个结束者才重新隐藏。
    """
    hwnd = hwnd or find_main_window()
    if not hwnd:
        return None
    hwnd = int(hwnd)
    with _temp_lock:
        cnt = _temp_counts.get(hwnd, 0)
        _temp_counts[hwnd] = cnt + 1
        _temp_revealed.add(hwnd)
        first = cnt == 0
    if not first:
        return hwnd
    try:
        user32.ShowWindow(hwnd, SW_SHOWMINNOACTIVE)
        for _ in range(20):
            if is_window_visible(hwnd):
                break
            time.sleep(0.015)
    except Exception:
        with _temp_lock:
            n = _temp_counts.get(hwnd, 1) - 1
            if n <= 0:
                _temp_counts.pop(hwnd, None)
                _temp_revealed.discard(hwnd)
            else:
                _temp_counts[hwnd] = n
        raise
    return hwnd


def end_temp_reveal(hwnd=None, hide: bool = True) -> None:
    """结束临时最小化读取：最后一个结束者按原状态重新隐藏，并清除临时显示标记。"""
    hwnd = hwnd or find_main_window()
    if not hwnd:
        return
    hwnd = int(hwnd)
    with _temp_lock:
        cnt = _temp_counts.get(hwnd, 0)
        if cnt <= 0:
            _temp_revealed.discard(hwnd)
            return
        if cnt > 1:
            _temp_counts[hwnd] = cnt - 1
            return
        _temp_counts.pop(hwnd, None)
    try:
        if hide:
            user32.ShowWindow(hwnd, SW_HIDE)
            if is_window_visible(hwnd):
                time.sleep(0.02)
                user32.ShowWindow(hwnd, SW_HIDE)
    finally:
        with _temp_lock:
            if hide and is_window_visible(hwnd):
                # 重新隐藏失败：保留标记，避免轮询把「其实还可见」误判为用户重新打开
                logging.warning("临时显示后重新隐藏 Apple Music 失败，保留临时标记 0x%X", hwnd)
            else:
                _temp_revealed.discard(hwnd)


def is_temp_revealed(hwnd=None) -> bool:
    if not hwnd:
        return bool(_temp_revealed)
    with _temp_lock:
        return int(hwnd) in _temp_revealed


def _bring_to_front(hwnd) -> bool:
    """把窗口提到最前并抢到前台；只做一次性置顶，不长期占用 topmost。"""
    try:
        user32.SetWindowPos(hwnd, HWND_TOPMOST, 0, 0, 0, 0,
                            SWP_NOMOVE | SWP_NOSIZE | SWP_SHOWWINDOW)
        user32.SetWindowPos(hwnd, HWND_NOTOPMOST, 0, 0, 0, 0,
                            SWP_NOMOVE | SWP_NOSIZE | SWP_SHOWWINDOW)
        user32.BringWindowToTop(hwnd)
        user32.SetForegroundWindow(hwnd)
        if user32.GetForegroundWindow() == hwnd:
            return True
        # 某些情况下系统会拦 SetForegroundWindow：临时附加前台线程输入队列再抢一次
        fg = user32.GetForegroundWindow()
        cur_tid = kernel32.GetCurrentThreadId()
        fg_tid = user32.GetWindowThreadProcessId(fg, None) if fg else 0
        tgt_tid = user32.GetWindowThreadProcessId(hwnd, None)
        att1 = bool(fg_tid and fg_tid != cur_tid and
                    user32.AttachThreadInput(cur_tid, fg_tid, True))
        att2 = bool(tgt_tid and tgt_tid != cur_tid and tgt_tid != fg_tid and
                    user32.AttachThreadInput(cur_tid, tgt_tid, True))
        try:
            user32.BringWindowToTop(hwnd)
            user32.SetForegroundWindow(hwnd)
        finally:
            if att2:
                user32.AttachThreadInput(cur_tid, tgt_tid, False)
            if att1:
                user32.AttachThreadInput(cur_tid, fg_tid, False)
        return user32.GetForegroundWindow() == hwnd
    except Exception as e:
        logging.warning("前置 Apple Music 窗口失败: %r", e)
        return False


def show_main_window(hwnd=None) -> bool:
    hwnd = hwnd or find_main_window()
    if not hwnd:
        return False
    if is_minimized(hwnd):
        user32.ShowWindow(hwnd, SW_RESTORE)
    else:
        user32.ShowWindow(hwnd, SW_SHOW)
    _bring_to_front(hwnd)
    return is_window_visible(hwnd)