# -*- coding: utf-8 -*-
"""Apple Music 桌面歌词 —— 入口。

用 Windows 系统媒体控件（SMTC）读取 Apple Music 的播放信息，
抓取逐行歌词显示在置顶透明悬浮窗里。
"""
import argparse
import ctypes
import logging
import sys
import threading
import time

from PySide6.QtCore import QObject, Qt, QTimer, Signal
from PySide6.QtGui import (QBrush, QColor, QCursor, QFont, QIcon, QLinearGradient,
                           QPainter, QPixmap)
from PySide6.QtWidgets import QApplication, QMenu, QSystemTrayIcon

import amqueue
import amwindow
import audio_volume
import autostart
import config
import lyrics
import version
from amclock import InternalClock
from overlay import LyricsWindow
from smtc import SmtcControl, SmtcWorker


# ---------------------------------------------------------------- 基础设施

def setup_logging():
    try:
        config.ensure_dirs()
        logging.basicConfig(
            filename=str(config.LOG_FILE),
            level=logging.INFO,
            format="%(asctime)s [%(levelname)s] %(message)s",
            encoding="utf-8",
        )
    except Exception:
        pass


def acquire_single_instance():
    try:
        k32 = ctypes.windll.kernel32
        k32.CreateMutexW.restype = ctypes.c_void_p
        k32.CreateMutexW.argtypes = [ctypes.c_void_p, ctypes.c_bool, ctypes.c_wchar_p]
        handle = k32.CreateMutexW(None, False, "Local\\AppleMusicDesktopLyrics_v1")
        if k32.GetLastError() == 183:   # ERROR_ALREADY_EXISTS
            return None
        return handle
    except Exception:
        return True


def make_tray_icon() -> QIcon:
    icon = QIcon()
    for size in (64, 32, 20):
        pm = QPixmap(size, size)
        pm.fill(Qt.GlobalColor.transparent)
        p = QPainter(pm)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        r = max(2.0, size * 0.22)
        grad = QLinearGradient(0, 0, size, size)
        grad.setColorAt(0.0, QColor("#FA2D48"))
        grad.setColorAt(1.0, QColor("#FF7A8A"))
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QBrush(grad))
        p.drawRoundedRect(1, 1, size - 2, size - 2, r, r)
        font = QFont("Microsoft YaHei UI")
        font.setPixelSize(int(size * 0.58))
        font.setWeight(QFont.Weight.Bold)
        p.setFont(font)
        p.setPen(QColor("#FFFFFF"))
        p.drawText(pm.rect(), Qt.AlignmentFlag.AlignCenter, "词")
        p.end()
        icon.addPixmap(pm)
    return icon


