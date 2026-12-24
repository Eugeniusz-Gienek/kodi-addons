# Copyright 2026 Eugeniusz-Gienek
# Licensed under the MIT License, see LICENSE.txt
"""What the receiver does with the senders' messages, and what it tells them back.

Follows yt-cast-receiver's YouTubeApp, Player and Playlist (Patrick Kan, MIT License), with the queue taken
as the senders send it (no related-video autoplay). Plain Python and single-threaded: the service calls it
from Kodi's own thread only, the player is anything with the Player methods below.
"""

import json
import time
import uuid

from . import audio
from . import protocol as p


class Player(object):
    """What the receiver needs from a player. Kodi's is in kodi_player; tests use a fake one.

    play() only starts: the player calls Receiver.player_started() once the video plays, or player_failed().
    again: the same video asked for anew after its stream broke, the broken one to go at once.
    """

    def play(self, video_id, position, theme, again=False):
        raise NotImplementedError

    def pause(self):
        raise NotImplementedError

    def resume(self):
        raise NotImplementedError

    def stop(self):
        raise NotImplementedError

    def seek(self, position):
        raise NotImplementedError

    def position(self):
        return 0.0

    def duration(self):
        return 0.0

    def volume(self):
        """(level 0-100, muted)"""
        return 100, False

    def set_volume(self, level, muted):
        raise NotImplementedError

    def stream_broke(self):
        """Whether the stream of the video playing broke (YouTube stopped sending it); asked about every second"""
        return False

    def start_failed(self):
        """Whether the video asked for failed to start; asked about every second while it starts"""
        return False

    def look_ahead(self, video_id):
        """The next video in the queue, for a player that can get it ready while this one plays"""


class Playlist(object):
    def __init__(self):
        self.reset()

    def reset(self):
        self.list_id = None
        self.video_ids = []
        self.current = None  # {"id", "index", "list_id", "ctt", "params", "theme"}

    def update(self, name, data, theme):
        data = data or {}
        if not data.get("listId"):
            self.reset()
            return
        self.list_id = data["listId"]
        self.video_ids = [v for v in (data.get("videoIds") or "").split(",") if v]
        if name == "setPlaylist":
            if data.get("videoId") and data.get("currentIndex") not in (None, ""):
                self.current = {"id": data["videoId"], "index": _int(data["currentIndex"]),
                                "list_id": data["listId"], "ctt": data.get("ctt"), "params": data.get("params"),
                                "theme": theme}
            else:
                self.current = None
        elif self.current:
            if self.current["id"] in self.video_ids:
                # The same video may be in the queue twice: keep the one we're at if it's still there
                index = self.current.get("index")
                if index is None or index >= len(self.video_ids) or self.video_ids[index] != self.current["id"]:
                    index = self.video_ids.index(self.current["id"])
                self.current = dict(self.current, index=index, list_id=data["listId"], params=data.get("params"))
            else:
                self.current = None

    @property
    def has_previous(self):
        return bool(self.current) and (self.current.get("index") or 0) > 0

    @property
    def has_next(self):
        return bool(self.current) and self.current.get("index") is not None and \
            self.current["index"] + 1 < len(self.video_ids)

    def _at(self, index):
        if not 0 <= index < len(self.video_ids):
            return None
        base = self.current or {}
        return {"id": self.video_ids[index], "index": index, "list_id": self.list_id, "ctt": base.get("ctt"),
                "params": base.get("params"), "theme": base.get("theme")}

    def next(self):
        if not self.has_next:
            return None
        self.current = self._at(self.current["index"] + 1)
        return self.current

    def previous(self):
        if not self.has_previous:
            return None
        self.current = self._at(self.current["index"] - 1)
        return self.current


def _int(value, default=0):
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return default


def _bool(value):
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() == "true"


class Sender(object):
    def __init__(self, data):
        self.id = data.get("id")
        self.name = data.get("name") or data.get("clientName") or ""
        self.theme = data.get("theme")
        self.app = data.get("app") or ""
        self.capabilities = (data.get("capabilities") or "").split(",")
        self.user = data.get("user") or ""

    def __repr__(self):
        return "Sender(%r, %r)" % (self.id, self.name)


