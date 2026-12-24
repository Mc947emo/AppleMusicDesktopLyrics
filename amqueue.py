# -*- coding: utf-8 -*-
"""读取 Apple Music 播放队列的第一项（下一首歌的歌名 + 歌手）。

实现方式：Windows UI Automation
- 队列按钮 AutomationId: PlayQueueToggleButton（TogglePattern）
- 队列列表 AutomationId: PlayQueueListView（子项是 ListItem）
- 列表第一项就是「下一首」，每项内的 TextBlock 依次是：歌名 /「歌手 — 专辑」/ 时长

注意：
- Apple Music 被 ShowWindow(SW_HIDE) 隐藏后 UIA 树会整体消失，因此若窗口当前不可见，
  会临时用 SW_SHOWMINNOACTIVE 最小化显示、读完立刻重新隐藏（窗口不会弹到前台）。
- 若队列面板原本关闭，读取前自动打开，读完在 finally 里恢复关闭；原本开着则保持不动。
- WinUI 的 TogglePattern.Toggle() 会把 Apple Music 主窗口激活到前台，连当前游戏/桌面
  窗口的鼠标键盘焦点一起抢走。读取期间临时给主窗口加 WS_EX_NOACTIVATE 禁止激活，
  结束后恢复原扩展样式，并兜底把被抢走的前台焦点还给原窗口。
"""
import ctypes
import logging
import queue
import threading
import time

from PySide6.QtCore import QObject, Signal

import amwindow

UIA_TIMEOUT = 2.0
# 队列读取与歌词页开关都会操作 Apple Music 的 WinUI/UIA，串行执行避免同时 Toggle 两个面板
_UIA_OP_LOCK = threading.Lock()


def _create_uia():
    """在当前线程创建 IUIAutomation 对象，并返回 (uia, UIA 常量模块)。"""
    import comtypes.client

    try:
        from comtypes.gen import UIAutomationClient as UIA
    except Exception:
        comtypes.client.GetModule("UIAutomationCore.dll")
        from comtypes.gen import UIAutomationClient as UIA
    uia = comtypes.client.CreateObject(UIA.CUIAutomation, interface=UIA.IUIAutomation)
    return uia, UIA


def _first_value(v):
    try:
        return int(v)
    except Exception:
        try:
            return int(v.value)
        except Exception:
            return 0


def _parse_queue_item(uia, UIA, item):
    """从队列首项的 TextBlock 子元素提取歌名、歌手。"""
    texts = []
    try:
        cond = uia.CreatePropertyCondition(
            UIA.UIA_ControlTypePropertyId, UIA.UIA_TextControlTypeId
        )
        els = item.FindAll(UIA.TreeScope_Descendants, cond)
        for i in range(els.Length):
            try:
                s = (els.GetElement(i).CurrentName or "").strip()
            except Exception:
                s = ""
            if s:
                texts.append(s)
    except Exception:
        pass

    title = ""
    artist = ""
    if texts:
        title = texts[0]
        if len(texts) >= 2:
            second = texts[1]
            # 「周杰伦 — 十二新作」；没有专辑分隔符时整段就是歌手
            artist = second.split(" — ")[0].strip() or second.strip()
    else:
        # 兜底：整行 Name 形如「明明就 周杰伦 — 十二新作 4 分钟，20 秒钟」
        full = ""
        try:
            full = (item.CurrentName or "").strip()
        except Exception:
            pass
        head = full.split(" — ")[0].strip() if full else ""
        if head:
            parts = head.rsplit(" ", 1)
            if len(parts) == 2:
                title, artist = parts[0].strip(), parts[1].strip()
            else:
                title = head
    if not title:
        return {"ok": False, "error": "empty_queue_item"}
    return {"ok": True, "title": title, "artist": artist, "has_next": True}