class LyricsService(QObject):
    """后台抓歌词（缓存命中时同步返回）。

    代际号（generation）：每次 request 递增；抓取/补校/重试线程写缓存、emit 前
    都校验自己仍是最新一代，防止同一首歌的旧线程（force 重搜、切走又切回）
    覆盖新结果或复活已删除的缓存。
    """
    loaded = Signal(int, str, object)   # generation, cache_key, data

    def __init__(self, parent=None):
        super().__init__(parent)
        self._gen = 0
        self._gen_lock = threading.Lock()
        self._upgrading: dict[str, int] = {}   # key -> 正在补校的代际号
        self._upgrading_lock = threading.Lock()
        self._options_lock = threading.Lock()
        self._sources = list(lyrics.normalize_sources(None))
        self._compare = False

    def set_options(self, sources, compare: bool):
        src = list(lyrics.normalize_sources(sources))
        with self._options_lock:
            self._sources = src
            self._compare = bool(compare)

    def get_options(self):
        with self._options_lock:
            return list(self._sources), bool(self._compare)

    def get_signature(self) -> str:
        src, cmp = self.get_options()
        return lyrics.config_signature(src, cmp)

    @property
    def current_gen(self) -> int:
        with self._gen_lock:
            return self._gen

    def _is_current(self, gen: int) -> bool:
        with self._gen_lock:
            return gen == self._gen

    def _commit(self, gen: int, key: str, title: str, artist: str, duration_ms: int,
                out: dict, album: str = "", allow_retry: bool = False,
                cfg_sig: str = "", sources=None, compare: bool = False) -> bool:
        """校验与提交在同一临界区：防止旧线程通过 gen 检查后、新请求到达前的
        毫秒级窗口里写缓存/刷显示/顶替 _upgrading 映射。"""
        with self._gen_lock:
            if gen != self._gen:
                return False
            if out.get("lines") and cfg_sig:
                out = dict(out)
                out["cfg_sig"] = cfg_sig
            if out.get("lines"):
                lyrics.save_cache(title, artist, out)
            self.loaded.emit(gen, key, out)
            if out.get("not_found"):
                if allow_retry:
                    self._schedule_notfound_retry(
                        gen, key, title, artist, duration_ms, album,
                        sources=sources, compare=compare, cfg_sig=cfg_sig)
            else:
                self._maybe_schedule_apple_upgrade(
                    gen, key, title, artist, duration_ms, out,
                    cfg_sig=cfg_sig, sources=sources, compare=compare)
            return True

    def _maybe_schedule_apple_upgrade(self, gen: int, key: str, title: str, artist: str,
                                      duration_ms: int, data, cfg_sig: str = "",
                                      sources=None, compare: bool = False):
        """非官方 TTML 歌词先用着，后台再补查一次官方 TTML（切歌后 Apple 可能晚 1-3 秒才加载）。"""
        if not isinstance(data, dict) or not data.get("lines"):
            return
        srcs = list(lyrics.normalize_sources(sources))
        if "apple" not in srcs:
            return
        if data.get("source_key") == "apple" or data.get("source") == "Apple Music 官方TTML":
            return
        with self._upgrading_lock:
            if self._upgrading.get(key) == gen:
                return
            # 新代际直接顶替：旧补校线程会在下一轮检查时自行退出
            self._upgrading[key] = gen
        ref_lines = data["lines"]

        def work():
            try:
                time.sleep(1.0)
                if not self._is_current(gen):
                    return
                duration_s = (float(duration_ms) / 1000.0) if duration_ms else None
                res = lyrics.search_apple_mem_with_ref(
                    title, artist, duration_s, ref_lines, attempts=4, sleep_s=0.45,
                    should_continue=lambda: self._is_current(gen))
                if not res or not res.get("lines"):
                    return
                if compare:
                    cur = {
                        "source": data.get("source"),
                        "kind": data.get("kind"),
                        "lines": data.get("lines") or [],
                        "source_key": data.get("source_key") or lyrics._source_key_of(data.get("source")),
                    }
                    official = {
                        "source": res.get("source") or "Apple Music 官方TTML",
                        "kind": "word",
                        "lines": res["lines"],
                        "source_key": "apple",
                    }
                    best = lyrics.pick_most_complete([cur, official], duration_ms)
                    if not best or best.get("source_key") != "apple":
                        logging.info("官方 TTML 后台补校未胜出，保留当前歌词源: %s - %s | %s",
                                     title, artist, data.get("source"))
                        return
                out = {"v": lyrics.CACHE_VERSION, "title": title, "artist": artist,
                       "source": res.get("source") or "Apple Music 官方TTML",
                       "kind": "word", "source_key": "apple",
                       "lines": res["lines"], "cfg_sig": cfg_sig}
                with self._gen_lock:
                    if gen != self._gen:
                        return
                    lyrics.save_cache(title, artist, out)
                    logging.info("官方 TTML 后台补校已替换: %s - %s | %d 行",
                                 title, artist, len(out["lines"]))
                    self.loaded.emit(gen, key, out)
            except Exception as e:
                logging.debug("官方 TTML 后台补校异常 %s - %s: %r", title, artist, e)
            finally:
                with self._upgrading_lock:
                    if self._upgrading.get(key) == gen:
                        del self._upgrading[key]

        try:
            threading.Thread(target=work, name="apple-ttml-upgrade", daemon=True).start()
        except Exception:
            with self._upgrading_lock:
                if self._upgrading.get(key) == gen:
                    del self._upgrading[key]
            raise

    def _schedule_notfound_retry(self, gen: int, key: str, title: str, artist: str,
                                 duration_ms: int, album: str,
                                 sources=None, compare: bool = False, cfg_sig: str = ""):
        """「暂无歌词」也可能是官方 TTML 晚到 / 网络抖动：2 秒后完整重抓一次（仅一次）。"""
        def work():
            try:
                time.sleep(2.0)
                if not self._is_current(gen):
                    return
                data = lyrics.fetch_lyrics(title, artist, duration_ms, album,
                                           should_continue=lambda: self._is_current(gen),
                                           sources=sources, compare=compare)
                if data is None:
                    return
                logging.info("暂无歌词延迟重试命中: %s - %s | %s", title, artist, data.get("source"))
                self._commit(gen, key, title, artist, duration_ms, data, album,
                             cfg_sig=cfg_sig, sources=sources, compare=compare)
            except Exception as e:
                logging.debug("暂无歌词延迟重试异常 %s - %s: %r", title, artist, e)

        threading.Thread(target=work, name="lyrics-notfound-retry", daemon=True).start()

    def request(self, title: str, artist: str, duration_ms: int, force: bool = False, album: str = ""):
        with self._gen_lock:
            self._gen += 1
            gen = self._gen
        key = lyrics.cache_key(title, artist)
        sources, compare = self.get_options()
        cfg_sig = lyrics.config_signature(sources, compare)
        if not force:
            cached = lyrics.load_cache(title, artist, require_sig=cfg_sig)
            if cached is not None:
                self.loaded.emit(gen, key, cached)
                self._maybe_schedule_apple_upgrade(gen, key, title, artist, duration_ms, cached,
                                                   cfg_sig=cfg_sig, sources=sources, compare=compare)
                return

        def work():
            try:
                data = lyrics.fetch_lyrics(title, artist, duration_ms, album,
                                           should_continue=lambda: self._is_current(gen),
                                           sources=sources, compare=compare)
                if data is None:
                    # 不缓存「暂无歌词」：之前缓存过一次失败后，换源/修正匹配也不会重新抓
                    out = {"v": lyrics.CACHE_VERSION, "title": title, "artist": artist,
                           "source": "", "lines": [], "not_found": True}
                else:
                    out = data
                self._commit(gen, key, title, artist, duration_ms, out, album, allow_retry=True,
                             cfg_sig=cfg_sig, sources=sources, compare=compare)
            except Exception as e:
                logging.warning("获取歌词失败 %s - %s: %r", title, artist, e)
                with self._gen_lock:
                    if gen == self._gen:
                        self.loaded.emit(gen, key, {"error": True})

        threading.Thread(target=work, name="lyrics-fetch", daemon=True).start()


# ---------------------------------------------------------------- 控制器

