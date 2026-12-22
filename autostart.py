# -*- coding: utf-8 -*-
"""开机自启：读写 HKCU\\Software\\Microsoft\\Windows\\CurrentVersion\\Run。"""
import logging
import os
import sys
import winreg

RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
VALUE_NAME = "AppleMusicDesktopLyrics"


def _command() -> str:
    if getattr(sys, "frozen", False):
        return f'"{sys.executable}"'
    script = os.path.join(os.path.dirname(os.path.abspath(__file__)), "main.py")
    return f'"{sys.executable}" "{script}"'


def is_enabled() -> bool:
    """已启用且 Run 里的命令仍指向当前 exe/脚本才算 True（exe 被移动后旧值视为未启用）。"""
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_READ) as k:
            val, _ = winreg.QueryValueEx(k, VALUE_NAME)
            return str(val).strip().lower() == _command().strip().lower()
    except FileNotFoundError:
        return False
    except Exception:
        return False


def set_enabled(on: bool) -> bool:
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE) as k:
            if on:
                winreg.SetValueEx(k, VALUE_NAME, 0, winreg.REG_SZ, _command())
            else:
                try:
                    winreg.DeleteValue(k, VALUE_NAME)
                except FileNotFoundError:
                    pass
        logging.info("开机自启 -> %s (%s)", "开" if on else "关", _command())
        return True
    except Exception as e:
        logging.warning("设置开机自启失败: %r", e)
        return False