"""Lightweight Kodi background service for double-tap Up/Down video skipping.

Listens for NotifyAll(plugin.video.cumination, dpad_up|dpad_down) events from
special://userdata/keymaps/cumination_skip.xml while a Cumination video is
playing in fullscreen:
  - Double-press Up (within 0.6s)   -> Next video in current list (or Previous if swapped)
  - Double-press Down (within 0.6s) -> Previous video in current list (or Next if swapped)
  - Single-press Up/Down            -> Standard Kodi BigStepForward / BigStepBack
  - Non-Cumination video            -> Standard Kodi BigStepForward / BigStepBack immediately
"""

import os
import threading
import time

try:
    from http.cookiejar import LWPCookieJar
except ImportError:
    LWPCookieJar = None

try:
    from kodi_six import xbmc, xbmcaddon, xbmcgui, xbmcvfs
except ImportError:
    import xbmc
    import xbmcaddon
    import xbmcgui
    import xbmcvfs

from resources.lib import play_queue

DOUBLE_TAP_WINDOW = 0.6
ADDON_ID = "plugin.video.cumination"


class DoubleTapDetector(object):
    """Distinguishes single-press vs double-press within `window_sec`."""

    def __init__(self, on_single, on_double, window_sec=DOUBLE_TAP_WINDOW):
        self._on_single = on_single
        self._on_double = on_double
        self._window = window_sec
        self._lock = threading.Lock()
        self._last_dir = None
        self._last_time = 0.0
        self._timer = None

    def press(self, direction):
        fire_double = False
        with self._lock:
            now = time.monotonic()
            if self._last_dir == direction and (now - self._last_time) <= self._window:
                if self._timer is not None:
                    self._timer.cancel()
                    self._timer = None
                self._last_dir = None
                self._last_time = 0.0
                fire_double = True
            else:
                if self._timer is not None:
                    self._timer.cancel()
                    self._timer = None
                self._last_dir = direction
                self._last_time = now
                t = threading.Timer(self._window, self._expire, args=(direction,))
                t.daemon = True
                self._timer = t
                t.start()

        if fire_double:
            self._on_double(direction)

    def _expire(self, direction):
        fire = False
        with self._lock:
            if self._last_dir == direction:
                self._last_dir = None
                self._last_time = 0.0
                self._timer = None
                fire = True
        if fire:
            self._on_single(direction)

    def cancel(self):
        with self._lock:
            if self._timer is not None:
                self._timer.cancel()
                self._timer = None
            self._last_dir = None
            self._last_time = 0.0


def _translate_path(path):
    fn = getattr(xbmcvfs, "translatePath", None) or getattr(xbmc, "translatePath")
    return fn(path)


def _sync_keymap_from_settings():
    addon = xbmcaddon.Addon(ADDON_ID)
    enabled = addon.getSetting("dpad_skip_enabled") != "false"
    keymaps_dir = _translate_path("special://userdata/keymaps")
    try:
        changed = play_queue.sync_keymap(keymaps_dir, enabled)
        if changed:
            xbmc.executebuiltin("Action(reloadkeymaps)")
    except Exception as e:
        xbmc.log("@@@@Cumination service keymap error: {}".format(e), xbmc.LOGWARNING)


class _CuminationPlayer(xbmc.Player):
    def _clear_if_not_skipping(self):
        win = xbmcgui.Window(10000)
        if win.getProperty("cumination.skipping") != "true":
            win.clearProperty("cumination.playing")

    def onPlayBackStopped(self):
        self._clear_if_not_skipping()

    def onPlayBackEnded(self):
        self._clear_if_not_skipping()

    def onPlayBackError(self):
        self._clear_if_not_skipping()


