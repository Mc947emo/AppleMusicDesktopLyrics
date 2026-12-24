# -*- coding: utf-8 -*-
"""Apple Music 应用音量读写（Windows Core Audio 音频会话 ISimpleAudioVolume）。

只调节 Apple Music 进程（AMPLibraryAgent.exe / AppleMusic.exe）的音频会话音量，
不触碰 Windows 系统主音量，也不影响其他应用。相当于系统音量合成器里 Apple Music 的滑块。

注意：Apple Music 界面里的原生音量滑块（VolumeSlider）是另一套软件增益，本模块不会
同步它的显示数值；实际听感和 Apple Music 的相对音量比例会被正确控制。
"""
import ctypes
import logging
import threading
import uuid
from ctypes import wintypes, POINTER, c_void_p, c_float, byref, Structure

_ole32 = ctypes.WinDLL("ole32", use_last_error=True)

CLSID_MMDeviceEnumerator = "{BCDE0395-E52F-467C-8E3D-C4579291692E}"
IID_IMMDeviceEnumerator = "{A95664D2-9614-4F35-A746-DE8DB63617E6}"
IID_IAudioSessionManager2 = "{77AA99A0-1BD6-484F-8BC7-2C654C9A9B6F}"
IID_IAudioSessionControl2 = "{BFB7FF88-7239-4FC9-8FA2-07C950BE9C6D}"
IID_ISimpleAudioVolume = "{87CE5498-68D6-44E5-9215-6DA47EF883D8}"

_CLSCTX_ALL = 0x17
_E_RENDER = 0
_E_CONSOLE = 0
_APP_IMAGE_NAMES = {"applemusic.exe", "amplibraryagent.exe"}

_lock = threading.Lock()
_com_init = False


class _GUID(Structure):
    _fields_ = [
        ("Data1", wintypes.DWORD),
        ("Data2", wintypes.WORD),
        ("Data3", wintypes.WORD),
        ("Data4", wintypes.BYTE * 8),
    ]

    def __init__(self, text: str):
        u = uuid.UUID(text)
        super().__init__(u.time_low, u.time_mid, u.time_hi_version,
                         (wintypes.BYTE * 8)(*u.bytes[8:]))


def _ensure_com():
    global _com_init
    if _com_init:
        return
    try:
        _ole32.CoInitializeEx(None, 0x2)   # COINIT_APARTMENTTHREADED；已初始化会返回 S_FALSE/RPC_E_CHANGED_MODE
        _com_init = True
    except Exception:
        pass


def _vcall(obj, idx, restype, argtypes, *args):
    vt = ctypes.cast(obj, POINTER(POINTER(c_void_p)))[0]
    fn = ctypes.WINFUNCTYPE(restype, c_void_p, *argtypes)(vt[idx])
    return fn(obj, *args)


def _release(obj):
    if not obj:
        return
    try:
        _vcall(obj, 2, wintypes.ULONG, [])
    except Exception:
        pass


def _qi(obj, iid: str):
    out = c_void_p()
    try:
        hr = _vcall(obj, 0, ctypes.c_long, [POINTER(_GUID), POINTER(c_void_p)],
                    byref(_GUID(iid)), byref(out))
    except Exception:
        return None
    return out if hr == 0 and out.value else None


def _image_name(pid: int) -> str:
    try:
        import amwindow
        return amwindow.process_image_name(pid).replace("/", "\\").rsplit("\\", 1)[-1].lower()
    except Exception:
        return ""


def _open_session_manager():
    """返回 IAudioSessionManager2 指针；失败返回 None。"""
    _ensure_com()
    ole = _ole32
    ole.CoCreateInstance.argtypes = [POINTER(_GUID), c_void_p, wintypes.DWORD,
                                     POINTER(_GUID), POINTER(c_void_p)]
    ole.CoCreateInstance.restype = ctypes.c_long
    enum = c_void_p()
    hr = ole.CoCreateInstance(byref(_GUID(CLSID_MMDeviceEnumerator)), None,
                              _CLSCTX_ALL, byref(_GUID(IID_IMMDeviceEnumerator)),
                              byref(enum))
    if hr != 0 or not enum.value:
        return None
    device = c_void_p()
    hr = _vcall(enum, 4, ctypes.c_long,
                [ctypes.c_int, ctypes.c_int, POINTER(c_void_p)],
                _E_RENDER, _E_CONSOLE, byref(device))
    _release(enum)
    if hr != 0 or not device.value:
        return None
    mgr = c_void_p()
    hr = _vcall(device, 3, ctypes.c_long,
                [POINTER(_GUID), wintypes.DWORD, c_void_p, POINTER(c_void_p)],
                byref(_GUID(IID_IAudioSessionManager2)), _CLSCTX_ALL, None, byref(mgr))
    _release(device)
    if hr != 0 or not mgr.value:
        return None
    return mgr


