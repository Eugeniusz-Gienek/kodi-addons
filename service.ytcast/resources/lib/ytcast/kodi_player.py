# Copyright 2026 Eugeniusz-Gienek
# Licensed under the MIT License, see LICENSE.txt
"""Kodi's side: plays through the YouTube add-on or Tubed, and tells the receiver what Kodi's player does.

The play links are the ones TubeCast (enen92, MIT License) uses. Every callback here runs on the service's own
thread, as Kodi delivers them while the service waits in waitForAbort, so the receiver needs no locks.
"""

import json
import time

import xbmc

from . import account, audio, watch

YOUTUBE = "plugin.video.youtube"
TUBED = "plugin.video.tubed"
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
                 youtube_data=None):
        xbmc.Player.__init__(self)
        self.choice = choice
        self.audio_choice = audio_choice
        self.cannot_play = cannot_play
        self.log = log
        self.receiver = None
        self.ours = False  # what plays is a cast
        self.asked_at = None  # when a cast was asked to play and hasn't started yet
        self.playing_with = None  # the add-on that plays the cast
        self.watch = watch.StreamWatch(watch.LogTail(log_file))  # Kodi's log, for a stream that broke
        self.youtube_data = youtube_data  # the YouTube add-on's data folder, for whether it's signed in

    # For the receiver

    def addon(self):
        choice = self.choice()
        if choice == "youtube":
            return YOUTUBE if has_addon(YOUTUBE) else None
        if choice == "tubed":
            return TUBED if has_addon(TUBED) else None
        for addon_id in (YOUTUBE, TUBED):
            if has_addon(addon_id):
                return addon_id
        return None

    def play(self, video_id, position, theme, again=False):
        addon_id = self.addon()
        if not addon_id:
            choice = self.choice()
            self.cannot_play("missing" if choice in ("youtube", "tubed") else "none",
                             TUBED if choice == "tubed" else YOUTUBE)
            raise RuntimeError("no add-on to play with")
        url = play_url(addon_id, video_id, int(position or 0))
        self.log("asking %s to play %s" % (addon_id, video_id), True)
        self.asked_at = time.time()
        self.ours = True
        self.playing_with = addon_id
        self.watch.start(url, again)
        if again and self.isPlaying():
            # The broken picture goes now, not once the add-on has found the video again
            xbmc.Player.stop(self)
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
        if not self.asked_at:
            return False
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
        if self.asked_at and time.time() - self.asked_at > START_TIMEOUT:
            self.log("the video didn't start within %d s" % START_TIMEOUT)
            self.asked_at = None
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
            self.ours = False
            if self.receiver:
                self.receiver.player_failed(retry=True)
        elif self.ours:
            self.ours = False
            if self.receiver:
                self.receiver.player_stopped()