def _read_next_song(uia, UIA, hwnd):
    """读取当前队列下一首；必须已确保窗口可见（正常或最小化）。"""
    root = None
    btn = None
    deadline = time.monotonic() + UIA_TIMEOUT
    cond_btn = uia.CreatePropertyCondition(
        UIA.UIA_AutomationIdPropertyId, "PlayQueueToggleButton"
    )
    while time.monotonic() < deadline:
        try:
            root = uia.ElementFromHandle(hwnd)
            btn = root.FindFirst(UIA.TreeScope_Descendants, cond_btn)
            if btn is not None:
                break
        except Exception:
            btn = None
        time.sleep(0.025)
    if btn is None:
        return {"ok": False, "error": "queue_button_not_found"}

    tp = None
    last_err = None
    for _ in range(6):
        try:
            unk = btn.GetCurrentPattern(UIA.UIA_TogglePatternId)
            tp = unk.QueryInterface(UIA.IUIAutomationTogglePattern)
            break
        except Exception as e:
            last_err = e
            tp = None
            # NULL COM / 元素失效：重新从窗口取根与按钮再试（窗口刚恢复可见时 UIA 树可能滞后）
            try:
                root = uia.ElementFromHandle(hwnd)
                btn = root.FindFirst(UIA.TreeScope_Descendants, cond_btn)
            except Exception:
                btn = None
            if btn is None:
                break
            time.sleep(0.05)
    if tp is None:
        return {"ok": False, "error": "toggle_pattern_unavailable: %r" % (last_err,)}

    on_state = getattr(UIA, "ToggleState_On", 1)
    was_open = _first_value(tp.CurrentToggleState) == on_state
    if not was_open:
        try:
            tp.Toggle()
        except Exception as e:
            return {"ok": False, "error": "toggle_open_failed: %r" % (e,)}

    try:
        cond_list = uia.CreatePropertyCondition(
            UIA.UIA_AutomationIdPropertyId, "PlayQueueListView"
        )
        lst = None
        deadline = time.monotonic() + UIA_TIMEOUT
        while time.monotonic() < deadline:
            try:
                lst = root.FindFirst(UIA.TreeScope_Descendants, cond_list)
            except Exception:
                lst = None
            if lst is not None:
                break
            time.sleep(0.02)
        if lst is None:
            return {"ok": False, "error": "queue_list_not_found"}

        items = None
        for _ in range(12):
            try:
                items = lst.FindAll(UIA.TreeScope_Children, uia.CreateTrueCondition())
            except Exception:
                items = None
            if items is not None and items.Length > 0:
                break
            time.sleep(0.025)
        if items is None:
            return {"ok": False, "error": "queue_children_failed"}
        if items.Length == 0:
            # 队列列表存在但没有下一首（当前是最后一首）
            return {"ok": True, "title": "", "artist": "", "has_next": False}

        list_item_type = getattr(UIA, "UIA_ListItemControlTypeId", 50007)
        for i in range(items.Length):
            try:
                el = items.GetElement(i)
                if _first_value(el.CurrentControlType) != int(list_item_type):
                    continue
            except Exception:
                continue
            return _parse_queue_item(uia, UIA, el)
        return {"ok": True, "title": "", "artist": "", "has_next": False}
    finally:
        if not was_open:
            try:
                tp.Toggle()
            except Exception as e:
                logging.warning("恢复队列面板状态失败: %r", e)


def read_next_song_once(uia_bundle=None):
    """读取一次下一首（串行锁保护，可与歌词页开关互斥）。"""
    with _UIA_OP_LOCK:
        return _read_next_song_once(uia_bundle)


def _read_next_song_once(uia_bundle=None):
    """读取一次下一首（可在任意已初始化 COM 的线程调用）。

    返回 dict：{"ok": True, "title": "...", "artist": "...", "has_next": True}
    列表为空（最后一首）时 has_next=False。
    """
    if uia_bundle is None:
        try:
            ctypes.windll.ole32.CoInitializeEx(None, 0x2)
        except Exception:
            pass
        uia_bundle = _create_uia()
    uia, UIA = uia_bundle
    hwnd = amwindow.find_main_window()
    if not hwnd:
        return {"ok": False, "error": "apple_music_window_not_found"}

    prev_fg = amwindow.get_foreground_window()
    am_pid = amwindow.get_window_pid(hwnd)
    # 必须在 ShowWindow / UIA Toggle 之前禁用激活：否则 Toggle 会把 Apple Music 抢到前台，
    # 用户正在玩的游戏（或任何当前窗口）就会丢失鼠标/键盘焦点。
    old_exstyle = amwindow.begin_no_activate(hwnd)
    was_hidden = not amwindow.is_window_visible(hwnd)
    revealed = None
    try:
        if was_hidden:
            revealed = amwindow.begin_temp_reveal(hwnd)
            if not revealed:
                return {"ok": False, "error": "temp_reveal_failed"}
            time.sleep(0.05)   # 等 WinUI 在最小化可见状态下恢复 UIA 树
        return _read_next_song(uia, UIA, hwnd)
    finally:
        # 读取刚结束时的前台快照：兜底恢复只认「读取期间变成 Apple Music、且现在仍是那个窗口」，
        # 用户在读取结束后才切走的窗口不会被误抢（比单纯按 PID 判断更窄）
        fg_after = amwindow.get_foreground_window()
        try:
            if revealed:
                amwindow.end_temp_reveal(revealed, hide=True)
        finally:
            amwindow.end_no_activate(hwnd, old_exstyle)
            cur = amwindow.get_foreground_window()
            if (prev_fg and cur != prev_fg and cur == fg_after
                    and amwindow.get_window_pid(cur) == am_pid
                    and amwindow.get_window_pid(prev_fg) != am_pid):
                if amwindow.restore_foreground(prev_fg, only_if_pid=am_pid):
                    logging.info("读取下一首后恢复原前台窗口 hwnd=%s", prev_fg)


