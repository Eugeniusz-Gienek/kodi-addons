# Copyright 2026 Eugeniusz-Gienek
# Licensed under the MIT License, see LICENSE.txt
"""The service on Kodi's side: Kodi shows up in the YouTube app's cast list, and plays what's cast to it.

Runs while Kodi runs: SSDP and DIAL so the app finds Kodi and can pair, one lounge session each for the YouTube
and YouTube Music apps, and the receiver in between, which plays through the YouTube add-on or Tubed.
"""

import json
import os
import queue
import threading
import time
import uuid

import xbmc
import xbmcaddon
import xbmcgui
import xbmcvfs

from . import links, premium_login, protocol
from .dial import DialServer
from .kodi_player import ENGINE, FFMPEG_TOOLS, START_TIMEOUT, KodiPlayer, has_addon
from .lounge import Session
from .receiver import Receiver
from .saving import Saving
from .skips import Skips
from .ssdp import Ssdp
from .store import Store

ADDON = xbmcaddon.Addon()
ADDON_ID = ADDON.getAddonInfo("id")
DATA = xbmcvfs.translatePath(ADDON.getAddonInfo("profile"))

TICK = 10
NO_YOUTUBE_NOTE_AFTER = 120
QUESTION_FOR = 60  # seconds the TV's question about a stopped cast stays without an answer
FAILURE_BOX_WAIT = 3
PROGRESS_AFTER = 4  # a cast that takes longer to start gets the progress bar; a second try gets it at once
SAVE_STEPS = {"looking": 30154, "video": 30155, "audio": 30156, "convert": 30157, "repack": 30158,
              "tagging": 30159, "library": 30173, "sent": 30160}
# For remote apps (XBMC.GetInfoLabels of Window(Home).Property(...)), see the README:
#   ytcast.save.queue   JSON {"jobs": [running first, then waiting], "done": [the last finished, newest first],
#                             "login": {"trouble", "since", "message"} when YouTube Premium's sound can't be had}
#   ytcast.save.answer  JSON {"ask", "answer", "id", "ahead"}: what became of a ytcast.save that had "ask"
#   ytcast.saved        the playing cast's file name when it was saved before
#   ytcast.version      this add-on's version, while it runs
#   ytcast.skips        JSON {"files"}: how many videos have an edit list from here, while it runs
#   ytcast.skips.answer JSON {"ask", ...}: what became of a ytcast.skips or ytcast.skips_clear (see skips.py)
# and through JSONRPC.NotifyAll: ytcast.save {"confirmed", "again", "ask", "url", "title"},
# ytcast.save_cancel {"id"}, ytcast.save_move {"id", "position"}, ytcast.skips {"ask", "clips", "all"},
# ytcast.skips_clear {"ask"}
COMMANDS = ("ytcast.save", "ytcast.save_cancel", "ytcast.save_move", "ytcast.skips", "ytcast.skips_clear")
ENGINE_EVERY = 6 * 3600  # how often yt-dlp (when it plays the casts) gets to look for a newer self


class Settings(object):
    def __init__(self):
        addon = xbmcaddon.Addon()
        self.name = addon.getSetting("name").strip() or xbmc.getInfoLabel("System.FriendlyName").strip() or "Kodi"
        self.choice = addon.getSetting("player") or "auto"
        self.audio = addon.getSetting("audio") or "original"
        self.notify = _bool(addon, "notify", True)
        self.quality = _int_text(addon, "quality", 1080)
        self.av1 = _bool(addon, "av1", False)
        self.port = _int(addon, "port", 8098)
        self.detailed = _bool(addon, "detailed_log", False)
        self.save_with = addon.getSetting("save_with") or "box"
        self.library = addon.getSetting("library").strip()
        self.save_quality = _int_text(addon, "save_quality", 2160)
        self.save_hevc = _bool(addon, "save_hevc", True)
        self.mvget = {"url": addon.getSetting("mvget_url").strip(), "user": addon.getSetting("mvget_user").strip(),
                      "password": addon.getSetting("mvget_password")}


