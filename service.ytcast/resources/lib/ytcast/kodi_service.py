# Copyright 2026 Eugeniusz-Gienek
# Licensed under the MIT License, see LICENSE.txt
"""The service on Kodi's side: Kodi shows up in the YouTube app's cast list, and plays what's cast to it.

Runs while Kodi runs: SSDP and DIAL so the app finds Kodi and can pair, one lounge session each for the YouTube
and YouTube Music apps, and the receiver in between, which plays through the YouTube add-on or Tubed.
"""

import os
import queue
import time
import uuid

import xbmc
import xbmcaddon
import xbmcgui
import xbmcvfs

from . import protocol
from .dial import DialServer
from .kodi_player import KodiPlayer
from .lounge import Session
from .receiver import Receiver
from .ssdp import Ssdp
from .store import Store

ADDON = xbmcaddon.Addon()
ADDON_ID = ADDON.getAddonInfo("id")
DATA = xbmcvfs.translatePath(ADDON.getAddonInfo("profile"))

TICK = 10
NO_YOUTUBE_NOTE_AFTER = 120


class Settings(object):
    def __init__(self):
        addon = xbmcaddon.Addon()
        self.name = addon.getSetting("name").strip() or xbmc.getInfoLabel("System.FriendlyName").strip() or "Kodi"
        self.choice = addon.getSetting("player") or "auto"
        self.audio = addon.getSetting("audio") or "original"
        self.notify = _bool(addon, "notify", True)
        self.port = _int(addon, "port", 8098)
        self.detailed = _bool(addon, "detailed_log", False)


def _bool(addon, key, default):
    try:
        return addon.getSettingBool(key)
    except Exception:
        return default


def _int(addon, key, default):
    try:
        return addon.getSettingInt(key)
    except Exception:
        return default


def text(string_id):
    return ADDON.getLocalizedString(string_id)


def note(message, warning=False, seconds=None):
    xbmcgui.Dialog().notification(ADDON.getAddonInfo("name"), message,
                                  xbmcgui.NOTIFICATION_WARNING if warning else ADDON.getAddonInfo("icon"),
                                  int((seconds or (10 if warning else 6)) * 1000))


class Monitor(xbmc.Monitor):
    def __init__(self, service):
        super(Monitor, self).__init__()
        self.service = service

    def onSettingsChanged(self):
        self.service.settings_changed = True

    def onNotification(self, sender, method, data):
        if method == "Application.OnVolumeChanged" and self.service.receiver:
            self.service.receiver.volume_changed()