class Controller(QObject):
    def __init__(self, app: QApplication, snapshot_path: str | None = None,
                 snapshot_delay: float = 8.0):
        super().__init__()
        self.app = app
        self.settings = config.load_settings()
        self.window = LyricsWindow(self.settings)
        self.clock = InternalClock()
        self.window.set_clock_source(self.clock)
        # T1.0.02：时钟源从 SMTC 估计换成 Apple Music 内部 CMTimebase，旧版按歌偏移是给旧时钟补差的，清空一次
        if not self.settings.get("clock_v102"):
            self.settings["song_offsets"] = {}
            self.settings["clock_v102"] = True
            logging.info("T1.0.02 时钟升级：清空旧版按歌偏移")
        # cache_key 改为保留版本信息（Live/feat 不再撞 key）：旧 key 的按歌偏移无法映射，清空一次
        if not self.settings.get("cache_key_v2"):
            self.settings["song_offsets"] = {}
            self.settings["cache_key_v2"] = True
            logging.info("cache_key v2：清空旧 key 的按歌偏移（一次性迁移）")
        self.service = LyricsService()
        self.service.set_options(self.settings.get("lyrics_sources"),
                                 bool(self.settings.get("compare_lyric_sources", False)))
        self.worker = SmtcWorker()
        self.control = SmtcControl()
        self._next_song_service = amqueue.NextSongService(self)
        self._next_song_service.result.connect(self.on_next_song_result)
        self._lyrics_page_service = amqueue.LyricsPageService(self)
        self._lyrics_page_service.result.connect(self.on_lyrics_page_result)
        self._next_request_id = 0
        self._next_requested_key = None
        self._next_request_key = None
        self._next_attempts = 0
        self._next_retry_at = 0.0
        self._play_status = ""
        self._clock_fallback = False
        self._last_clock_open_req = 0.0
        self._clock_track_key = None
        self._clock_last_pos_ms = None
        self._clock_reset_grace_until = 0.0
        self._am_hidden = False
        self._am_hidden_pids: set[int] = set()
        self.window.control_clicked.connect(self.on_control_clicked)
        self.window.volume_changed.connect(self.on_volume_changed)

        self.window.track_changed.connect(self.on_track_changed)
        self.window.menu_requested.connect(self.show_menu)
        self.window.settings_dirty.connect(self.persist)
        self.window.lock_toggled.connect(self.on_lock_requested)
        self.window.font_step.connect(self.change_font)
        self.service.loaded.connect(self.on_lyrics_loaded)
        self.worker.state.connect(self.on_worker_state)

        self.tray = QSystemTrayIcon(make_tray_icon(), self)
        self.tray.setToolTip(f"{version.APP_NAME} v{version.VERSION}")
        self.menu = QMenu()
        self.menu.aboutToShow.connect(self.sync_menu)
        self._build_menu()
        self.tray.setContextMenu(self.menu)
        self.tray.activated.connect(self.on_tray_activated)
        self.tray.show()

        self.window.place_initial()
        self.window.set_locked(bool(self.settings.get("locked", False)))
        if self.settings.get("visible", True):
            self.window.show()
        self.persist()

        self.worker.start()
        self.control.start()
        self.clock.start()

        # 隐藏 Apple Music 到后台后：有人重新打开窗口时自动取消隐藏状态（不置前、不抢焦点）
        self._am_state_timer = QTimer(self)
        self._am_state_timer.setInterval(150)
        self._am_state_timer.timeout.connect(self.poll_am_window_state)
        self._am_state_timer.start()

        # 临近结尾时预取下一首歌名/歌手（读取队列在后台线程做，避免卡歌词）
        self._next_prefetch_timer = QTimer(self)
        self._next_prefetch_timer.setInterval(400)
        self._next_prefetch_timer.timeout.connect(self.poll_next_song_prefetch)
        self._next_prefetch_timer.start()

        # 内部时钟看门狗：播放中超过 2 秒没有新样本时提示回退 SMTC，并尝试重新打开歌词页恢复时钟
        self._clock_watchdog_timer = QTimer(self)
        self._clock_watchdog_timer.setInterval(1000)
        self._clock_watchdog_timer.timeout.connect(self.poll_clock_watchdog)
        self._clock_watchdog_timer.start()

        logging.info("==== 启动 %s v%s ====", version.APP_NAME, version.VERSION)

        if snapshot_path:
            QTimer.singleShot(int(snapshot_delay * 1000),
                              lambda: self._take_snapshot(snapshot_path))

    def _clock_track_label(self, key) -> str:
        return (key[0] or "未在播放") if isinstance(key, tuple) and key else "未在播放"

    def _reset_clock_for_track(self, old_key=None, new_key=None):
        try:
            self.clock.reset_for_track()
        except Exception:
            pass
        self._clock_reset_grace_until = time.monotonic() + 5.0
        if old_key not in (None, ("", "")):
            logging.info("内部时钟：切歌重置（%s -> %s），等待新歌样本",
                         self._clock_track_label(old_key), self._clock_track_label(new_key))

    def on_worker_state(self, st: dict):
        """SMTC 状态 → 切歌时丢弃旧歌时钟样本，再通知内部时钟并交给歌词窗口。"""
        st = st if isinstance(st, dict) else {}
        title = str(st.get("title", "") or "").strip()
        artist = str(st.get("artist", "") or "").strip()
        status = str(st.get("status", "") or "")
        pos_raw = st.get("position_ms")
        try:
            pos_ms = float(pos_raw) if pos_raw is not None else None
        except (TypeError, ValueError):
            pos_ms = None
        track_key = (title, artist) if st.get("found") and title else None
        if track_key is not None:
            if self._clock_track_key is None:
                self._clock_track_key = track_key
            elif track_key != self._clock_track_key:
                old_key = self._clock_track_key
                self._clock_track_key = track_key
                self._reset_clock_for_track(old_key, track_key)
                self._clock_last_pos_ms = None
            else:
                # 同一首歌：自动回环/重播或拖回开头时 SMTC 位置从曲尾跳回开头，
                # key 不变也要重置，否则旧歌样本会继续向曲尾外推。
                prev = self._clock_last_pos_ms
                if (status == "playing" and prev is not None and pos_ms is not None
                        and prev > 3000.0 and pos_ms < 1500.0 and pos_ms < prev * 0.5):
                    self._reset_clock_for_track(track_key, track_key)
                    self._clock_last_pos_ms = None
            if pos_ms is not None:
                self._clock_last_pos_ms = pos_ms
        # found=False / title 瞬时为空：保留上一首 key，不立即 reset，避免空帧抖动
        # 丢弃刚建立的新歌样本；真正切到不同歌时上面的 key 比较会重置。
        self._play_status = status
        try:
            self.clock.note_status(status, pos_ms)
        except Exception:
            pass
        self.window.apply_state(st)

    def _clock_usable(self) -> bool:
        try:
            return self.clock.get_position_ms() is not None
        except Exception:
            return False

    def poll_clock_watchdog(self):
        """内部时钟不可用（无样本/超过外推上限）时记录告警，并低频尝试打开歌词页恢复采样。"""
        if self._play_status != "playing":
            self._clock_fallback = False
            return
        if time.monotonic() < self._clock_reset_grace_until:
            # 切歌/回环刚重置时钟，等新歌样本经 SMTC 复核锁定，别立刻报回退/重开歌词页
            return
        if self._clock_usable():
            if self._clock_fallback:
                self._clock_fallback = False
                logging.info("内部时钟已恢复外推，退出 SMTC 兜底")
            return
        if not self._clock_fallback:
            self._clock_fallback = True
            logging.warning("内部时钟不可用，已回退 SMTC 估算")
        selected = set(lyrics.normalize_sources(self.settings.get("lyrics_sources")))
        if (self.settings.get("auto_open_lyrics_page", False) and "apple" in selected):
            now = time.monotonic()
            if now - self._last_clock_open_req >= 20.0:
                self._last_clock_open_req = now
                try:
                    self._lyrics_page_service.request()
                    logging.info("内部时钟不可用：自动打开歌词页尝试恢复采样")
                except Exception as e:
                    logging.warning("内部时钟不可用时请求打开歌词页失败: %r", e)

    # ---------------- 菜单

    def _build_menu(self):
        m = self.menu
        self.act_show = m.addAction("显示歌词")
        self.act_show.setCheckable(True)
        self.act_show.triggered.connect(self.toggle_visible)

        self.act_lock = m.addAction("锁定歌词（鼠标穿透）")
        self.act_lock.setCheckable(True)
        self.act_lock.triggered.connect(lambda checked: self.set_lock(checked, notify=True))

        self.act_topmost = m.addAction("强制歌词置顶")
        self.act_topmost.setCheckable(True)
        self.act_topmost.triggered.connect(self.toggle_topmost)

        self.act_trans = m.addAction("显示翻译")
        self.act_trans.setCheckable(True)
        self.act_trans.triggered.connect(self.toggle_translation)

        self.act_header = m.addAction("显示歌名 / 歌手")
        self.act_header.setCheckable(True)
        self.act_header.triggered.connect(self.toggle_header)

        m.addSeparator()
        self.menu_lyrics_settings = QMenu("歌词设置", m)
        self.act_font_up = self.menu_lyrics_settings.addAction("字号 +")
        self.act_font_up.triggered.connect(lambda: self.change_font(2))
        self.act_font_dn = self.menu_lyrics_settings.addAction("字号 −")
        self.act_font_dn.triggered.connect(lambda: self.change_font(-2))
        self.act_early = self.menu_lyrics_settings.addAction("歌词提前 0.1 秒")
        self.act_early.triggered.connect(lambda: self.change_offset(100))
        self.act_late = self.menu_lyrics_settings.addAction("歌词延后 0.1 秒")
        self.act_late.triggered.connect(lambda: self.change_offset(-100))
        self.act_offset_reset = self.menu_lyrics_settings.addAction("当前歌偏移归零")
        self.act_offset_reset.triggered.connect(lambda: self.change_offset(None))
        self.menu_lyrics_settings.addSeparator()
        self.act_bounce = self.menu_lyrics_settings.addAction("歌词逐字弹跳")
        self.act_bounce.setCheckable(True)
        self.act_bounce.triggered.connect(self.toggle_line_bounce)
        self.act_vertical = self.menu_lyrics_settings.addAction("竖排歌词")
        self.act_vertical.setCheckable(True)
        self.act_vertical.triggered.connect(self.toggle_vertical)
        self.menu_vert_dir = QMenu("竖排方向", self.menu_lyrics_settings)
        self.act_v_rtl = self.menu_vert_dir.addAction("从右往左（传统）")
        self.act_v_rtl.setCheckable(True)
        self.act_v_rtl.triggered.connect(lambda: self.set_vertical_dir(False))
        self.act_v_ltr = self.menu_vert_dir.addAction("从左往右")
        self.act_v_ltr.setCheckable(True)
        self.act_v_ltr.triggered.connect(lambda: self.set_vertical_dir(True))
        self.menu_lyrics_settings.addMenu(self.menu_vert_dir)
        m.addMenu(self.menu_lyrics_settings)

        # 歌词库设置（T1.1.13）：官方歌词页自动打开 + 最全比对 + 歌词库多选
        self.menu_lyrics_lib = QMenu("歌词库设置", m)
        self.act_auto_open_lyrics = self.menu_lyrics_lib.addAction("自动打开歌词页获取官方歌词")
        self.act_auto_open_lyrics.setCheckable(True)
        self.act_auto_open_lyrics.triggered.connect(self.toggle_auto_open_lyrics)
        self.act_compare_sources = self.menu_lyrics_lib.addAction("比对并选用最全歌词")
        self.act_compare_sources.setCheckable(True)
        self.act_compare_sources.triggered.connect(self.toggle_compare_sources)
        self.act_show_lyric_source = self.menu_lyrics_lib.addAction("在标题显示歌词来源")
        self.act_show_lyric_source.setCheckable(True)
        self.act_show_lyric_source.triggered.connect(self.toggle_show_lyric_source)
        self.menu_lyrics_lib.addSeparator()
        self.menu_choose_sources = QMenu("选择歌词库", self.menu_lyrics_lib)
        self.act_src = {}
        for key in lyrics.SOURCE_KEYS:
            act = self.menu_choose_sources.addAction(lyrics.SOURCE_LABELS.get(key, key))
            act.setCheckable(True)
            act.triggered.connect(lambda checked, k=key: self.toggle_source(k, checked))
            self.act_src[key] = act
        self.menu_lyrics_lib.addMenu(self.menu_choose_sources)
        m.addMenu(self.menu_lyrics_lib)

        m.addSeparator()
        self.act_clock = m.addAction("内部时钟：未连接")
        self.act_clock.setEnabled(False)
        self.act_refetch = m.addAction("重新搜索歌词")
        self.act_refetch.triggered.connect(self.refetch_lyrics)
        self.act_reset_pos = m.addAction("重置位置")
        self.act_reset_pos.triggered.connect(self.reset_position)

        m.addSeparator()
        self.act_am = m.addAction("隐藏 Apple Music 到后台")
        self.act_am.triggered.connect(self.toggle_am_window)
        self.act_autostart = m.addAction("开机自启")
        self.act_autostart.setCheckable(True)
        self.act_autostart.triggered.connect(self.toggle_autostart)

        m.addSeparator()
        self.act_quit = m.addAction("退出")
        self.act_quit.triggered.connect(self.quit)

    def sync_menu(self):
        fs = int(self.settings.get("font_size", 36))
        self.act_show.setChecked(bool(self.settings.get("visible", True)))
        self.act_lock.setChecked(bool(self.settings.get("locked", False)))
        self.act_topmost.setChecked(bool(self.settings.get("force_topmost", True)))
        self.act_trans.setChecked(bool(self.settings.get("show_translation", True)))
        self.act_header.setChecked(bool(self.settings.get("show_header", True)))
        self.act_bounce.setChecked(bool(self.settings.get("line_bounce", True)))
        self.act_vertical.setChecked(bool(self.settings.get("vertical", False)))
        self.act_v_rtl.setChecked(not bool(self.settings.get("vertical_ltr", False)))
        self.act_v_ltr.setChecked(bool(self.settings.get("vertical_ltr", False)))
        selected = set(lyrics.normalize_sources(self.settings.get("lyrics_sources")))
        for key, act in getattr(self, "act_src", {}).items():
            act.setChecked(key in selected)
        self.act_auto_open_lyrics.setChecked(
            bool(self.settings.get("auto_open_lyrics_page", False)))
        self.act_auto_open_lyrics.setEnabled("apple" in selected)
        self.act_compare_sources.setChecked(
            bool(self.settings.get("compare_lyric_sources", False)))
        if hasattr(self, "act_show_lyric_source"):
            self.act_show_lyric_source.setChecked(
                bool(self.settings.get("show_lyric_source", True)))
        self.act_autostart.setChecked(autostart.is_enabled())
        try:
            hwnd = amwindow.find_main_window()
            if not hwnd:
                self.act_am.setText("隐藏 Apple Music 到后台（未运行）")
                self.act_am.setEnabled(False)
            else:
                self.act_am.setEnabled(True)
                if amwindow.any_window_visible_excluding_temp():
                    self.act_am.setText("隐藏 Apple Music 到后台（继续播放）")
                else:
                    self.act_am.setText("显示 Apple Music 窗口")
        except Exception:
            self.act_am.setEnabled(False)
        self.act_font_up.setText(f"字号 +（当前 {fs}）")
        title, _ = self.window.current_key()
        off = self.window.offset_ms()
        self.act_early.setText(f"歌词提前 0.1 秒（当前 {off / 1000:+.1f} 秒）")
        self.act_offset_reset.setEnabled(bool(title) and off != 0)
        self.act_refetch.setEnabled(bool(title))
        try:
            st = self.clock.status_text()
            samples = self.clock.sample_count()
            usable = self._clock_usable()
            if st.startswith("已连接") and (self._play_status != "playing" or usable):
                pid_part = st.split(" ")[1].strip("（）") if " " in st else ""
                self.act_clock.setText(f"时钟模式：内部时钟（逐字高精度）  {pid_part} · 样本 {samples}")
            elif st.startswith("已连接"):
                self.act_clock.setText(f"时钟模式：兼容模式（SMTC 估算）  内部时钟无新样本 · 样本 {samples}")
            else:
                short = st
                if short.startswith("挂接失败"):
                    short = short.split("（回退")[0][:34]
                elif "未找到" in short:
                    short = "未找到播放引擎"
                elif short in ("未连接", ""):
                    short = "连接中…"
                self.act_clock.setText(f"时钟模式：兼容模式（SMTC 估算）  {short[:34]}")
        except Exception:
            pass

    def show_menu(self):
        self.sync_menu()
        self.menu.popup(QCursor.pos())

    # ---------------- 业务

    def _song_offset(self, key: str) -> int:
        so = self.settings.get("song_offsets")
        if not isinstance(so, dict):
            return 0
        try:
            return int(so.get(key, 0))
        except Exception:
            return 0

    def on_track_changed(self, title: str, artist: str, duration_ms: int, album: str = ""):
        logging.info("切歌: %s - %s (%.0f ms)", title, artist, duration_ms)
        self.window.set_offset_ms(self._song_offset(lyrics.cache_key(title, artist)))
        # 上一首的下一首信息作废，等临近结尾时重新预取
        self._next_request_id += 1
        self._next_requested_key = None
        self._next_request_key = None
        self._next_attempts = 0
        self._next_retry_at = 0.0
        self.window.clear_next_song()
        self.service.request(title, artist, duration_ms, album=album)

    def _current_song_key(self) -> str:
        title, artist = self.window.current_key()
        return lyrics.cache_key(title, artist) if title else ""

    def poll_next_song_prefetch(self):
        """临近最后一句歌词结束时，后台预取下一首歌名/歌手。"""
        title, artist = self.window.current_key()
        if not title:
            return
        key = lyrics.cache_key(title, artist)
        if self._next_requested_key == key or self._next_request_key not in (None, key):
            return
        if not self.window.should_prefetch_next():
            return
        # 切歌瞬间 SMTC 时长可能为 0（glitch）：此时 WinUI/UIA 树不稳定，
        # 不做队列 Toggle 读取，避免干扰 Apple Music 导致其崩溃/下一首读空
        if self.window.duration_ms() <= 0:
            return
        if time.monotonic() < getattr(self, "_next_retry_at", 0.0):
            return
        self._next_attempts = getattr(self, "_next_attempts", 0) + 1
        self._next_request_id += 1
        req_id = self._next_request_id
        self._next_requested_key = key
        self._next_request_key = key
        self._next_song_service.request(req_id)
        logging.info("预取下一首: %s - %s (#%d)", title, artist, self._next_attempts)

    def on_next_song_result(self, req_id: int, res):
        if req_id != self._next_request_id:
            return   # 切歌/新请求导致结果过期
        if not isinstance(res, dict):
            return
        if not res.get("ok"):
            logging.warning("读取下一首歌名失败: %r", res.get("error"))
            # 最多重试一次，失败时保留「下一首歌」占位，不影响主流程
            if getattr(self, "_next_attempts", 0) < 2:
                self._next_requested_key = None
                self._next_retry_at = time.monotonic() + 2.0
            return
        if self._next_request_key != self._current_song_key():
            return
        if res.get("has_next") and res.get("title"):
            title = str(res.get("title", "") or "").strip()
            artist = str(res.get("artist", "") or "").strip()
            self.window.set_next_song(title, artist)
            logging.info("下一首: %s - %s（%s ms）", title, artist, res.get("elapsed_ms", "?"))
            # T1.1.13：提前打开歌词页，下一首开始后页面自动切换并加载官方 TTML
            selected = set(lyrics.normalize_sources(self.settings.get("lyrics_sources")))
            if (self.settings.get("auto_open_lyrics_page", False)
                    and "apple" in selected):
                try:
                    self._lyrics_page_service.request()
                    logging.info("已请求自动打开歌词页（为下一首加载官方 TTML）")
                except Exception as e:
                    logging.warning("请求自动打开歌词页失败: %r", e)
        else:
            self.window.set_no_next_song()
            logging.info("当前已经是队列最后一首（%s ms）", res.get("elapsed_ms", "?"))

    def on_lyrics_page_result(self, res):
        if isinstance(res, dict) and res.get("ok"):
            if res.get("changed"):
                logging.info("歌词页已自动打开（获取官方 TTML）")
            else:
                logging.debug("歌词页原本已打开，无需操作")
        elif isinstance(res, dict):
            logging.warning("自动打开歌词页失败: %r", res.get("error"))

    def _mark_am_shown(self):
        """自动取消隐藏状态，并把菜单动作文案恢复为「隐藏...」。"""
        self._am_hidden = False
        self._am_hidden_pids = set()
        try:
            self.act_am.setText("隐藏 Apple Music 到后台（继续播放）")
        except Exception:
            pass

    def poll_am_window_state(self):
        """隐藏 Apple Music 到后台后，检测用户重新打开并自动取消隐藏状态。

        注意：Apple Music 被 SW_HIDE 后，用户点击任务栏固定图标 / 开始菜单 /
        快捷方式再次打开时，它不会自己把隐藏的旧窗口显示出来；单实例机制只会
        短暂启动第二个 AppleMusic.exe（约 0.4 秒）做激活转发后退出。
        因此这里同时监测「窗口重新可见」和「出现新的 AppleMusic 进程」，
        后者由我们主动把旧窗口恢复并提到前台。
        """
        if not self._am_hidden:
            return
        try:
            # 先做开销极低的进程 PID 快照，尽早捕获任务栏/开始菜单/快捷方式启动的临时 AppleMusic.exe
            now_pids = amwindow.list_process_ids()
            baseline = getattr(self, "_am_hidden_pids", None)
            hits = []
            if baseline and now_pids:
                new_pids = now_pids - baseline
                self._am_hidden_pids = now_pids
                hits = [int(p) for p in new_pids if amwindow.is_applemusic_process(p)]

            hwnd = amwindow.find_main_window()
            if not hwnd:
                self._mark_am_shown()
                return
            if hits:
                ok = amwindow.show_main_window(hwnd)
                logging.info("检测到重新启动 Apple Music（临时进程 %s），自动恢复窗口 0x%X -> %s",
                             sorted(hits), hwnd, ok)
                self._mark_am_shown()
                return
            # 兜底：任一应用窗口（主窗口或迷你播放程序）重新可见（读取下一首时的临时最小化显示不算）
            if amwindow.any_window_visible_excluding_temp():
                logging.info("检测到 Apple Music 窗口重新可见，自动取消隐藏状态")
                self._mark_am_shown()
        except Exception:
            pass

    def on_lyrics_loaded(self, gen: int, key: str, data):
        if gen != self.service.current_gen:
            return   # 旧代际结果（force 重搜/切走又切回后的过期线程）
        title, artist = self.window.current_key()
        if lyrics.cache_key(title, artist) != key:
            return   # 过期请求
        self.window.set_lyrics(data)
        if isinstance(data, dict):
            if data.get("error"):
                logging.info("歌词获取失败: %s - %s", title, artist)
            elif data.get("lines"):
                word_lines = sum(1 for x in data["lines"] if isinstance(x, dict) and x.get("w"))
                logging.info("歌词已加载: %s - %s | %s | %d 行（逐字 %d 行）",
                             title, artist, data.get("source"), len(data["lines"]), word_lines)
            else:
                logging.info("暂无歌词: %s - %s", title, artist)

    def toggle_visible(self, checked=None):
        v = (not bool(self.settings.get("visible", True))) if checked is None else bool(checked)
        self.settings["visible"] = v
        if v:
            self.window.show()
            self.window.set_locked(bool(self.settings.get("locked", False)))
            self.window._apply_click_through(bool(self.settings.get("locked", False)))
        else:
            self.window.hide()
        self.persist()

    def on_lock_requested(self, locked: bool):
        self.set_lock(locked, notify=locked)

    def set_lock(self, locked: bool, notify: bool = False):
        self.settings["locked"] = bool(locked)
        self.window.set_locked(bool(locked))
        if self.settings.get("visible", True) and not self.window.isVisible():
            self.window.show()
        self.window._apply_click_through(bool(locked))
        self.persist()
        if notify and locked:
            self.tray.showMessage(
                version.APP_NAME,
                "已锁定：鼠标会穿透歌词。要修改或解锁，请右键系统托盘里的红色“词”图标。",
                QSystemTrayIcon.MessageIcon.Information, 3500)

    def toggle_topmost(self, checked):
        self.settings["force_topmost"] = bool(checked)
        self.window.set_force_topmost(bool(checked))
        self.persist()

    def toggle_translation(self, checked):
        self.settings["show_translation"] = bool(checked)
        self.persist()
        self.window.relayout()

    def toggle_header(self, checked):
        self.settings["show_header"] = bool(checked)
        self.persist()
        self.window.relayout()

    def toggle_line_bounce(self, checked):
        self.settings["line_bounce"] = bool(checked)
        self.persist()
        self.window.update()

    def toggle_vertical(self, checked):
        self.settings["vertical"] = bool(checked)
        self.persist()
        self.window.relayout()

    def set_vertical_dir(self, ltr: bool):
        self.settings["vertical_ltr"] = bool(ltr)
        self.window.sync_anchor()
        self.persist()
        self.sync_menu()
        self.window.update()

    # ---------------- 歌词库设置（T1.1.13）

    def _apply_lyrics_library_options(self, refetch: bool = True):
        """把当前歌词库设置同步给歌词线程；必要时立即重抓当前歌。"""
        sources = list(lyrics.normalize_sources(self.settings.get("lyrics_sources")))
        compare = bool(self.settings.get("compare_lyric_sources", False))
        self.settings["lyrics_sources"] = sources
        self.service.set_options(sources, compare)
        self.persist()
        self.sync_menu()
        if not refetch:
            return
        title, artist = self.window.current_key()
        if not title:
            return
        logging.info("歌词库设置变更，重新搜索当前歌: %s - %s | sources=%s compare=%s",
                     title, artist, ",".join(sources), compare)
        self.window.set_loading()
        self.service.request(title, artist, int(self.window.duration_ms()),
                             force=True, album=self.window.current_album())

    def toggle_auto_open_lyrics(self, checked):
        self.settings["auto_open_lyrics_page"] = bool(checked)
        self.persist()
        self.sync_menu()
        logging.info("自动打开歌词页获取官方歌词: %s", bool(checked))

    def toggle_show_lyric_source(self, checked):
        self.settings["show_lyric_source"] = bool(checked)
        self.persist()
        self.sync_menu()
        self.window.relayout()
        logging.info("在标题显示歌词来源: %s", bool(checked))

    def toggle_compare_sources(self, checked):
        self.settings["compare_lyric_sources"] = bool(checked)
        logging.info("比对并选用最全歌词: %s", bool(checked))
        self._apply_lyrics_library_options(refetch=True)

    def toggle_source(self, key: str, checked: bool):
        current = set(lyrics.normalize_sources(self.settings.get("lyrics_sources")))
        if checked:
            current.add(key)
        else:
            if len(current) <= 1 and key in current:
                try:
                    self.tray.showMessage(
                        version.APP_NAME, "至少保留一个歌词库。",
                        QSystemTrayIcon.MessageIcon.Information, 2200)
                except Exception:
                    pass
                self.sync_menu()
                return
            current.discard(key)
        self.settings["lyrics_sources"] = list(lyrics.normalize_sources(current))
        logging.info("选择歌词库: %s", ",".join(self.settings["lyrics_sources"]))
        self._apply_lyrics_library_options(refetch=True)

    def on_control_clicked(self, cmd: str):
        logging.info("悬停控制条: %s", cmd)
        if cmd == "queue":
            self.open_apple_music_window()
        elif cmd == "volume":
            self.window.toggle_volume_popup()
            self.refresh_volume()
        elif cmd in ("prev", "toggle", "next"):
            self.control.send(cmd)

    def open_apple_music_window(self):
        """队列键：直接恢复并前置 Apple Music 主窗口。"""
        try:
            hwnd = amwindow.find_main_window()
            if not hwnd:
                return
            ok = amwindow.show_main_window(hwnd)
            if ok:
                self._am_hidden = False
                self._am_hidden_pids = set()
                logging.info("队列键显示 Apple Music 窗口 0x%X -> %s", hwnd, ok)
        except Exception as e:
            logging.warning("队列键打开 Apple Music 窗口失败: %r", e)

    def refresh_volume(self):
        try:
            level, muted = audio_volume.get_app_state()
            if level is not None:
                self.window.set_volume(level, muted=muted)
        except Exception as e:
            logging.debug("刷新 Apple Music 应用音量失败: %r", e)

    def on_volume_changed(self, level: int):
        try:
            got, muted = audio_volume.set_app_volume(level, unmute=True)
            if got is not None:
                self.window.set_volume(got, muted=muted)
        except Exception as e:
            logging.warning("设置 Apple Music 应用音量失败: %r", e)

    def toggle_autostart(self, checked=None):
        want = (not autostart.is_enabled()) if checked is None else bool(checked)
        ok = autostart.set_enabled(want)
        if ok:
            self.tray.showMessage(
                version.APP_NAME,
                "已开启开机自启：登录后自动启动桌面歌词。" if want else "已关闭开机自启。",
                QSystemTrayIcon.MessageIcon.Information, 2500)

    def toggle_am_window(self):
        hwnd = amwindow.find_main_window()
        if not hwnd:
            return
        if amwindow.any_window_visible_excluding_temp():
            ok = amwindow.hide_main_window(hwnd)   # 同时隐藏主窗口与迷你播放程序
            self._am_hidden = bool(ok)
            self._am_hidden_pids = amwindow.list_process_ids() if ok else set()
            logging.info("隐藏 Apple Music 窗口（全部窗口）0x%X -> %s", hwnd, ok)
            if ok:
                self.tray.showMessage(
                    version.APP_NAME,
                    "Apple Music 已隐藏到后台继续播放。\n要恢复窗口：左键单击托盘「词」图标（或右键菜单「显示 Apple Music 窗口」）。",
                    QSystemTrayIcon.MessageIcon.Information, 4500)
        else:
            ok = amwindow.show_main_window(hwnd)
            self._am_hidden = False
            self._am_hidden_pids = set()
            logging.info("显示 Apple Music 窗口 0x%X -> %s", hwnd, ok)

    def on_tray_activated(self, reason):
        """左键单击托盘「词」图标：若 Apple Music 被隐藏到后台，自动恢复并置前。"""
        if reason not in (QSystemTrayIcon.ActivationReason.Trigger,
                          QSystemTrayIcon.ActivationReason.DoubleClick):
            return
        try:
            hwnd = amwindow.find_main_window()
            if not hwnd:
                return
            if amwindow.is_window_visible(hwnd) and not amwindow.is_minimized(hwnd):
                return
            ok = amwindow.show_main_window(hwnd)
            self._am_hidden = False
            self._am_hidden_pids = set()
            logging.info("托盘左键恢复 Apple Music 窗口 0x%X -> %s", hwnd, ok)
        except Exception as e:
            logging.warning("托盘左键恢复 Apple Music 失败: %r", e)

    def change_font(self, delta: int):
        fs = int(self.settings.get("font_size", 36)) + int(delta)
        fs = max(16, min(84, fs))
        self.settings["font_size"] = fs
        self.persist()
        self.window.relayout()

    def change_offset(self, delta):
        title, artist = self.window.current_key()
        if not title:
            return
        key = lyrics.cache_key(title, artist)
        so = self.settings.get("song_offsets")
        if not isinstance(so, dict):
            so = {}
            self.settings["song_offsets"] = so
        cur = self._song_offset(key)
        if delta is None:
            off = 0
        else:
            off = max(-5000, min(5000, cur + int(delta)))
        if off == 0:
            so.pop(key, None)
        else:
            so[key] = off
        self.window.set_offset_ms(off)
        self.persist()
        logging.info("歌词偏移 %s - %s: %+d ms", title, artist, off)

    def refetch_lyrics(self):
        title, artist = self.window.current_key()
        if not title:
            return
        lyrics.delete_cache(title, artist)
        self.window.set_loading()
        self.service.request(title, artist, int(self.window.duration_ms()),
                             force=True, album=self.window.current_album())

    def reset_position(self):
        self.window.reset_position()
        self.persist()

    def persist(self):
        config.save_settings(self.settings)

    def quit(self):
        logging.info("退出")
        self.persist()
        try:
            self._am_state_timer.stop()
            self._next_prefetch_timer.stop()
            self._clock_watchdog_timer.stop()
        except Exception:
            pass
        try:
            self._next_song_service.stop()
        except Exception:
            pass
        try:
            self._lyrics_page_service.stop()
        except Exception:
            pass
        try:
            self.worker.stop()
            if not self.worker.wait(1500):
                # WinRT await 可能卡住：再等一轮，仍不退出就记日志（不强拆运行中的 QThread）
                if not self.worker.wait(2500):
                    logging.warning("SMTC 线程未在 4 秒内退出")
        except Exception:
            pass
        try:
            self.clock.stop()
        except Exception:
            pass
        try:
            self.control.stop()
            if not self.control.wait(800):
                if not self.control.wait(1500):
                    logging.warning("SMTC 控制线程未在 2.3 秒内退出")
        except Exception:
            pass
        self.tray.hide()
        self.app.quit()

    def _take_snapshot(self, path: str):
        try:
            pm = self.window.grab()
            ok = pm.save(path)
            logging.info("snapshot %s -> %s (%dx%d)", "ok" if ok else "fail", path,
                         pm.width(), pm.height())
        except Exception as e:
            logging.warning("snapshot failed: %r", e)
        finally:
            QTimer.singleShot(150, self.quit)


