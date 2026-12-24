# Copyright 2026 Eugeniusz-Gienek
# Licensed under the MIT License, see LICENSE.txt
"""Kodi's side: plays through the YouTube add-on, Tubed or yt-dlp, and tells the receiver what Kodi's player does.

The play links for the add-ons are the ones TubeCast (enen92, MIT License) uses. With yt-dlp (its own add-on,
script.module.ytcast.ytdlp), the video is looked up on a thread of the fetcher's, and played from the DASH manifest
it writes, through InputStream Adaptive. Every callback here runs on the service's own thread, as Kodi delivers them
while the service waits in waitForAbort, and so do the lookup results (through the service's inbox), so the
receiver needs no locks.
"""

import importlib
import json
import os
import sys
import threading
import time
from urllib.parse import quote

import xbmc
import xbmcaddon
import xbmcgui
import xbmcvfs

from . import account, audio, watch
from .fetcher import Fetcher

YOUTUBE = "plugin.video.youtube"
TUBED = "plugin.video.tubed"
ENGINE = "script.module.ytcast.ytdlp"
ADAPTIVE = "inputstream.adaptive"
FFMPEG_TOOLS = "tools.ffmpeg-tools"  # LibreELEC's ffmpeg, for saving
START_TIMEOUT = 60


def rpc(method, params=None):
    request = {"jsonrpc": "2.0", "id": 1, "method": method}
    if params is not None:
        request["params"] = params
    try:
        return json.loads(xbmc.executeJSONRPC(json.dumps(request))).get("result")
    except (ValueError, TypeError):
        return None


def has_addon(addon_id):
    return bool(xbmc.getCondVisibility("System.HasAddon(%s)" % addon_id)) and \
        bool(xbmc.getCondVisibility("System.AddonIsEnabled(%s)" % addon_id))


def play_url(addon_id, video_id, position):
    if addon_id == TUBED:
        url = "plugin://%s/?mode=play&video_id=%s" % (TUBED, video_id)
        return url + ("&start_offset=%d" % position if position > 0 else "")
    url = "plugin://%s/play/?video_id=%s" % (YOUTUBE, video_id)
    return url + ("&seek=%d" % position if position > 0 else "")


def video_player_id():
    players = rpc("Player.GetActivePlayers") or []
    for player in players:
        if player.get("type") == "video":
            return player.get("playerid")
    return players[0].get("playerid") if players else None


def audio_streams():
    """(player id, Kodi's audio streams, the current one)"""
    player_id = video_player_id()
    if player_id is None:
        return None, [], {}
    props = rpc("Player.GetProperties", {"playerid": player_id,
                                          "properties": ["audiostreams", "currentaudiostream"]}) or {}
    return player_id, props.get("audiostreams") or [], props.get("currentaudiostream") or {}


def describe(streams):
    return ", ".join("%s:%s %r%s" % (s.get("index"), s.get("language"), s.get("name"),
                                     " original" if s.get("isoriginal") else "") for s in streams)


