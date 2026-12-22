# -*- coding: utf-8 -*-
"""通过 Windows SMTC（系统媒体传输控件）读取 Apple Music 的播放状态。

Apple Music（Windows 版）会把正在播放的歌名 / 歌手 / 进度 / 播放状态
注册到系统 SMTC，这里只读它，不改 Apple Music 本身。

时间轴平滑：
  Apple Music 写进 SMTC 的 position 是整秒（向下取整），大约每 1.03 秒刷新一次；
  直接拿「position + 流逝时间」会得到 0~1 秒的锯齿误差（歌词时而超前、时而落后）。
  _ClockEstimator 的做法：新样本若明显跑到我们外推值前面（或明显后退 = 拖动），
  才把它当新锚点；否则继续用单调钟从旧锚点外推。稳定后误差收敛到几十毫秒。
"""
import asyncio
import datetime
import logging
import queue
import threading
import time

from PySide6.QtCore import QThread, Signal

_STATUS = {0: "closed", 1: "opened", 2: "changing", 3: "stopped", 4: "playing", 5: "paused"}


class _ClockEstimator:
    def __init__(self):
        self.reset()

    def reset(self):
        self.key = None
        self.status = ""
        self.est_ms = 0.0
        self.est_at = 0.0
        self.last_raw_ms = 0.0

    def update(self, now: float, key, status: str, raw_ms: float, end_ms: float,
               elapsed_ms: float, lu_changed: bool) -> float:
        """now 用 time.monotonic()；elapsed_ms 是 SMTC last_updated_time 到现在的流逝毫秒。"""
        playing = status == "playing"
        cand = raw_ms + (elapsed_ms if playing else 0.0)
        if end_ms > 0:
            cand = min(cand, end_ms)

        new_track = (key != self.key) or self.status == ""
        changed = (not new_track) and (status != self.status)

        if new_track:
            self.est_ms = cand
            self.est_at = now
        elif changed:
            if playing:
                # 暂停→播放：尽量沿用暂停时冻结的平滑位置（cand 是整秒量化值，会偏小）
                diff = cand - self.est_ms
                if -1200.0 <= diff <= 50.0:
                    self.est_ms = max(0.0, self.est_ms)
                else:
                    self.est_ms = cand
                self.est_at = now
            else:
                if self.status == "playing":
                    pred = self.est_ms + (now - self.est_at) * 1000.0
                    if end_ms > 0:
                        pred = min(pred, end_ms)
                    if abs(raw_ms - pred) > 1500.0:   # 暂停前被拖动过
                        pred = raw_ms
                    self.est_ms = max(0.0, pred)
                else:
                    self.est_ms = raw_ms
                self.est_at = now
        elif playing:
            if lu_changed:
                pred = self.est_ms + (now - self.est_at) * 1000.0
                diff = cand - pred
                # 比外推值靠前（或后退超过 1.2 秒 = 用户拖进度条）才重锚；
                # 比外推值偏低的量化样本（最多低 1 秒）直接忽略
                if diff > 30.0 or diff < -1200.0:
                    self.est_ms = cand
                    self.est_at = now
        else:
            # 暂停中：只有整秒位置明显变了（拖进度条）才跟随
            if abs(raw_ms - self.last_raw_ms) > 150.0:
                self.est_ms = raw_ms
                self.est_at = now

        self.key = key
        self.status = status
        self.last_raw_ms = raw_ms

        if playing:
            out = self.est_ms + (now - self.est_at) * 1000.0
            if end_ms > 0:
                out = min(out, end_ms)
        else:
            out = self.est_ms
        return max(0.0, out)