def _apple_sessions():
    """返回属于 Apple Music 进程的 ISimpleAudioVolume 指针列表（调用方负责 release）。"""
    mgr = _open_session_manager()
    if not mgr:
        return []
    sen = c_void_p()
    out = []
    try:
        hr = _vcall(mgr, 5, ctypes.c_long, [POINTER(c_void_p)], byref(sen))
        if hr != 0 or not sen.value:
            return []
        cnt = ctypes.c_int(0)
        hr = _vcall(sen, 3, ctypes.c_long, [POINTER(ctypes.c_int)], byref(cnt))
        if hr != 0:
            return []
        for i in range(max(0, cnt.value)):
            ctl = c_void_p()
            hr = _vcall(sen, 4, ctypes.c_long, [ctypes.c_int, POINTER(c_void_p)], i, byref(ctl))
            if hr != 0 or not ctl.value:
                continue
            ctl2 = _qi(ctl, IID_IAudioSessionControl2)
            pid = wintypes.DWORD(0)
            if ctl2:
                _vcall(ctl2, 14, ctypes.c_long, [POINTER(wintypes.DWORD)], byref(pid))
                _release(ctl2)
            if pid.value and _image_name(int(pid.value)) in _APP_IMAGE_NAMES:
                sav = _qi(ctl, IID_ISimpleAudioVolume)
                if sav:
                    out.append(sav)
            _release(ctl)
        return out
    except Exception as e:
        logging.debug("枚举 Apple Music 音频会话失败: %r", e)
        return out
    finally:
        _release(sen)
        _release(mgr)


def _read_one(sav):
    level = c_float(0.0)
    hr = _vcall(sav, 4, ctypes.c_long, [POINTER(c_float)], byref(level))
    if hr != 0:
        return None, False
    mute = wintypes.BOOL(0)
    hr = _vcall(sav, 6, ctypes.c_long, [POINTER(wintypes.BOOL)], byref(mute))
    return max(0.0, min(1.0, level.value)), bool(mute.value) if hr == 0 else False


def get_app_state():
    """返回 Apple Music 应用音量 (0-100, 是否静音)；无音频会话或失败返回 (None, False)。"""
    with _lock:
        sessions = _apple_sessions()
        if not sessions:
            return None, False
        try:
            lvl, muted = _read_one(sessions[0])
            if lvl is None:
                return None, False
            return int(round(lvl * 100.0)), muted
        finally:
            for s in sessions:
                _release(s)


def set_app_volume(level: int, unmute: bool = True):
    """设置 Apple Music 应用音量（0-100）；返回 (应用后音量, 静音) 或 (None, False)。"""
    pct = max(0, min(100, int(round(level))))
    with _lock:
        sessions = _apple_sessions()
        if not sessions:
            return None, False
        try:
            for sav in sessions:
                hr = _vcall(sav, 3, ctypes.c_long, [c_float, c_void_p], c_float(pct / 100.0), None)
                if hr != 0:
                    continue
                if unmute and pct > 0:
                    _vcall(sav, 5, ctypes.c_long, [wintypes.BOOL, c_void_p], wintypes.BOOL(0), None)
            lvl, muted = _read_one(sessions[0])
            if lvl is None:
                return None, False
            return int(round(lvl * 100.0)), muted
        finally:
            for s in sessions:
                _release(s)


def toggle_app_mute():
    """切换 Apple Music 应用静音；返回切换后的静音状态（失败返回 None）。"""
    with _lock:
        sessions = _apple_sessions()
        if not sessions:
            return None
        try:
            _, muted = _read_one(sessions[0])
            want_mute = not muted
            for sav in sessions:
                _vcall(sav, 5, ctypes.c_long, [wintypes.BOOL, c_void_p], wintypes.BOOL(want_mute), None)
            return want_mute
        finally:
            for s in sessions:
                _release(s)