class Service(object):
    def __init__(self):
        self.settings = Settings()
        self.settings_changed = False
        self.store = Store(os.path.join(DATA, "state.json"))
        self.inbox = queue.Queue()
        self.monitor = Monitor(self)
        self.player = KodiPlayer(lambda: self.settings.choice, self.cannot_play, self.log,
                                 lambda: self.settings.audio)
        self.receiver = None
        self.sessions = {}
        self.dial = None
        self.ssdp = None
        self.lost_since = None
        self.told_no_youtube = False
        self.uuid = self.store.get("uuid")
        if not self.uuid:
            self.uuid = str(uuid.uuid4())
            self.store.set("uuid", self.uuid)
        self.pid = self.store.get("pid")
        if not self.pid:
            self.pid = str(uuid.uuid4())
            self.store.set("pid", self.pid)
        self.boot_id = int(self.store.get("boot_id", 0)) + 1
        self.store.set("boot_id", self.boot_id)

    def log(self, message, debug=False):
        if debug and not self.settings.detailed:
            return
        xbmc.log("[%s] %s" % (ADDON_ID, message), xbmc.LOGINFO)

    # Pieces

    def start(self):
        s = self.settings
        self.sessions = {}
        for theme in (protocol.YOUTUBE, protocol.MUSIC):
            self.sessions[theme] = Session(theme, s.name, self.store, self.on_messages, self.on_state, self.log)
        self.receiver = Receiver(self.player, self.sessions, self.on_sender, self.log)
        self.player.receiver = self.receiver
        self.dial = DialServer(s.port, self.uuid, self.pid, lambda: self.settings.name, self.launch,
                               lambda: any(x.connected for x in self.sessions.values()), self.log)
        port = self.dial.start()
        self.ssdp = Ssdp(self.uuid, port, self.log, self.boot_id)
        try:
            self.ssdp.start()
        except OSError as e:
            self.log("can't listen on the network (port 1900): %s" % e)
            note(text(30104), True)
            self.ssdp = None
        for session in self.sessions.values():
            session.start()
        self.lost_since = time.time()
        self.log("ready as \"%s\", DIAL on port %d" % (s.name, port))
        if not self.store.get("welcomed"):
            self.store.set("welcomed", True)
            note(text(30100) % s.name, seconds=15)

    def stop(self):
        if self.ssdp:
            self.ssdp.stop()
            self.ssdp = None
        if self.dial:
            self.dial.stop()
            self.dial = None
        for session in self.sessions.values():
            session.stop()
        self.sessions = {}
        if self.receiver:
            self.player.receiver = None
            self.receiver = None
        while not self.inbox.empty():
            self.inbox.get_nowait()

    # From other threads: into the inbox, handled on Kodi's thread

    def on_messages(self, session, messages):
        self.inbox.put(("messages", session.theme, messages))

    def on_state(self, session, connected):
        self.inbox.put(("state", session.theme, connected))

    def launch(self, theme, code):
        """From the DIAL server's thread: a sender pairs. Raises when it can't (the app is told so)."""
        session = self.sessions.get(theme)
        if session is None:
            raise ValueError("unknown sender type %r" % theme)
        self.log("pairing a %s sender" % protocol.CLIENT_NAMES.get(theme, theme))
        self.inbox.put(("launch", theme, None))
        session.register_pairing_code(code)

    # On Kodi's thread

    def on_sender(self, kind, sender):
        if not self.settings.notify:
            return
        note(text(30101 if kind == "connected" else 30102) % sender.name)

    def cannot_play(self, reason, addon_id):
        if reason == "missing":
            title = xbmc.getInfoLabel("System.AddonTitle(%s)" % addon_id) or addon_id
            note(text(30106) % title, True)
        else:
            note(text(30105), True)

    def handle(self, event):
        kind, theme, data = event
        if not self.receiver:
            return
        if kind == "messages":
            self.receiver.handle(theme, data)
        elif kind == "launch":
            self.receiver.launch(theme)
        elif kind == "state":
            if any(x.connected for x in self.sessions.values()):
                self.lost_since = None
                self.told_no_youtube = False
            elif self.lost_since is None:
                self.lost_since = time.time()

    def apply_settings(self):
        self.settings_changed = False
        old = self.settings
        self.settings = Settings()
        if (old.name, old.port) != (self.settings.name, self.settings.port):
            self.log("name or port changed, starting again")
            self.stop()
            self.start()

    def run(self):
        self.start()
        last_tick = last_check = time.time()
        try:
            while not self.monitor.abortRequested():
                if self.settings_changed:
                    self.apply_settings()
                try:
                    while True:
                        self.handle(self.inbox.get_nowait())
                except queue.Empty:
                    pass
                now = time.time()
                if self.receiver and now - last_check >= 1:
                    last_check = now
                    self.receiver.check()
                if now - last_tick >= TICK:
                    last_tick = now
                    self.player.check()
                    if self.receiver:
                        self.receiver.tick()
                    if self.lost_since and not self.told_no_youtube and now - self.lost_since > NO_YOUTUBE_NOTE_AFTER:
                        self.told_no_youtube = True
                        errors = [x.error for x in self.sessions.values() if x.error]
                        self.log("still can't reach YouTube: %s" % (errors[0] if errors else "?"))
                        note(text(30103), True)
                if self.monitor.waitForAbort(0.1):
                    break
        finally:
            self.stop()