def run_diag(out_path: str) -> None:
    """诊断模式：不开窗口，只把 WinRT/SMTC/zhconv 在打包环境里的自检结果写到文件。"""
    import asyncio
    from pathlib import Path

    lines = []
    lines.append(f"version: {version.VERSION} / {version.PACKAGE_NAME}")
    try:
        from winrt.windows.media.control import (
            GlobalSystemMediaTransportControlsSessionManager as SessionManager,
        )
        lines.append("winrt import: OK")

        async def probe():
            mgr = await SessionManager.request_async()
            sessions = list(mgr.get_sessions())
            lines.append(f"sessions: {len(sessions)}")
            for s in sessions:
                lines.append(f"AUMID: {s.source_app_user_model_id}")
                try:
                    p = await s.try_get_media_properties_async()
                    lines.append(f"title: {p.title!r} | artist: {p.artist!r} | album: {p.album_title!r}")
                except Exception as e:
                    lines.append(f"props ERR: {e!r}")
                try:
                    tl = s.get_timeline_properties()
                    info = s.get_playback_info()
                    lines.append(f"status: {info.playback_status} | pos: {tl.position} | end: {tl.end_time} | updated: {tl.last_updated_time}")
                except Exception as e:
                    lines.append(f"timeline ERR: {e!r}")

        asyncio.run(probe())
        lines.append("SMTC probe: OK")
    except Exception as e:
        lines.append(f"winrt/SMTC ERROR: {e!r}")

    try:
        import zhconv
        lines.append("zhconv: " + zhconv.convert("測試 詞 遊蕩", "zh-cn"))
    except Exception as e:
        lines.append(f"zhconv ERROR: {e!r}")

    try:
        import qrc_codec
        lines.append("qrc_codec: OK")
    except Exception as e:
        lines.append(f"qrc_codec ERROR: {e!r}")

    try:
        import amclock
        lines.extend(amclock.diag_lines(1.6))
    except Exception as e:
        lines.append(f"amclock ERROR: {e!r}")

    try:
        import amwindow
        wins = amwindow.list_app_windows()
        hwnd = amwindow.find_main_window()
        lines.append(f"amwindow: main={hwnd} visible={amwindow.is_window_visible(hwnd)} windows={wins}")
    except Exception as e:
        lines.append(f"amwindow ERROR: {e!r}")

    try:
        import audio_volume
        lines.append(f"audio_volume(app): {audio_volume.get_app_state()}")
    except Exception as e:
        lines.append(f"audio_volume ERROR: {e!r}")

    try:
        import amqueue
        ok, msg = amqueue.self_check()
        lines.append(f"amqueue UIA self-check: {ok} {msg}")
    except Exception as e:
        lines.append(f"amqueue ERROR: {e!r}")

    try:
        import autostart
        lines.append(f"autostart: enabled={autostart.is_enabled()}")
    except Exception as e:
        lines.append(f"autostart ERROR: {e!r}")

    try:
        Path(out_path).write_text("\n".join(lines), "utf-8")
    except Exception:
        pass