def _finish_no_activate(prev_fg, am_pid, hwnd, old_exstyle, revealed, fg_after):
    """恢复临时显示/扩展样式，并兜底把被 Apple Music 抢走的前台焦点还回去。"""
    try:
        if revealed:
            amwindow.end_temp_reveal(revealed, hide=True)
    finally:
        amwindow.end_no_activate(hwnd, old_exstyle)
        cur = amwindow.get_foreground_window()
        if (prev_fg and cur != prev_fg and cur == fg_after
                and amwindow.get_window_pid(cur) == am_pid
                and amwindow.get_window_pid(prev_fg) != am_pid):
            if amwindow.restore_foreground(prev_fg, only_if_pid=am_pid):
                logging.info("UIA 操作后恢复原前台窗口 hwnd=%s", prev_fg)


def _toggle_lyrics_page(uia, UIA, hwnd):
    """找到 LyricsToggleButton，只有关闭时才打开；已打开绝不重复 Toggle。"""
    cond_btn = uia.CreatePropertyCondition(
        UIA.UIA_AutomationIdPropertyId, "LyricsToggleButton"
    )
    root = None
    btn = None
    deadline = time.monotonic() + UIA_TIMEOUT
    while time.monotonic() < deadline:
        try:
            root = uia.ElementFromHandle(hwnd)
            btn = root.FindFirst(UIA.TreeScope_Descendants, cond_btn)
            if btn is not None:
                break
        except Exception:
            btn = None
        time.sleep(0.025)
    if btn is None:
        return {"ok": False, "error": "lyrics_button_not_found"}

    tp = None
    last_err = None
    for _ in range(6):
        try:
            unk = btn.GetCurrentPattern(UIA.UIA_TogglePatternId)
            tp = unk.QueryInterface(UIA.IUIAutomationTogglePattern)
            break
        except Exception as e:
            last_err = e
            tp = None
            try:
                root = uia.ElementFromHandle(hwnd)
                btn = root.FindFirst(UIA.TreeScope_Descendants, cond_btn)
            except Exception:
                btn = None
            if btn is None:
                break
            time.sleep(0.05)
    if tp is None:
        return {"ok": False, "error": "lyrics_toggle_pattern_unavailable: %r" % (last_err,)}

    on_state = getattr(UIA, "ToggleState_On", 1)
    off_state = getattr(UIA, "ToggleState_Off", 0)
    state = _first_value(tp.CurrentToggleState)
    if state == on_state:
        return {"ok": True, "changed": False, "state": "on"}
    if state != off_state:
        # 状态未知时绝不操作，避免把已打开的歌词页关掉
        return {"ok": False, "error": "lyrics_state_unknown: %r" % (state,)}

    try:
        tp.Toggle()
    except Exception as e:
        return {"ok": False, "error": "lyrics_toggle_failed: %r" % (e,)}

    deadline = time.monotonic() + 1.0
    while time.monotonic() < deadline:
        try:
            if _first_value(tp.CurrentToggleState) == on_state:
                return {"ok": True, "changed": True, "state": "on"}
        except Exception:
            break
        time.sleep(0.03)
    # Toggle 已调用成功，但状态回读未刷新：按已打开返回，避免误报失败
    return {"ok": True, "changed": True, "state": "on", "verified": False}


def ensure_lyrics_page_open_once(uia_bundle=None):
    """打开 Apple Music 歌词页（只开不关，不抢焦点），供下一首预取后获取官方 TTML。

    复用 read_next_song_once 的 no-activate + 临时最小化显示实现；返回
    {"ok": True, "changed": bool, "state": "on"} 或 {"ok": False, "error": "..."}。
    """
    with _UIA_OP_LOCK:
        return _ensure_lyrics_page_open_once(uia_bundle)


