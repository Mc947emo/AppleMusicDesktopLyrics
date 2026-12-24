# -*- coding: utf-8 -*-
"""Windows 系统主音量读写（Core Audio IAudioEndpointVolume，无第三方依赖）。

供歌词悬停控制条的音量按钮使用：滑块/滚轮调用 set_volume()，打开面板时 get_state()。
每次调用都重新取默认播放设备，耳机拔插/切换输出设备后仍能控制当前设备。
"""
import ctypes
import logging
import threading
import uuid
from ctypes import wintypes, POINTER, c_void_p, c_float, byref, Structure

_ole32 = ctypes.WinDLL("ole32", use_last_error=True)

CLSID_MMDeviceEnumerator = "{BCDE0395-E52F-467C-8E3D-C4579291692E}"
IID_IMMDeviceEnumerator = "{A95664D2-9614-4F35-A746-DE8DB63617E6}"
IID_IAudioEndpointVolume = "{5CDF2C82-841E-4546-9722-0CF74078229A}"

_CLSCTX_ALL = 0x17
_E_RENDER = 0
_E_CONSOLE = 0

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
        hr = _ole32.CoInitializeEx(None, 0x2)   # COINIT_APARTMENTTHREADED；已初始化会返回 S_FALSE/RPC_E_CHANGED_MODE
        _com_init = True
    except Exception:
        pass


def _vcall(obj, idx, restype, argtypes, *args):
    vt = ctypes.cast(obj, POINTER(POINTER(c_void_p)))[0]
    fn = ctypes.WINFUNCTYPE(restype, c_void_p, *argtypes)(vt[idx])
    return fn(obj, *args)


def _open_endpoint():
    """返回 IAudioEndpointVolume 指针；失败返回 None。"""
    _ensure_com()
    ole = _ole32
    ole.CoCreateInstance.argtypes = [POINTER(_GUID), c_void_p, wintypes.DWORD,
                                     POINTER(_GUID), POINTER(c_void_p)]
    ole.CoCreateInstance.restype = ctypes.c_long
    enumenator = c_void_p()
    hr = ole.CoCreateInstance(byref(_GUID(CLSID_MMDeviceEnumerator)), None,
                              _CLSCTX_ALL, byref(_GUID(IID_IMMDeviceEnumerator)),
                              byref(enumenator))
    if hr != 0 or not enumenator.value:
        return None
    device = c_void_p()
    hr = _vcall(enumenator, 4, ctypes.c_long,
                [ctypes.c_int, ctypes.c_int, POINTER(c_void_p)],
                _E_RENDER, _E_CONSOLE, byref(device))
    if hr != 0 or not device.value:
        return None
    vol = c_void_p()
    hr = _vcall(device, 3, ctypes.c_long,
                [POINTER(_GUID), wintypes.DWORD, c_void_p, POINTER(c_void_p)],
                byref(_GUID(IID_IAudioEndpointVolume)), _CLSCTX_ALL, None, byref(vol))
    if hr != 0 or not vol.value:
        return None
    return vol


def get_state():
    """返回 (音量 0-100, 是否静音)；失败返回 (None, False)。"""
    with _lock:
        try:
            vol = _open_endpoint()
            if not vol:
                return None, False
            level = c_float(0.0)
            hr = _vcall(vol, 9, ctypes.c_long, [POINTER(c_float)], byref(level))
            if hr != 0:
                return None, False
            mute = wintypes.BOOL(0)
            hr = _vcall(vol, 15, ctypes.c_long, [POINTER(wintypes.BOOL)], byref(mute))
            muted = bool(mute.value) if hr == 0 else False
            return int(round(max(0.0, min(1.0, level.value)) * 100.0)), muted
        except Exception as e:
            logging.debug("读取系统音量失败: %r", e)
            return None, False


def set_volume(level: int, unmute: bool = True):
    """设置系统主音量（0-100）；返回实际设置后的 (音量, 静音) 或 (None, False)。"""
    pct = max(0, min(100, int(round(level))))
    with _lock:
        try:
            vol = _open_endpoint()
            if not vol:
                return None, False
            hr = _vcall(vol, 7, ctypes.c_long, [c_float, c_void_p], c_float(pct / 100.0), None)
            if hr != 0:
                return None, False
            if unmute and pct > 0:
                _vcall(vol, 14, ctypes.c_long, [wintypes.BOOL, c_void_p], wintypes.BOOL(0), None)
            mute = wintypes.BOOL(0)
            hr = _vcall(vol, 15, ctypes.c_long, [POINTER(wintypes.BOOL)], byref(mute))
            return pct, bool(mute.value) if hr == 0 else False
        except Exception as e:
            logging.debug("设置系统音量失败: %r", e)
            return None, False


def toggle_mute():
    """切换静音；返回切换后的静音状态（失败返回 None）。"""
    with _lock:
        try:
            vol = _open_endpoint()
            if not vol:
                return None
            mute = wintypes.BOOL(0)
            hr = _vcall(vol, 15, ctypes.c_long, [POINTER(wintypes.BOOL)], byref(mute))
            if hr != 0:
                return None
            new_mute = wintypes.BOOL(0 if mute.value else 1)
            hr = _vcall(vol, 14, ctypes.c_long, [wintypes.BOOL, c_void_p], new_mute, None)
            if hr != 0:
                return None
            return bool(new_mute.value)
        except Exception as e:
            logging.debug("切换静音失败: %r", e)
            return None