def _clean_stale_runtime():
    """清理本应用历史崩溃/强杀残留的单文件解包目录，避免堆满系统盘。
    安全约束：只删带本应用 marker 的 _MEI* 目录；跳过当前 _MEIPASS；
    只删 mtime 早于 30 分钟的；先独占改名隔离再删（改名失败=有人占用，跳过）；结果写日志。"""
    import os
    import shutil
    import tempfile
    import time as _t
    marker = "runtime_owner.marker"
    cur = getattr(sys, "_MEIPASS", None)
    cur = os.path.normcase(os.path.abspath(cur)) if cur else None
    now = _t.time()
    removed = skipped = 0
    roots = [tempfile.gettempdir()]
    base = os.path.dirname(os.path.abspath(sys.executable if getattr(sys, "frozen", False) else __file__))
    roots.append(os.path.join(base, ".runtime"))   # 旧版写死解包目录残留
    for root in roots:
        try:
            names = os.listdir(root)
        except OSError:
            continue
        for name in names:
            if not name.startswith("_MEI"):
                continue
            path = os.path.join(root, name)
            if not os.path.isdir(path):
                continue
            if cur and os.path.normcase(os.path.abspath(path)) == cur:
                skipped += 1
                continue
            if not os.path.isfile(os.path.join(path, marker)):
                skipped += 1   # 非本应用（其它 PyInstaller 程序），不动
                continue
            try:
                if now - os.path.getmtime(path) < 1800:
                    skipped += 1   # 太新鲜，可能是活跃/刚启动实例
                    continue
            except OSError:
                skipped += 1
                continue
            iso = path + ".deleting%d" % os.getpid()
            try:
                os.rename(path, iso)   # 独占改名成功才认为无人占用
            except OSError:
                skipped += 1
                continue
            try:
                shutil.rmtree(iso)
                removed += 1
            except OSError:
                logging.warning("清理残留解包目录失败（保留隔离名）：%s", iso)
                skipped += 1
    logging.info("清理历史解包残留：删除 %d 个，跳过 %d 个", removed, skipped)


def main() -> int:
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument("--snapshot", default=None)
    parser.add_argument("--delay", type=float, default=8.0)
    parser.add_argument("--diag", default=None)
    args, _ = parser.parse_known_args()

    setup_logging()
    if args.diag:
        run_diag(args.diag)
        return 0
    if acquire_single_instance() is None:
        logging.info("已有实例在运行，本次启动退出")
        return 0
    threading.Thread(target=_clean_stale_runtime, daemon=True).start()

    app = QApplication(sys.argv)
    app.setQuitOnLastWindowClosed(False)
    app.setApplicationName(config.APP_NAME)

    Controller(app, snapshot_path=args.snapshot, snapshot_delay=args.delay)
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())