def _bool(addon, key, default):
    try:
        return addon.getSettingBool(key)
    except Exception:
        return default


def _int_text(addon, key, default):
    try:
        return int(addon.getSetting(key))
    except (TypeError, ValueError):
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
        else:  # JSONRPC.NotifyAll from the program entry, Kinopilot or anyone: method is Other.<message>
            command = next((c for c in COMMANDS if method.endswith(c)), None)
            if command:
                self.service.inbox.put((command[len("ytcast."):], sender, data))


class Service(object):
    def __init__(self):
        self.settings = Settings()
        self.settings_changed = False
        self.store = Store(os.path.join(DATA, "state.json"))
        self.inbox = queue.Queue()
        self.saving = None  # saving casts into the library, made the first time
        self.save_bar = None
        self.save_bar_last = ("", 0)
        self.save_serial = 0
        self.saved = Store(os.path.join(DATA, "saved.json"))  # video id -> {"file", "library", "at"}
        self.saved_shown = None
        self.skips = None  # what Kodi leaves out of the music videos
        self.cast_shown = None
        self.monitor = Monitor(self)
        self.player = KodiPlayer(lambda: self.settings.choice, self.cannot_play, self.log,
                                 lambda: self.settings.audio,
                                 os.path.join(xbmcvfs.translatePath("special://logpath"), "kodi.log"),
                                 xbmcvfs.translatePath("special://profile/addon_data/plugin.video.youtube"),
                                 post=lambda kind, data: self.inbox.put((kind, None, data)),
                                 quality=lambda: self.settings.quality, av1=lambda: self.settings.av1)
        self.receiver = None
        self.sessions = {}
        self.dial = None
        self.ssdp = None
        self.lost_since = None
        self.told_no_youtube = False
        self.progress = None  # Kodi's small progress bar for a cast starting
        self.progress_for = None  # the start it's for
        self.progress_message = None
        self.progress_shown = None  # (second, message) last shown
        self.next_progress_message = None  # for the second try about to be asked for
        self.login_trouble = None  # what's wrong with the login for YouTube Premium's sound, as remote apps see it
        self.engine_checked = 0  # when yt-dlp last got to get ready or newer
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
        self.receiver = Receiver(self.player, self.sessions, self.on_sender, self.log, self.on_trouble)
        self.player.receiver = self.receiver
        self.dial = DialServer(s.port, self.uuid, self.pid, lambda: self.settings.name, self.launch,
                               lambda: any(x.connected for x in self.sessions.values()), self.log,
                               manifest=lambda name: self.player.manifests.get(name))
        port = self.dial.start()
        self.player.manifest_base = "http://127.0.0.1:%d/manifest/" % port
        self.ssdp = Ssdp(self.uuid, port, self.log, self.boot_id)
        try:
            self.ssdp.start()
        except OSError as e:
            self.log("can't listen on the network (port 1900): %s" % e)
            note(text(30104), True)
            self.ssdp = None
        for session in self.sessions.values():
            session.start()
        xbmcgui.Window(10000).setProperty("ytcast.version", ADDON.getAddonInfo("version"))
        self.skips = Skips(Store(os.path.join(DATA, "skips.json")), xbmcvfs, lambda name, value: xbmcgui.Window(
            10000).setProperty(name, json.dumps(value, separators=(",", ":"))), self.log)
        self.skips.start()
        self.lost_since = time.time()
        self.log("ready as \"%s\", DIAL on port %d" % (s.name, port))
        if not self.store.get("welcomed"):
            self.store.set("welcomed", True)
            note(text(30100) % s.name, seconds=15)

    def stop(self):
        """Everything stops at once, the sessions' goodbyes to YouTube while the rest closes: Kodi waits for all
        of an add-on's threads when it stops it, and kills it after 5 s"""
        self.close_progress()
        if self.saving is not None:
            self.saving.stop()  # a save being made is given up (its downloads tidied away)
        self.close_save_bar()
        self.show_cast(stopping=True)
        xbmcgui.Window(10000).clearProperty("ytcast.save.queue")
        xbmcgui.Window(10000).clearProperty("ytcast.version")
        if self.skips is not None:
            self.skips.stop()
            self.skips = None
        xbmcgui.Window(10000).clearProperty("ytcast.skips")
        stopping = [threading.Thread(target=session.stop, name="ytcast-stop-%s" % theme, daemon=True)
                    for theme, session in self.sessions.items()]
        for thread in stopping:
            thread.start()
        if self.player.fetcher is not None:
            self.player.fetcher.stop()
            self.player.fetcher = None
        if self.ssdp:
            self.ssdp.stop()
            self.ssdp = None
        if self.dial:
            self.dial.stop()
            self.dial = None
        for thread in stopping:
            thread.join(4)
        if self.saving is not None and self.saving.thread is not None:
            self.saving.thread.join(1)
            self.saving = None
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

    def on_trouble(self, kind, cause):
        """A cast broke partway (YouTube stopped sending it) or didn't start: the receiver asks for it again,
        and stops it if that fails too. The TV says so, offering the YouTube add-on's sign-in when it isn't
        signed in. On a thread of its own: Kodi's box takes a moment to come, a question waits for an answer,
        the casts don't."""
        if kind == "retrying":
            # Said on the progress bar, which comes at once for the second try
            self.next_progress_message = text(30107 if cause == "broke" else 30113)
            if cause == "start":
                threading.Thread(target=self.close_failure_box, daemon=True).start()
            return
        offer = None
        if kind == "stopped":
            try:
                offer = self.player.sign_in_offer()
            except Exception as e:
                self.log("can't tell whether the YouTube add-on is signed in: %s" % e)
        threading.Thread(target=self.tell_trouble, args=(kind, cause, offer), daemon=True).start()

    def tell_trouble(self, kind, cause, offer):
        """The cast was stopped: the TV says why, with Try again (often enough YouTube sends it the next time),
        and Sign in when the YouTube add-on isn't signed in"""
        if cause == "start":
            self.close_failure_box()
        stopped = text(30108 if cause == "broke" else 30114)
        name = ADDON.getAddonInfo("name")
        if not offer:
            if xbmcgui.Dialog().yesno(name, stopped, nolabel=text(30118), yeslabel=text(30117),
                                      autoclose=QUESTION_FOR * 1000):
                self.inbox.put(("again", None, None))
            return
        url, asked = offer
        message = "%s[CR][CR]%s" % (stopped, text(30109 if asked else 30110))
        answer = xbmcgui.Dialog().yesnocustom(name, message, text(30117), nolabel=text(30112),
                                              yeslabel=text(30111), autoclose=QUESTION_FOR * 1000)
        if answer == 1:
            self.log("opening the YouTube add-on's sign-in")
            xbmc.executebuiltin("RunPlugin(%s)" % url)
        elif answer == 2:
            self.inbox.put(("again", None, None))

    def update_progress(self, now):
        """While a cast starts slowly, is looked up with yt-dlp, or is asked for again: Kodi shows only its
        spinner, which looks as if it hung. Kodi's small progress bar says what's going on: how far yt-dlp's first
        fetch is, or a countdown to when the receiver gives up."""
        asked = self.player.asked_at
        if not asked:
            self.close_progress()
            return
        if self.player.attempt != self.progress_for:
            self.progress_for = self.player.attempt
            self.progress_shown = None
            self.progress_message = self.next_progress_message
            self.next_progress_message = None
        waited = max(0.0, now - asked)
        setup = self.player.setup_progress()
        looking = self.player.phase == "lookup"
        if not self.progress:
            if waited < PROGRESS_AFTER and not (self.progress_message or looking or setup is not None):
                return
            self.progress = xbmcgui.DialogProgressBG()
            self.progress.create(ADDON.getAddonInfo("name"), self.progress_message or text(30115))
        if setup is not None:
            percent = int(setup * 100) if setup >= 0 else 0
            message = text(30120) + (" %d%%" % percent if setup >= 0 else "")
        else:
            second = int(waited)
            base = self.progress_message or text(30119 if looking else 30115)
            message = "%s %s" % (base, text(30116) % max(0, START_TIMEOUT - second))
            percent = min(100, int(waited * 100 / START_TIMEOUT))
        if (percent, message) == self.progress_shown:
            return
        self.progress_shown = (percent, message)
        self.progress.update(percent, message=message)

    def close_progress(self):
        if self.progress:
            try:
                self.progress.close()
            except Exception:
                pass
            self.progress = None
        self.progress_for = None
        self.progress_message = None
        self.progress_shown = None

    def close_failure_box(self):
        """Kodi's own "Playback failed" box, for the cast that didn't start: the TV says what happens instead"""
        waited = 0.0
        while waited < FAILURE_BOX_WAIT:
            if xbmc.getCondVisibility("Window.IsActive(okdialog)"):
                xbmc.executebuiltin("Dialog.Close(okdialog,true)")
                return
            if self.monitor.waitForAbort(0.1):
                return
            waited += 0.1

    def cannot_play(self, reason, addon_id):
        if reason == "missing" and addon_id == ENGINE:
            self.offer_engine()
        elif reason == "missing":
            title = xbmc.getInfoLabel("System.AddonTitle(%s)" % addon_id) or addon_id
            note(text(30106) % title, True)
        else:
            note(text(30105), True)

    def offer_engine(self):
        """yt-dlp is chosen but not installed: Kodi offers to install its add-on (from this repository)"""
        self.log("yt-dlp is chosen but its add-on isn't installed: offering it")
        xbmc.executebuiltin("InstallAddon(%s)" % ENGINE)

    def engine_news(self, data):
        if data.get("ready"):
            self.log("yt-dlp is ready (%s)" % data.get("runtime"))
            if data.get("first"):
                note(text(30121), seconds=10)
        else:
            self.log("yt-dlp can't get ready: %s" % data.get("error"))
            note(text(30122) % text(30123 if data.get("kind") == "unsupported" else 30124), True)

    def handle(self, event):
        kind, theme, data = event
        if kind in ("save", "save_go", "saving", "save_cancel", "save_move"):
            {"save": self.request_save, "save_go": self.start_saving, "saving": self.saving_news,
             "save_cancel": self.cancel_save, "save_move": self.move_save}[kind](data)
            return
        if kind in ("skips", "skips_clear"):
            if self.skips is not None:
                self.skips.ask(kind, self.command_data(data))
            return
        if kind == "looked_up":
            self.player.looked_up(data)
            return
        if kind == "engine":
            self.engine_news(data)
            return
        if not self.receiver:
            return
        if kind == "messages":
            self.receiver.handle(theme, data)
        elif kind == "launch":
            self.receiver.launch(theme)
        elif kind == "again":
            self.receiver.try_again()
        elif kind == "state":
            if any(x.connected for x in self.sessions.values()):
                self.lost_since = None
                self.told_no_youtube = False
            elif self.lost_since is None:
                self.lost_since = time.time()

    # Saving casts into the library

    def cast_now(self):
        """{"video_id", "title"} of the cast playing now, or None"""
        current = self.receiver.playlist.current if self.receiver else None
        if not current or not self.player.ours or not self.player.isPlaying():
            return None
        title = xbmc.getInfoLabel("VideoPlayer.Title").strip()
        artist = xbmc.getInfoLabel("VideoPlayer.Artist").strip()
        if artist and artist.casefold() not in title.casefold():
            title = "%s - %s" % (artist, title)
        return {"video_id": current["id"], "title": title or current["id"]}

    def show_cast(self, stopping=False):
        """What plays, for remotes: Window(Home).Property(ytcast.video_id) and (ytcast.title), which Kinopilot
        reads (XBMC.GetInfoLabels) to offer Save to library"""
        now = None if stopping else self.cast_now()
        shown = (now["video_id"], now["title"]) if now else None
        home = xbmcgui.Window(10000)
        if shown != self.cast_shown:
            self.cast_shown = shown
            home.setProperty("ytcast.video_id", shown[0] if shown else "")
            home.setProperty("ytcast.title", shown[1] if shown else "")
        saved = (self.saved_as(shown[0]) or "") if shown else ""
        if saved != self.saved_shown:
            self.saved_shown = saved
            home.setProperty("ytcast.saved", saved)

    def saved_as(self, video_id):
        """The file name a video was saved as before, if it still is there (or was saved by mvget, which can't be
        looked at from here)"""
        entry = self.saved.get(video_id)
        if not isinstance(entry, dict) or not entry.get("file"):
            return None
        library = entry.get("library")
        if library and not xbmcvfs.exists(os.path.join(library, entry["file"])):
            return None
        return entry["file"]

    @staticmethod
    def command_data(data):
        try:
            asked = json.loads(data) if isinstance(data, str) and data.strip() else (data or {})
        except ValueError:
            asked = {}
        return asked if isinstance(asked, dict) else {}

    def answer(self, asked, answer, **more):
        """What became of a ytcast.save, for the remote that asked (it sent "ask", any word of its own)"""
        if asked.get("ask"):
            xbmcgui.Window(10000).setProperty("ytcast.save.answer", json.dumps(
                dict(more, ask=str(asked["ask"]), answer=answer), separators=(",", ":")))

    def request_save(self, data):
        """Save to library, asked through JSONRPC.NotifyAll's ytcast.save. data: "url" a link to the YouTube video
        (or its id) and maybe its "title", else it's the playing cast; "confirmed" when the one asking has already
        made sure, "again" when a video saved before is to be saved once more, "ask" to get an answer in
        ytcast.save.answer"""
        asked = self.command_data(data)
        if "url" in asked:
            video = links.video_id(asked["url"])
            if not video:
                self.log("asked to save something that isn't a YouTube video")
                if not asked.get("ask"):  # nobody there who'd say it
                    note(text(30184), True)
                self.answer(asked, "link")
                return
            now = {"video_id": video, "title": links.clean_title(asked.get("title"))}
        else:
            now = self.cast_now()
        if not now:
            note(text(30151))
            self.answer(asked, "nothing")
            return
        waiting = self.saving.find(now["video_id"]) if self.saving else None
        if waiting is not None:
            note(text(30176) % (now["title"] or waiting["title"]))
            self.answer(asked, "duplicate", id=waiting["id"])
            return
        self.save_serial += 1
        now["serial"] = self.save_serial
        self.log("saving %s asked%s" % (now["video_id"], " (confirmed)" if asked.get("confirmed") else ""))
        threading.Thread(target=self.confirm_save, args=(now, asked), daemon=True).start()

    def confirm_save(self, now, asked):
        """On a thread of its own (dialogs wait): Kodi asks, and the library folder is chosen the first time"""
        s = self.settings
        if s.save_with != "mvget" and not has_addon(ENGINE):
            self.answer(asked, "engine")
            self.offer_engine()
            return
        now["title"] = now["title"] or links.look_up_title(now["video_id"]) or now["video_id"]
        before = self.saved_as(now["video_id"])
        if before and not asked.get("again"):
            if "url" in asked and asked.get("ask"):  # asked from elsewhere, maybe nobody's at the TV: it asks there
                self.answer(asked, "saved", file=os.path.splitext(before)[0])
                return
            if not xbmcgui.Dialog().yesno(ADDON.getAddonInfo("name"), text(30177) % before):
                self.answer(asked, "cancelled")
                return
        elif not asked.get("confirmed") and not xbmcgui.Dialog().yesno(ADDON.getAddonInfo("name"),
                                                                       text(30150) % now["title"]):
            self.answer(asked, "cancelled")
            return
        library = s.library
        if s.save_with != "mvget" and not library:
            self.answer(asked, "folder")
            library = xbmcgui.Dialog().browse(0, text(30152), "files")
            if not library:
                self.answer(asked, "cancelled")
                return
            ADDON.setSetting("library", library)
        self.inbox.put(("save_go", None, dict(now, library=library, asked=asked)))

    def start_saving(self, data):
        s = self.settings
        job = {"id": data["serial"], "video_id": data["video_id"], "title": data["title"], "how": s.save_with,
               "library": data.get("library") or s.library, "quality": s.save_quality, "hevc": s.save_hevc,
               "av1": s.av1, "mvget": s.mvget}
        if self.saving is None:
            self.saving = Saving(lambda kind, d: self.inbox.put((kind, None, d)), self.log, self.player.saver)
        same = self.saving.find(job["video_id"])
        if same is not None:  # asked twice while the TV was asking
            self.answer(data.get("asked") or {}, "duplicate", id=same["id"])
            return
        ahead = self.saving.save(job)
        self.answer(data.get("asked") or {}, "queued", id=job["id"], ahead=ahead)
        if ahead:
            note(text(30169) % data["title"])
        else:
            self.save_progress(text(30154) + ": " + job["title"], 0)
        self.publish_queue()

    def cancel_save(self, data):
        """ytcast.save_cancel {"id"}: a waiting save off the queue, the running one given up"""
        asked = self.command_data(data)
        if self.saving is not None and asked.get("id") is not None:
            self.saving.cancel_job(asked["id"])
            self.publish_queue()

    def move_save(self, data):
        """ytcast.save_move {"id", "position"}: a waiting save to that place among the waiting ones (0: next)"""
        asked = self.command_data(data)
        if self.saving is not None and asked.get("id") is not None:
            self.saving.move(asked["id"], asked.get("position") or 0)

    def publish_queue(self):
        """The saves, for remote apps and the program menu: ytcast.save.queue"""
        snap = self.saving.snapshot() if self.saving else {"jobs": [], "done": []}

        def shown(job):
            result = job.get("result") or {}
            fraction = job.get("fraction")
            entry = {"id": job["id"], "video_id": job["video_id"], "title": job.get("title") or "",
                     "state": job.get("state"), "where": job.get("how") or "box"}
            if job.get("state") == "saving":
                entry.update(step=job.get("step") or "looking",
                             percent=-1 if fraction is None else int(fraction * 100))
            if job.get("state") == "done":
                entry.update(file=os.path.splitext(os.path.basename(result.get("file") or ""))[0],
                             sure=bool(result.get("sure")), in_library=result.get("in_library"))
            if job.get("state") == "failed":
                entry["kind"] = job.get("kind") or "other"
            for key in ("message", "at"):
                if job.get(key):
                    entry[key] = job[key]
            return entry
        told = {"jobs": [shown(j) for j in snap["jobs"]], "done": [shown(j) for j in snap["done"]]}
        if self.login_trouble:
            told["login"] = self.login_trouble
        xbmcgui.Window(10000).setProperty("ytcast.save.queue", json.dumps(told, separators=(",", ":")))
        if self.save_bar is not None:  # its heading says how many wait
            self.save_progress(*self.save_bar_last)

    def check_login(self):
        """YouTube Premium's sound: when its login stops working (here, or in a long run over the collection), the TV
        says so, once, and remote apps get to know it for as long as it lasts"""
        try:
            found = premium_login.login()
            state = found.state() if found else {}
        except Exception as e:  # an unreadable file is no reason for the casts to stop
            self.log("can't look at the YouTube login: %s" % e)
            return
        kind, before = state.get("trouble"), self.login_trouble or {}
        if (kind, state.get("since")) == (before.get("trouble"), before.get("since")):
            return
        self.login_trouble = None
        if kind:
            words = "%s %s" % (premium_login.trouble_words(kind), text(30193))
            self.login_trouble = {"trouble": kind, "since": state.get("since"), "message": words}
            self.log("YouTube Premium's sound: %s" % words)
            note(words, True, seconds=15)
        self.publish_queue()

    def save_progress(self, message, percent):
        self.save_bar_last = (message, percent)
        waiting = len(self.saving.waiting) if self.saving else 0
        heading = text(30153) + (" (%s)" % (text(30178) % waiting) if waiting else "")
        if self.save_bar is None:
            self.save_bar = xbmcgui.DialogProgressBG()
            self.save_bar.create(heading, message)
        self.save_bar.update(max(0, min(100, int(percent))), heading, message)

    def close_save_bar(self):
        if self.save_bar is not None:
            try:
                self.save_bar.close()
            except Exception:
                pass
            self.save_bar = None

    def saving_news(self, data):
        job, state = data["job"], data["state"]
        if state == "progress":
            step = data.get("step") or ""
            fraction = data.get("fraction")
            words = (text(30161) % step) if data.get("mvget") else text(SAVE_STEPS.get(step, 30154))
            self.save_progress("%s: %s" % (words, job["title"]), (fraction or 0) * 100)
        elif state in ("done", "failed", "cancelled"):
            if not (self.saving and self.saving.busy()):  # a waiting one taken off leaves the running one's bar
                self.close_save_bar()
            if state == "done":
                r = data["result"]
                shown = os.path.splitext(os.path.basename(r.get("file") or ""))[0] or job["title"]
                if r.get("in_library") is False:
                    message, warning = text(30174) % shown, True
                elif r.get("tagged") is False:
                    message, warning = text(30183) % shown, True
                else:
                    message, warning = text(30162 if r.get("sure") else 30163) % shown, False
                if r.get("kept"):
                    message += " " + text(30164) % r["kept"].upper()
                if r.get("better_sound") or r.get("better_picture"):
                    message += " " + text(30201 if not r.get("better_picture") else 30199 if r.get("better_sound") else 30202)
                elif r.get("login"):
                    message += " " + text(30200) + " " + premium_login.trouble_words(r["login"])
                    warning = True
                note(message, warning, seconds=12 if warning else 10)
                job["message"] = message
                if r.get("file"):
                    self.saved.set(job["video_id"], {"file": os.path.basename(r["file"]), "at": int(time.time()),
                                                     "library": "" if r.get("mvget") else job.get("library") or ""})
                    self.saved_shown = None  # ytcast.saved again at the next look
            elif state == "failed":
                job["message"] = self.saving_failed(data.get("kind"), data.get("error") or "")
        self.publish_queue()

    def saving_failed(self, kind, error):
        """Says what went wrong on the TV (or offers the fix); returns the words, for remote apps"""
        if kind == "ffmpeg":
            if has_addon("repository.libreelec.tv"):
                threading.Thread(target=self.offer_ffmpeg, daemon=True).start()
                return text(30165)
            note(text(30166), True)
            return text(30166)
        message = {"space": 30167, "folder": 30168, "python": 30170, "mvget": 30171}.get(kind, 30172)
        words = text(message) % error if "%s" in text(message) else text(message)
        note(words, True, seconds=12)
        return words

    def offer_ffmpeg(self):
        if xbmcgui.Dialog().yesno(ADDON.getAddonInfo("name"), text(30165)):
            self.log("installing %s for saving" % FFMPEG_TOOLS)
            xbmc.executebuiltin("InstallAddon(%s)" % FFMPEG_TOOLS)

    def apply_settings(self):
        self.settings_changed = False
        old = self.settings
        self.settings = Settings()
        if self.settings.choice != old.choice:
            if self.settings.choice == "ytdlp" and not self.player.engine_wanted():
                self.offer_engine()
            self.engine_checked = 0  # gets ready at the next tick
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
                    self.player.check()
                    self.receiver.check()
                    self.show_cast()
                self.update_progress(now)
                if now - last_tick >= TICK:
                    last_tick = now
                    if now - self.engine_checked >= ENGINE_EVERY and self.player.engine_wanted():
                        self.engine_checked = now
                        self.player.prepare_engine()
                    self.check_login()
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