class SmtcWorker(QThread):
    state = Signal(dict)

    def __init__(self, parent=None):
        super().__init__(parent)
        self._stop = threading.Event()

    def stop(self):
        self._stop.set()

    def run(self):
        try:
            asyncio.run(self._run())
        except Exception as e:  # 例如没装 winrt 包
            logging.warning("SMTC 线程启动失败: %r", e)
            self.state.emit({"found": False, "error": repr(e), "ts": time.monotonic()})

    async def _run(self):
        from winrt.windows.media.control import (
            GlobalSystemMediaTransportControlsSessionManager as SessionManager,
        )

        mgr = await SessionManager.request_async()
        props = None
        props_at = 0.0
        last_none = False
        last_err = None
        last_lu = None
        est = _ClockEstimator()
        raw_at = time.monotonic()   # 原始时间轴最近一次刷新（monotonic），供交叉校验新鲜度
        prev_raw = None

        while not self._stop.is_set():
            try:
                session = None
                for s in mgr.get_sessions():
                    aumid = (s.source_app_user_model_id or "").lower()
                    if "applemusic" in aumid:
                        session = s
                        break

                if session is None:
                    est.reset()
                    last_lu = None
                    prev_raw = None
                    raw_at = time.monotonic()
                    if not last_none:
                        last_none = True
                        self.state.emit({"found": False, "ts": time.monotonic()})
                    await asyncio.sleep(0.5)
                    continue

                last_none = False
                now = time.monotonic()

                if props is None or now - props_at >= 0.5:
                    p = await session.try_get_media_properties_async()
                    props = {
                        "title": (p.title or "").strip(),
                        "artist": (p.artist or "").strip(),
                        "album": (p.album_title or "").strip(),
                    }
                    props_at = now

                info = session.get_playback_info()
                tl = session.get_timeline_properties()

                status = _STATUS.get(int(info.playback_status), "stopped")
                raw_ms = tl.position.total_seconds() * 1000.0
                end_ms = tl.end_time.total_seconds() * 1000.0

                elapsed_ms = 0.0
                lu_changed = False
                if tl.last_updated_time is not None:
                    lu = tl.last_updated_time
                    if lu.tzinfo is None:
                        lu = lu.replace(tzinfo=datetime.timezone.utc)
                    if lu != last_lu:
                        lu_changed = True
                        last_lu = lu
                    now_utc = datetime.datetime.now(datetime.timezone.utc)
                    elapsed = (now_utc - lu).total_seconds()
                    if 0.0 <= elapsed < 5.0:
                        elapsed_ms = elapsed * 1000.0

                key = (props["title"], props["artist"])
                pos_ms = est.update(now, key, status, raw_ms, end_ms, elapsed_ms, lu_changed)
                if lu_changed or prev_raw is None or abs(raw_ms - prev_raw) > 1.0:
                    raw_at = now
                prev_raw = raw_ms

                self.state.emit({
                    "found": True,
                    "title": props["title"],
                    "artist": props["artist"],
                    "album": props["album"],
                    "status": status,
                    "position_ms": pos_ms,
                    "duration_ms": max(0.0, end_ms),
                    "ts": time.monotonic(),
                    "raw_change_ts": raw_at,
                })
            except Exception as e:
                msg = repr(e)
                est.reset()
                last_lu = None
                prev_raw = None
                raw_at = time.monotonic()
                if msg != last_err:
                    last_err = msg
                    logging.warning("SMTC 读取异常: %s", msg)
                self.state.emit({"found": False, "error": msg, "ts": time.monotonic()})
                await asyncio.sleep(0.5)

            await asyncio.sleep(0.35)


class SmtcControl(QThread):
    """桌面歌词悬停控制条 → Apple Music 播放控制（上一首 / 播放暂停 / 下一首，走系统 SMTC）。"""

    def __init__(self, parent=None):
        super().__init__(parent)
        self._q: "queue.Queue[str]" = queue.Queue()
        self._stop = threading.Event()

    def send(self, cmd: str):
        self._q.put(str(cmd))

    def stop(self):
        self._stop.set()
        try:
            self._q.put_nowait("__stop__")   # 哨兵：立即唤醒 30ms 轮询中的循环
        except Exception:
            pass

    def run(self):
        try:
            asyncio.run(self._run())
        except Exception as e:
            logging.warning("SMTC 控制线程启动失败: %r", e)

    async def _run(self):
        from winrt.windows.media.control import (
            GlobalSystemMediaTransportControlsSessionManager as SessionManager,
        )
        while not self._stop.is_set():
            try:
                cmd = self._q.get_nowait()
            except queue.Empty:
                await asyncio.sleep(0.03)
                continue
            if cmd == "__stop__":
                break
            try:
                mgr = await SessionManager.request_async()
                session = None
                for s in mgr.get_sessions():
                    aumid = (s.source_app_user_model_id or "").lower()
                    if "applemusic" in aumid:
                        session = s
                        break
                if session is None:
                    logging.info("SMTC 控制 %s: 未找到 Apple Music 会话", cmd)
                    continue
                if cmd == "toggle":
                    await session.try_toggle_play_pause_async()
                elif cmd == "prev":
                    await session.try_skip_previous_async()
                elif cmd == "next":
                    await session.try_skip_next_async()
                else:
                    continue
                logging.info("SMTC 控制: %s -> ok", cmd)
            except Exception as e:
                logging.warning("SMTC 控制 %s 失败: %r", cmd, e)