class KodiPlayer(xbmc.Player):
    """The receiver's Player (receiver.Player lists the methods), on Kodi's player.

    choice() says which add-on to play with: "auto", "youtube" or "tubed". cannot_play(reason, addon) tells
    the TV why a cast can't play ("none" when neither is installed, "missing" when the chosen one isn't)."""

    def __init__(self, choice, cannot_play, log, audio_choice=lambda: "original", log_file=None,
                 youtube_data=None, post=None, quality=lambda: 1080, av1=lambda: False):
        xbmc.Player.__init__(self)
        self.choice = choice
        self.audio_choice = audio_choice
        self.cannot_play = cannot_play
        self.log = log
        self.receiver = None
        self.ours = False  # what plays is a cast
        self.asked_at = None  # when a cast was asked to play (or its lookup came back) and hasn't started yet
        self.attempt = 0  # counts the casts asked for, so a lookup coming back late is known as such
        self.phase = None  # "lookup" while yt-dlp looks the cast up
        self.playing_with = None  # the add-on that plays the cast
        self.post = post or (lambda kind, data: None)
        self.quality = quality
        self.av1 = av1
        self.fetcher = None
        self.engine_made = None
        self.engine_version = None
        self.engine_lock = threading.RLock()
        self.manifest_base = None  # http://127.0.0.1:<port>/manifest/, where the receiver hands Kodi manifests
        self.manifests = {}  # name -> path, for the last few handed to Kodi
        self.again = False
        self.position_asked = 0
        self.watch = watch.StreamWatch(watch.LogTail(log_file))  # Kodi's log, for a stream that broke
        self.youtube_data = youtube_data  # the YouTube add-on's data folder, for whether it's signed in

    # For the receiver

    def addon(self):
        choice = self.choice()
        if choice == "youtube":
            return YOUTUBE if has_addon(YOUTUBE) else None
        if choice == "tubed":
            return TUBED if has_addon(TUBED) else None
        if choice == "ytdlp":
            return ENGINE if has_addon(ENGINE) else None
        if has_addon(ENGINE) and has_addon(ADAPTIVE):  # yt-dlp first (installed only by choice); it plays
            return ENGINE                               # through InputStream Adaptive
        for addon_id in (YOUTUBE, TUBED):
            if has_addon(addon_id):
                return addon_id
        return ENGINE if has_addon(ENGINE) else None

    # yt-dlp

    def engine(self):
        """The yt-dlp engine, from its add-on. Made anew when that add-on was updated: Kodi keeps this service
        running through an update of the add-ons it uses, with their old code loaded"""
        with self.engine_lock:  # the fetcher's thread and the saving one
            return self._engine()

    def _engine(self):
        addon = xbmcaddon.Addon(ENGINE)
        version = addon.getAddonInfo("version")
        if self.engine_made is not None and version == self.engine_version:
            return self.engine_made
        lib = os.path.join(xbmcvfs.translatePath(addon.getAddonInfo("path")), "lib")
        if lib not in sys.path:
            sys.path.insert(0, lib)
        if self.engine_made is not None:
            for name in [n for n in sys.modules if n == "ytcast_ytdlp" or n.startswith("ytcast_ytdlp.")]:
                del sys.modules[name]
            importlib.invalidate_caches()
        module = importlib.import_module("ytcast_ytdlp")
        data = xbmcvfs.translatePath("special://profile/addon_data/%s" % ENGINE)
        made = module.Engine(data, log=lambda message: self.log(message),
                             android=bool(xbmc.getCondVisibility("System.Platform.Android")))
        if self.engine_made is not None:
            self.log("yt-dlp for YouTube Cast Receiver %s in use from now on (was %s)" % (version, self.engine_version))
        self.engine_made, self.engine_version = made, version
        return made

    def saver(self):
        """The yt-dlp add-on's saver, for saving casts into the library (from the saving thread). ffmpeg from
        LibreELEC's ffmpeg tools when they're installed, else from PATH; Kodi told through its own JSON-RPC"""
        engine = self.engine()
        module = importlib.import_module("ytcast_ytdlp.saver")
        data = xbmcvfs.translatePath("special://profile/addon_data/%s" % ENGINE)
        tools = [xbmcvfs.translatePath("special://home/addons/%s/bin" % FFMPEG_TOOLS)]
        return module.Saver(engine, data, log=lambda message: self.log(message), tool_folders=tools,
                            rpc=xbmc.executeJSONRPC)

    def fetch(self):
        if self.fetcher is None:
            self.fetcher = Fetcher(self.engine, self.post, self.log)
        return self.fetcher

    def engine_wanted(self):
        return self.choice() in ("auto", "ytdlp") and has_addon(ENGINE)

    def prepare_engine(self):
        """Gets yt-dlp ready (or newer) ahead of the casts"""
        if self.engine_wanted():
            self.fetch().prepare()

    def setup_progress(self):
        """How far yt-dlp's first fetch is, while a cast waits for it; None otherwise"""
        if self.phase == "lookup" and self.fetcher is not None:
            return self.fetcher.setup
        return None

    def look_ahead(self, video_id):
        """The next video in the queue, looked up while this one plays"""
        if self.playing_with == ENGINE and video_id:
            self.fetch().look_ahead(video_id, self.quality(), self.av1())

    def looked_up(self, data):
        """yt-dlp's answer for the cast asked for (on Kodi's thread): play it, or the start failed"""
        if data.get("attempt") != self.attempt or not self.asked_at or self.phase != "lookup":
            return  # an answer for a cast no longer asked for
        self.phase = None
        if "error" in data or not has_addon(ADAPTIVE):
            self.log("yt-dlp couldn't look %s up: %s" % (data.get("video_id"),
                                                         data.get("error") or "InputStream Adaptive is missing"))
            self.asked_at = None
            self.ours = False
            if self.receiver:
                self.receiver.player_failed(retry=True)
            return
        result = data["result"]
        self.log("yt-dlp found %s%s" % (data.get("video_id"), " (looked up ahead)" if data.get("ahead") else ""), True)
        path = result["path"]
        remote = path.startswith(("http://", "https://"))
        if not remote:
            # InputStream Adaptive reads a manifest only over HTTP: from the receiver's own server, then
            name = os.path.basename(path)
            self.manifests = {k: v for k, v in list(self.manifests.items())[-4:]}
            self.manifests[name] = path
            path = self.manifest_base + quote(name)
        item = xbmcgui.ListItem(path=path)
        item.setMimeType(result["mimetype"])
        item.setContentLookup(False)
        item.setProperty("inputstream", ADAPTIVE)
        if result.get("headers"):
            item.setProperty("inputstream.adaptive.stream_headers", result["headers"])
            if remote:
                item.setProperty("inputstream.adaptive.manifest_headers", result["headers"])
        if self.position_asked > 0 and not result.get("live"):
            item.setProperty("StartOffset", str(self.position_asked))
        try:
            tag = item.getVideoInfoTag()
            tag.setTitle(result.get("title") or "")
            if result.get("artist"):
                tag.setArtists([result["artist"]])
        except AttributeError:
            item.setInfo("video", {"title": result.get("title") or ""})
        if result.get("thumbnail"):
            item.setArt({"thumb": result["thumbnail"], "icon": result["thumbnail"]})
        self.asked_at = time.time()  # Kodi gets its own minute to open it
        self.watch.start(path, self.again)
        xbmc.Player.play(self, path, item)

    def play(self, video_id, position, theme, again=False):
        addon_id = self.addon()
        if not addon_id:
            choice = self.choice()
            self.cannot_play("missing" if choice in ("youtube", "tubed") else "none",
                             TUBED if choice == "tubed" else YOUTUBE)
            raise RuntimeError("no add-on to play with")
        self.attempt += 1
        self.asked_at = time.time()
        self.ours = True
        self.playing_with = addon_id
        if again and self.isPlaying():
            # The broken picture goes now, not once the video is found again
            xbmc.Player.stop(self)
        if addon_id == ENGINE:
            self.phase = "lookup"
            self.watch.stop()
            self.again = again
            self.position_asked = int(position or 0)
            self.log("looking %s up with yt-dlp" % video_id, True)
            self.fetch().look_up(self.attempt, video_id, self.quality(), self.av1())
            return
        self.phase = None
        url = play_url(addon_id, video_id, int(position or 0))
        self.log("asking %s to play %s" % (addon_id, video_id), True)
        self.watch.start(url, again)
        xbmc.Player.play(self, url)

    def pause(self):
        if self.isPlaying() and not xbmc.getCondVisibility("Player.Paused"):
            xbmc.Player.pause(self)

    def resume(self):
        if self.isPlaying() and xbmc.getCondVisibility("Player.Paused"):
            xbmc.Player.pause(self)

    def stop(self):
        was_ours = self.ours
        self.ours = False
        self.asked_at = None
        self.phase = None
        self.watch.stop()
        if was_ours and self.isPlaying():
            xbmc.Player.stop(self)

    def seek(self, position):
        if self.isPlaying():
            self.seekTime(float(position))

    def position(self):
        try:
            return self.getTime() if self.ours and self.isPlaying() else 0.0
        except RuntimeError:
            return 0.0

    def duration(self):
        try:
            return self.getTotalTime() if self.ours and self.isPlaying() else 0.0
        except RuntimeError:
            return 0.0

    def volume(self):
        result = rpc("Application.GetProperties", {"properties": ["volume", "muted"]}) or {}
        return int(result.get("volume", 100)), bool(result.get("muted", False))

    def set_volume(self, level, muted):
        current_level, current_muted = self.volume()
        if level != current_level:
            rpc("Application.SetVolume", {"volume": int(level)})
        if muted != current_muted:
            rpc("Application.SetMute", {"mute": bool(muted)})

    def prefer_original_audio(self):
        """Switches a cast to YouTube's original audio when the add-on started a dub (its own preference)"""
        player_id, streams, current = audio_streams()
        if streams:
            self.log("audio streams: %s; playing %s" % (describe(streams), current.get("index")), True)
        stream = audio.original_stream(streams, current)
        if stream is not None:
            rpc("Player.SetAudioStream", {"playerid": player_id, "stream": stream["index"]})
            self.log("switched to the original audio (%s)" % (stream.get("name") or stream.get("language")))

    def set_audio_track(self, track_id):
        """The phone picked a track (YouTube's id, like "en.4")"""
        player_id, streams, current = audio_streams()
        stream = audio.stream_for_track(streams, track_id,
                                        lambda code: xbmc.convertLanguage(code, xbmc.ISO_639_2))
        if stream is None:
            self.log("no audio stream for track %s among: %s" % (track_id, describe(streams)))
        elif stream.get("index") != current.get("index"):
            rpc("Player.SetAudioStream", {"playerid": player_id, "stream": stream["index"]})
            self.log("audio track %s: %s" % (track_id, stream.get("name") or stream.get("language")))

    def start_failed(self):
        if not self.asked_at or self.phase == "lookup":
            return False  # (Kodi's log is read from when Kodi is asked to play what yt-dlp found)
        try:
            self.watch.poll()
        except Exception as e:
            self.log("reading Kodi's log failed: %s" % e)
            self.watch.stop()
            return False
        if self.watch.start_failed:
            self.asked_at = None
            self.ours = False
            return True
        return False

    def stream_broke(self):
        if not self.ours or self.asked_at:
            return False
        try:
            return self.watch.poll()
        except Exception as e:
            self.log("reading Kodi's log failed: %s" % e)
            self.watch.stop()
            return False

    def sign_in_offer(self):
        """(the YouTube add-on's sign-in address, whether YouTube asked for sign-in) when the cast that broke
        played with the YouTube add-on and it isn't signed in; None otherwise"""
        if self.playing_with != YOUTUBE or not self.youtube_data:
            return None
        version = xbmc.getInfoLabel("System.AddonVersion(%s)" % YOUTUBE)
        if account.signed_in(version, self.youtube_data) is not False:
            return None
        return account.sign_in_url(version), self.watch.sign_in_asked

    def check(self):
        """Called every second: a cast asked to play that never started"""
        if self.asked_at and self.setup_progress() is not None:
            self.asked_at = time.time()  # yt-dlp's first fetch (about 100 MB) takes what it takes
            return
        if self.asked_at and time.time() - self.asked_at > START_TIMEOUT:
            self.log("the video didn't start within %d s" % START_TIMEOUT)
            self.asked_at = None
            self.phase = None
            self.ours = False
            if self.receiver:
                self.receiver.player_failed()

    # Kodi's callbacks

    def onAVStarted(self):
        if self.asked_at:
            self.asked_at = None
            self.ours = True
            if self.audio_choice() == "original":
                try:
                    self.prefer_original_audio()
                except Exception as e:
                    self.log("choosing the audio failed: %s" % e)
            if self.receiver:
                self.receiver.player_started()
        elif self.ours:
            # Something else plays now (started on Kodi itself)
            self.ours = False
            if self.receiver:
                self.receiver.player_stopped()

    def onPlayBackPaused(self):
        if self.ours and not self.asked_at and self.receiver:
            self.receiver.player_paused()

    def onPlayBackResumed(self):
        if self.ours and not self.asked_at and self.receiver:
            self.receiver.player_resumed()

    def onPlayBackSeek(self, time_ms, offset):
        if self.ours and not self.asked_at and self.receiver:
            self.receiver.player_seeked(time_ms / 1000.0)

    def onPlayBackEnded(self):
        if self.asked_at:
            return  # the one before ending as ours starts
        if self.ours:
            self.ours = False
            if self.receiver:
                self.receiver.player_ended()

    def onPlayBackStopped(self):
        if self.asked_at:
            return
        if self.ours:
            self.ours = False
            if self.receiver:
                self.receiver.player_stopped()

    def onPlayBackError(self):
        if self.asked_at:
            self.asked_at = None
            self.phase = None
            self.ours = False
            if self.receiver:
                self.receiver.player_failed(retry=True)
        elif self.ours:
            self.ours = False
            if self.receiver:
                self.receiver.player_stopped()