def parse_senders(payload):
    try:
        devices = json.loads((payload or {}).get("devices") or "[]")
    except ValueError:
        return []
    senders = []
    for d in devices if isinstance(devices, list) else []:
        if isinstance(d, dict) and d.get("type") == "REMOTE_CONTROL" and d.get("id") and \
                (d.get("name") or d.get("clientName")) and d.get("theme") in p.CLIENT_NAMES:
            senders.append(Sender(d))
    return senders


LEAVING_GRACE = 10
RETRY_BACK = 3  # a video asked for again after its stream broke starts this many seconds before where it broke


class Receiver(object):
    """sessions: theme -> session (with .send(messages) and .theme). notify(kind, sender) tells the TV about
    senders coming and going ("connected"/"disconnected"); trouble(kind, cause) about a cast that broke ("broke")
    or didn't start ("start"): "retrying", then "stopped" if the second try fails too; log(message, debug=False).
    One second try per cast, whatever went wrong."""

    def __init__(self, player, sessions, notify=None, log=None, trouble=None):
        self.player = player
        self.sessions = sessions
        self.notify = notify or (lambda kind, sender: None)
        self.trouble = trouble or (lambda kind, cause: None)
        self.log = log or (lambda message, debug=False: None)
        self.playlist = Playlist()
        self.status = p.IDLE
        self.cpn = uuid.uuid4().hex[:16]
        self.active = None  # the theme whose senders are connected
        self.senders = []
        self.away = set()  # senders gone without saying so (their app asleep), not told about when back
        self.leaving = None  # (when, sender): the last sender said goodbye; the video stops unless it's back by then
        self.clock = time.time
        self.starting = set(sessions)  # sessions whose first loungeStatus is still to come
        self._previous = None
        self._loading_at = None
        self._retried = None  # the video asked for again after it broke or didn't start: once per cast
        self._retry_cause = None
        self._asked_position = 0
        self._stopped = None  # (video, position) the receiver stopped after the second try: for Try again

    # State

    def state(self):
        level, muted = self.player.volume()
        playing = self.status in (p.PLAYING, p.PAUSED, p.LOADING)
        return {
            "status": self.status,
            "position": round(self.player.position(), 3) if playing else 0,
            "duration": round(self.player.duration(), 3) if playing else 0,
            "cpn": self.cpn,
            "current": self.playlist.current,
            "volume": (max(0, min(100, int(level))), bool(muted)),
        }

    def _send(self, messages, theme=None):
        session = self.sessions.get(theme or self.active)
        if session is not None and messages:
            session.send(messages)

    def _emit(self, aid=None, previous=None):
        """Tells the senders what changed since the last state sent (yt-cast-receiver's player state event)"""
        if not self.active or not self.senders:
            self._previous = self.state()
            return
        current = self.state()
        previous = previous if previous is not None else self._previous
        self._previous = current
        messages = []
        if previous is None or previous["status"] != current["status"] or \
                previous["position"] != current["position"]:
            messages.append(p.on_state_change(aid, current))
        now_playing_changed = previous is None or _key(previous["current"]) != _key(current["current"])
        if now_playing_changed or (previous is not None and previous["status"] != current["status"] and
                                   previous["status"] != p.PLAYING):
            messages.append(p.now_playing(aid, current))
            messages.append(p.on_has_previous_next_changed(aid, self.playlist.has_previous, self.playlist.has_next))
        if previous is None or previous["volume"] != current["volume"]:
            messages.append(p.on_volume_changed(aid, *current["volume"]))
        self._send(messages)

    def _set_status(self, status, aid=None):
        self.status = status
        self._emit(aid)

    # From DIAL

    def launch(self, theme):
        """A sender pairs by DIAL with this theme: senders of the other one are let go"""
        self._switch(theme)

    def _switch(self, theme):
        if self.active == theme:
            return
        self.leaving = None
        if self.active is not None:
            self.log("switching to %s senders" % p.CLIENT_NAMES.get(theme, theme))
            old = self.active
            gone = list(self.senders)
            self._reset()
            self.senders = []
            for s in gone:
                self.notify("disconnected", s)
            self._send([p.lounge_screen_disconnected()], old)
        self.active = theme

    def _reset(self):
        self.playlist.reset()
        if self.status not in (p.STOPPED, p.IDLE):
            self.player.stop()
        self.status = p.IDLE
        self._previous = None

    # From the sessions

    def handle(self, theme, messages):
        for m in messages:
            try:
                self._handle(theme, m)
            except Exception as e:
                self.log("message %s failed: %r" % (m.name, e))

    def _handle(self, theme, m):
        aid, name, data = m.aid, m.name, m.payload if isinstance(m.payload, dict) else {}
        is_active = theme == self.active
        self.log("%s: %s" % (p.CLIENT_NAMES.get(theme, theme), name), True)
        out = []
        if name == "getNowPlaying":
            out.append(p.now_playing(aid, self.state() if is_active else {"status": p.IDLE}))
        elif name == "loungeStatus":
            out = self._lounge_status(theme, aid, data)
        elif name == "remoteConnected":
            # Older word for the same thing; leaving is only trusted from loungeStatus, which says how it left
            if data.get("id") and (data.get("name") or data.get("clientName")):
                out = self._connected(theme, Sender(dict(data, theme=data.get("theme") or theme)), aid)
        elif name in ("setPlaylist", "updatePlaylist"):
            if not is_active:
                return
            out = self._playlist(theme, aid, name, data)
        elif name == "next":
            if is_active:
                self._next(aid)
        elif name == "previous":
            if is_active:
                self._prev(aid)
        elif name == "pause":
            if is_active and self.status == p.PLAYING:
                self.player.pause()
                self._set_status(p.PAUSED, aid)
        elif name == "play":
            if is_active:
                self._resume(aid)
        elif name == "stopVideo":
            if is_active:
                self._stop(aid)
        elif name == "seekTo":
            if is_active:
                self._seek(_int(data.get("newTime")), aid)
        elif name == "getVolume":
            level, muted = self.state()["volume"]
            out.append(p.on_volume_changed(aid, level, muted))
        elif name == "setVolume":
            if is_active:
                level = max(0, min(100, _int(data.get("volume"), 100)))
                muted = _bool(data.get("muted", False))
                if (level, muted) != self.state()["volume"]:
                    self.player.set_volume(level, muted)
                    self._emit(aid)
        elif name == "setAudioTrack":
            self.log("the phone picked an audio track: %r" % (m.payload,))
            track = audio.track_id_in(m.payload)
            if is_active and track and hasattr(self.player, "set_audio_track"):
                self.player.set_audio_track(track)
        elif name == "setAutoplayMode":
            if is_active:
                out.append(p.on_autoplay_mode_changed(aid))
        if out:
            self._send(out, theme)

    def _lounge_status(self, theme, aid, data):
        senders = parse_senders(data)
        if theme in self.starting:
            # The session's first word: the senders still connected from before
            self.starting.discard(theme)
            if senders and (self.active is None or self.active == theme):
                self.active = theme
                self.senders = senders
                return [p.on_autoplay_mode_changed(aid), p.on_has_previous_next_changed(aid, False, False),
                        p.now_playing(aid, None)]
            return []
        details = {}
        try:
            details = json.loads(data.get("connectionEventDetails") or "{}")
        except ValueError:
            pass
        device = details.get("deviceId") if isinstance(details, dict) else None
        if device:
            coming = next((s for s in senders if s.id == device), None)
            going = None if coming else next((s for s in self.senders if s.id == device), None)
            if coming:
                return self._connected(theme, coming, aid)
            if going:
                self._disconnected(theme, going, explicit=details.get("ui") == "true")
                return []
        if theme != self.active:
            return []
        return [p.on_has_previous_next_changed(aid, self.playlist.has_previous, self.playlist.has_next),
                p.on_autoplay_mode_changed(aid)]

    def _connected(self, theme, sender, aid):
        self._switch(theme)
        if any(s.id == sender.id for s in self.senders):
            return []
        self.log("%s connected (%s)" % (sender.name, p.CLIENT_NAMES.get(theme, theme)))
        self.senders.append(sender)
        if self.leaving is not None:
            # Back within the grace (the YouTube app says goodbye and hello again when its player is minimised)
            self.log("%s is back, carrying on" % sender.name)
            quiet = self.leaving[1].id == sender.id
            self.leaving = None
            if not quiet:
                self.notify("connected", sender)
        elif sender.id in self.away:
            # Back after its app went to sleep or lost the network: no news for the TV
            self.away.discard(sender.id)
        else:
            self.notify("connected", sender)
        state = self.state()
        return [p.on_autoplay_mode_changed(aid),
                p.on_has_previous_next_changed(aid, self.playlist.has_previous, self.playlist.has_next),
                p.now_playing(aid, state), p.on_state_change(aid, state)]

    def _disconnected(self, theme, sender, explicit):
        if theme != self.active:
            return
        self.senders = [s for s in self.senders if s.id != sender.id]
        if not explicit:
            # Its app went to sleep or lost the network: everything stays as it is, for when it's back
            self.log("%s went away" % sender.name)
            self.away.add(sender.id)
            return
        self.away.discard(sender.id)
        if self.senders:
            self.log("%s disconnected" % sender.name)
            self.notify("disconnected", sender)
            return
        # Stop casting: like on a TV, the video stops and the queue goes. Not at once: the YouTube app also says
        # goodbye when its player is swiped down to the small one, and is back a few seconds later.
        self.log("%s disconnected; stopping unless it's back within %d s" % (sender.name, LEAVING_GRACE))
        self.leaving = (self.clock() + LEAVING_GRACE, sender)

    def check(self):
        """Called often (about every second): a goodbye whose grace has run out stops the video, and a stream
        that broke is asked for again, once"""
        if self.leaving is not None and self.clock() >= self.leaving[0]:
            sender = self.leaving[1]
            self.leaving = None
            if not self.senders:
                self.log("%s didn't come back: stopping" % sender.name)
                self.notify("disconnected", sender)
                self._reset()
        if self.status == p.PLAYING and self.player.stream_broke():  # paused: once it plays on
            self._broke()
        elif self.status == p.LOADING and self.player.start_failed():
            self.player_failed(retry=True)

    def _second_try(self, cause, position):
        """Asks for the video once more, if it hasn't been yet: True when it did"""
        video = self.playlist.current
        if not video or self._retried == _key(video):
            return False
        self._retried = _key(video)
        self._retry_cause = cause
        self.trouble("retrying", cause)
        self._play(video, position, again=True)
        return True

    def _broke(self):
        position = max(0, int(self.player.position()) - RETRY_BACK)
        video_id = (self.playlist.current or {}).get("id", "the video")
        self.log("YouTube stopped sending %s at %d s" % (video_id, position))
        if not self._second_try("broke", position):
            self.log("stopping %s: it broke on the second try too" % video_id)
            self._stop()
            self._stopped = (_key(self.playlist.current), position)
            self.trouble("stopped", self._retry_cause or "broke")

    def try_again(self):
        """Try again on the TV, after the receiver stopped a cast: from where it stopped, as a new cast (with a
        second try of its own). Nothing when something else was cast since."""
        stopped, self._stopped = self._stopped, None
        video = self.playlist.current
        if stopped and video and self.status == p.STOPPED and stopped[0] == _key(video):
            self.log("trying %s again, as asked on the TV" % video["id"])
            self._play(video, stopped[1])

    def _playlist(self, theme, aid, name, data):
        before = _key(self.playlist.current)
        had = (self.playlist.has_previous, self.playlist.has_next)
        self.playlist.update(name, data, theme)
        after = self.playlist.current
        if name == "setPlaylist" and after and before and after["id"] == before[0] and \
                self.status in (p.PLAYING, p.PAUSED, p.LOADING):
            # The video that's on already (a phone coming back sends it again): it carries on where it is
            before = _key(after)
        if name == "setPlaylist" and (before != _key(after)):
            if after:
                self._play(after, _int(data.get("currentTime")), aid)
            else:
                self._stop(aid)
            return []
        if name == "updatePlaylist" and not after:
            self._stop(aid)
            return []
        out = [p.now_playing(aid, self.state())]
        if had != (self.playlist.has_previous, self.playlist.has_next):
            out.append(p.on_has_previous_next_changed(aid, self.playlist.has_previous, self.playlist.has_next))
        return out

    # Playing

    def _play(self, video, position, aid=None, again=False):
        self.log("playing %s from %d s" % (video["id"], position))
        self._asked_position = position
        self._stopped = None
        if not again:
            self._retried = None
            self._retry_cause = None
        self._set_status(p.LOADING, aid)
        try:
            if again:
                self.player.play(video["id"], position, video.get("theme") or self.active, again=True)
            else:
                self.player.play(video["id"], position, video.get("theme") or self.active)
        except Exception as e:
            self.log("can't play: %s" % e)
            self._set_status(p.STOPPED, aid)

    def _resume(self, aid=None):
        if self.status == p.PLAYING:
            self._set_status(p.PLAYING, aid)
        elif self.status == p.PAUSED:
            self.player.resume()
            self._set_status(p.PLAYING, aid)
        elif self.playlist.current and self.status != p.LOADING:
            self._play(self.playlist.current, 0, aid)

    def _stop(self, aid=None):
        if self.status in (p.STOPPED, p.IDLE):
            return
        self.player.stop()
        self._set_status(p.STOPPED, aid)

    def _seek(self, position, aid=None):
        if self.status not in (p.PLAYING, p.PAUSED):
            return
        state = self.state()
        self._state_now(dict(state, position=position, status=p.LOADING), aid)
        self.player.seek(position)
        # Kodi's own clock may not have moved yet: the position asked for is the one to show
        self._state_now(dict(state, position=position), aid)

    def _state_now(self, state, aid=None):
        self._previous = state
        if self.active and self.senders:
            self._send([p.on_state_change(aid, state)])

    def _next(self, aid=None):
        video = self.playlist.next()
        if video:
            self._play(video, 0, aid)
        else:
            self._stop(aid)

    def _prev(self, aid=None):
        video = self.playlist.previous()
        if video:
            self._play(video, 0, aid)
        else:
            self._stop(aid)

    # From the player

    def player_started(self):
        """Our video plays"""
        if self.status in (p.LOADING, p.STOPPED, p.PAUSED):
            self._set_status(p.PLAYING)
            if self.playlist.has_next:
                self.player.look_ahead(self.playlist.video_ids[self.playlist.current["index"] + 1])

    def player_failed(self, retry=False):
        """retry: Kodi says it couldn't play it (not just a start that never came), worth a second try"""
        if self.status != p.LOADING:
            return
        self.log("the video didn't start")
        if retry and self._second_try("start", self._asked_position):
            return
        self._set_status(p.STOPPED)
        self._stopped = (_key(self.playlist.current), self._asked_position)
        self.trouble("stopped", self._retry_cause or "start")  # the TV says why

    def player_paused(self):
        if self.status == p.PLAYING:
            self._set_status(p.PAUSED)

    def player_resumed(self):
        if self.status == p.PAUSED:
            self._set_status(p.PLAYING)

    def player_seeked(self, position):
        if self.status in (p.PLAYING, p.PAUSED):
            self._state_now(dict(self.state(), position=round(position, 3)))

    def player_ended(self):
        """Our video played to the end: the next one in the queue, if there is one"""
        if self.status in (p.PLAYING, p.PAUSED):
            video = self.playlist.next()
            if video:
                self._play(video, 0)
            else:
                self._set_status(p.STOPPED)

    def player_stopped(self):
        """Stopped on Kodi, or something else took over the player"""
        if self.status in (p.PLAYING, p.PAUSED, p.LOADING):
            self._set_status(p.STOPPED)

    def volume_changed(self):
        if self.active and self.senders and self._previous and self._previous["volume"] != self.state()["volume"]:
            self._emit()

    def tick(self):
        """Called now and then: keeps the senders' position in step after long stretches of playing"""
        if self.status == p.PLAYING and self.active and self.senders:
            self._emit()


def _key(video):
    if not video:
        return None
    return video.get("id"), video.get("index"), video.get("list_id")