def _ensure_lyrics_page_open_once(uia_bundle=None):
    if uia_bundle is None:
        try:
            ctypes.windll.ole32.CoInitializeEx(None, 0x2)
        except Exception:
            pass
        uia_bundle = _create_uia()
    uia, UIA = uia_bundle
    hwnd = amwindow.find_main_window()
    if not hwnd:
        return {"ok": False, "error": "apple_music_window_not_found"}

    prev_fg = amwindow.get_foreground_window()
    am_pid = amwindow.get_window_pid(hwnd)
    old_exstyle = amwindow.begin_no_activate(hwnd)
    was_hidden = not amwindow.is_window_visible(hwnd)
    revealed = None
    try:
        if was_hidden:
            revealed = amwindow.begin_temp_reveal(hwnd)
            if not revealed:
                return {"ok": False, "error": "temp_reveal_failed"}
            time.sleep(0.05)
        return _toggle_lyrics_page(uia, UIA, hwnd)
    finally:
        fg_after = amwindow.get_foreground_window()
        _finish_no_activate(prev_fg, am_pid, hwnd, old_exstyle, revealed, fg_after)


class LyricsPageService(QObject):
    """后台线程：串行执行「确保歌词页打开」，失败只记日志不影响歌词主流程。"""

    result = Signal(object)

    def __init__(self, parent=None):
        super().__init__(parent)
        self._event = threading.Event()
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name="lyrics-page", daemon=True)
        self._thread.start()

    def request(self) -> None:
        self._event.set()

    def stop(self) -> None:
        self._stop.set()
        self._event.set()
        try:
            self._thread.join(timeout=1.0)
        except Exception:
            pass

    def _run(self):
        try:
            ctypes.windll.ole32.CoInitializeEx(None, 0x2)
        except Exception:
            pass
        uia_bundle = None
        while not self._stop.is_set():
            if not self._event.wait(0.25):
                continue
            self._event.clear()
            if self._stop.is_set():
                break
            if uia_bundle is None:
                try:
                    uia_bundle = _create_uia()
                except Exception as e:
                    logging.warning("初始化歌词页 UI Automation 失败: %r", e)
                    self.result.emit({"ok": False, "error": "uia_init_failed: %r" % (e,)})
                    continue
            try:
                res = ensure_lyrics_page_open_once(uia_bundle)
            except Exception as e:
                logging.warning("自动打开歌词页异常: %r", e)
                res = {"ok": False, "error": repr(e)}
            self.result.emit(res)


def self_check():
    """诊断模式：验证 UIA 模块与 UIAutomation 对象是否可用（不改动窗口/队列）。"""
    try:
        bundle = _create_uia()
        return True, "UIAutomation ready (%s)" % (bundle[1].__name__,)
    except Exception as e:
        return False, repr(e)


class NextSongService(QObject):
    """后台线程服务：串行读取队列，避免并发 Toggle 队列面板。"""
    result = Signal(int, object)   # request_id, result dict

    def __init__(self, parent=None):
        super().__init__(parent)
        self._q: queue.Queue = queue.Queue()
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name="amqueue", daemon=True)
        self._thread.start()

    def request(self, req_id: int) -> None:
        # 只保留最新请求，避免旧请求积压
        while True:
            try:
                self._q.get_nowait()
            except queue.Empty:
                break
        self._q.put(int(req_id))

    def stop(self) -> None:
        self._stop.set()
        try:
            self._q.put_nowait(None)
        except Exception:
            pass
        try:
            self._thread.join(timeout=1.0)
        except Exception:
            pass

    def _run(self):
        try:
            ctypes.windll.ole32.CoInitializeEx(None, 0x2)
        except Exception:
            pass
        uia_bundle = None
        while not self._stop.is_set():
            try:
                req_id = self._q.get(timeout=0.25)
            except queue.Empty:
                continue
            if req_id is None:
                break
            # 合并排队中的更新请求
            while True:
                try:
                    newer = self._q.get_nowait()
                except queue.Empty:
                    break
                if newer is None:
                    self._stop.set()
                    break
                req_id = int(newer)
            if self._stop.is_set():
                break
            if uia_bundle is None:
                try:
                    uia_bundle = _create_uia()
                except Exception as e:
                    logging.warning("初始化 UI Automation 失败: %r", e)
                    self.result.emit(req_id, {"ok": False, "error": "uia_init_failed: %r" % (e,)})
                    continue
            t0 = time.monotonic()
            try:
                res = read_next_song_once(uia_bundle)
            except Exception as e:
                logging.warning("读取下一首异常: %r", e)
                res = {"ok": False, "error": repr(e)}
            if isinstance(res, dict):
                res["elapsed_ms"] = int((time.monotonic() - t0) * 1000)
            self.result.emit(req_id, res)