class CuminationMonitor(xbmc.Monitor):
    def __init__(self):
        super(CuminationMonitor, self).__init__()
        self._player = _CuminationPlayer()
        self._detector = DoubleTapDetector(
            on_single=self._handle_single,
            on_double=self._handle_double,
        )
        self._prefetch = self._init_prefetch_worker()

    def _init_prefetch_worker(self):
        try:
            from resources.lib import prefetch
            addon = xbmcaddon.Addon(ADDON_ID)
            profile_dir = _translate_path(addon.getAddonInfo("profile"))
            cache_dir = prefetch.default_cache_dir(profile_dir)
            cookie_path = os.path.join(profile_dir, "cookies.lwp")
            ua = (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/126.0.0.0 Safari/537.36"
            )

            def _load_cookies():
                if LWPCookieJar is None or not os.path.isfile(cookie_path):
                    return None
                try:
                    jar = LWPCookieJar(cookie_path)
                    jar.load(ignore_discard=True)
                    return jar
                except Exception:
                    return None

            return prefetch.PrefetchWorker(
                cache_dir=cache_dir,
                user_agent=ua,
                is_playing_cb=self._player.isPlayingVideo,
                abort_cb=self.abortRequested,
                cookie_loader=_load_cookies,
            )
        except Exception as e:
            xbmc.log("@@@@Cumination service prefetch init error: {}".format(e), xbmc.LOGWARNING)
            return None

    def _is_cumination_playing(self):
        win = xbmcgui.Window(10000)
        return win.getProperty("cumination.playing") == "true" and self._player.isPlayingVideo()

    def _handle_single(self, direction):
        if self.abortRequested() or not self._player.isPlayingVideo():
            return
        action = "BigStepForward" if direction == "up" else "BigStepBack"
        xbmc.executebuiltin("Action({})".format(action))

    def _handle_double(self, direction):
        if self.abortRequested():
            return
        addon = xbmcaddon.Addon(ADDON_ID)
        if addon.getSetting("dpad_skip_enabled") == "false":
            self._handle_single(direction)
            return
        swap = addon.getSetting("dpad_skip_swap") == "true"
        if direction == "up":
            offset = -1 if swap else 1
        else:
            offset = 1 if swap else -1
        xbmc.executebuiltin(
            "RunPlugin(plugin://{}/?mode=utils.playQueueOffset&offset={})".format(ADDON_ID, offset)
        )

    def onSettingsChanged(self):
        _sync_keymap_from_settings()

    def onNotification(self, sender, method, data):
        if sender != ADDON_ID:
            return
        if method == "Other.prefetch_next":
            if self._prefetch is not None:
                self._prefetch.trigger_from_disk()
            return
        if method == "Other.dpad_up":
            direction = "up"
        elif method == "Other.dpad_down":
            direction = "down"
        else:
            return

        addon = xbmcaddon.Addon(ADDON_ID)
        if addon.getSetting("dpad_skip_enabled") == "false" or not self._is_cumination_playing():
            self._handle_single(direction)
            return

        self._detector.press(direction)

    def shutdown(self):
        self._detector.cancel()
        if self._prefetch is not None:
            self._prefetch.stop()


def _start_maintenance_thread(monitor):
    def _worker():
        try:
            from resources.lib import maintenance
            # Wait 2 minutes after Kodi startup so boot/UI loading is completely unaffected
            if monitor.waitForAbort(maintenance.STARTUP_DELAY_SEC):
                return
            addon = xbmcaddon.Addon(ADDON_ID)
            profile_dir = _translate_path(addon.getAddonInfo("profile"))
            temp_dir = _translate_path("special://temp")
            commoncache_path = os.path.join(temp_dir, "commoncache.db")
            db_dir = _translate_path("special://database")
            kodiver = float(xbmcaddon.Addon("xbmc.addon").getAddonInfo("version")[:4])
            textures_db = os.path.join(db_dir, "Textures14.db" if kodiver > 21.3 else "Textures13.db")
            thumbnails_dir = _translate_path("special://thumbnails")
            favorites_db = os.path.join(profile_dir, "favorites.db")

            while not monitor.abortRequested():
                if not monitor._player.isPlayingVideo():
                    maintenance.run_if_due(
                        profile_dir=profile_dir,
                        commoncache_path=commoncache_path,
                        textures_db=textures_db,
                        thumbnails_dir=thumbnails_dir,
                        favorites_db=favorites_db,
                        is_playing_cb=monitor._player.isPlayingVideo,
                        abort_cb=monitor.abortRequested,
                        log_cb=lambda msg: xbmc.log("@@@@Cumination maintenance: {}".format(msg), xbmc.LOGINFO),
                    )
                # Re-check every 12 hours if Kodi stays open
                if monitor.waitForAbort(12 * 3600):
                    return
        except Exception as e:
            xbmc.log("@@@@Cumination service maintenance error: {}".format(e), xbmc.LOGWARNING)

    t = threading.Thread(target=_worker, name="CuminationMaintenance")
    t.daemon = True
    t.start()
    return t


def run():
    _sync_keymap_from_settings()
    proxy = None
    try:
        from resources.lib import mega_proxy
        proxy = mega_proxy.MegaProxyServer()
        proxy.start()
    except Exception as e:
        xbmc.log("@@@@Cumination service mega proxy error: {}".format(e), xbmc.LOGWARNING)
    monitor = CuminationMonitor()
    _start_maintenance_thread(monitor)
    try:
        while not monitor.abortRequested():
            if monitor.waitForAbort(10):
                break
    finally:
        monitor.shutdown()
        if proxy is not None:
            proxy.stop()


if __name__ == "__main__":
    run()
