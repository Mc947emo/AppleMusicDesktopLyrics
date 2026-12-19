# -*- coding: utf-8 -*-
"""Apple Music 主窗口的隐藏 / 恢复（隐藏后后台继续播放，任务栏不再占位）。

Apple Music 的顶层主窗口：class = WinUIDesktopWin32WindowClass，title = "Apple Music"。
隐藏用 ShowWindow(SW_HIDE)：窗口从任务栏和 Alt+Tab 消失，但进程与 AMPLibraryAgent 播放引擎继续跑。
恢复用 ShowWindow(SW_SHOW / SW_RESTORE) + SetForegroundWindow。
注意：用任务栏「关闭」是关进程（音乐会停），本模块只负责隐藏，不碰关闭。
"""
import ctypes
import logging
from ctypes import wintypes

from amclock import find_process_pid

user32 = ctypes.WinDLL("user32", use_last_error=True)
_EnumProc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

SW_HIDE = 0
SW_SHOW = 5
SW_RESTORE = 9

MAIN_CLASS = "WinUIDesktopWin32WindowClass"
MAIN_TITLE = "Apple Music"


def find_main_window(pid: int | None = None):
    """返回 Apple Music 主窗口 HWND（隐藏/最小化状态也能找到）；未运行返回 None。"""
    if pid is None:
        pid = find_process_pid("AppleMusic.exe")
    if not pid:
        return None
    best = [None, 0]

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
            if cls.value != MAIN_CLASS and title.value != MAIN_TITLE:
                return True
            if title.value == "WinUI Desktop":
                return True
            r = wintypes.RECT()
            user32.GetWindowRect(hwnd, ctypes.byref(r))
            area = max(0, r.right - r.left) * max(0, r.bottom - r.top)
            if area > best[1]:
                best[0], best[1] = int(hwnd), area
        except Exception:
            pass
        return True

    try:
        user32.EnumWindows(_EnumProc(_cb), 0)
    except Exception:
        return None
    return best[0]


def is_window_visible(hwnd) -> bool:
    return bool(hwnd and user32.IsWindowVisible(hwnd))


def is_minimized(hwnd) -> bool:
    return bool(hwnd and user32.IsIconic(hwnd))


def hide_main_window(hwnd=None) -> bool:
    hwnd = hwnd or find_main_window()
    if not hwnd:
        return False
    user32.ShowWindow(hwnd, SW_HIDE)
    return not is_window_visible(hwnd)


def show_main_window(hwnd=None) -> bool:
    hwnd = hwnd or find_main_window()
    if not hwnd:
        return False
    if is_minimized(hwnd):
        user32.ShowWindow(hwnd, SW_RESTORE)
    else:
        user32.ShowWindow(hwnd, SW_SHOW)
    try:
        user32.SetForegroundWindow(hwnd)
    except Exception:
        pass
    return is_window_visible(hwnd)