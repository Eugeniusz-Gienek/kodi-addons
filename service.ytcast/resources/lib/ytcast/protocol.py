# Copyright 2026 Eugeniusz-Gienek
# Licensed under the MIT License, see LICENSE.txt
"""The YouTube "lounge" protocol: its addresses, the parameters every call carries, and its messages.

Ported from yt-cast-receiver (BindParams, Message) by Patrick Kan, MIT License.
"""

import json
import random
import uuid
from urllib.parse import urlencode

BASE = "https://www.youtube.com"
GENERATE_SCREEN_ID = BASE + "/api/lounge/pairing/generate_screen_id"
GET_LOUNGE_TOKEN_BATCH = BASE + "/api/lounge/pairing/get_lounge_token_batch"
REGISTER_PAIRING_CODE = BASE + "/api/lounge/pairing/register_pairing_code"
GET_PAIRING_CODE = BASE + "/api/lounge/pairing/get_pairing_code?ctx=pair"
BIND = BASE + "/api/lounge/bc/bind"

SCREEN_APP = "ytcr"

# The two kinds of sender: the YouTube app, and YouTube Music
YOUTUBE, MUSIC = "cl", "m"
CLIENT_NAMES = {YOUTUBE: "YouTube", MUSIC: "YouTube Music"}

# Player states as the senders know them
IDLE, PLAYING, PAUSED, LOADING, STOPPED = -1, 1, 2, 3, 4

AUTOPLAY_UNSUPPORTED = "UNSUPPORTED"


def text(value):
    """A value as the senders expect it in a form: true/false, numbers as written"""
    if isinstance(value, bool):
        return "true" if value else "false"
    if value is None:
        return ""
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value)


class Message(object):
    def __init__(self, name, payload=None, aid=None):
        self.name = name
        self.payload = payload if payload is not None else {}
        self.aid = aid

    def __repr__(self):
        return "Message(%r, %r, aid=%r)" % (self.name, self.payload, self.aid)


class StreamParser(object):
    """Messages from the server's stream as it comes in.

    The stream is a series of chunks, each a length line and then a JSON array of [AID, [name, values...]]
    entries, which can itself run over several lines. Here a chunk counts as complete once its array parses,
    so pieces of any size can be fed and the length's unit doesn't matter.
    """

    _decoder = json.JSONDecoder()

    def __init__(self):
        self.pending = ""

    def feed(self, text):
        self.pending += text
        found = []
        while True:
            data = self.pending.lstrip()
            if not data:
                self.pending = ""
                break
            start = 0
            if data[0].isdigit():
                newline = data.find("\n")
                if newline < 0:
                    break  # the length line isn't all here yet
                start = newline + 1
            rest = data[start:].lstrip()
            if not rest:
                break
            if rest[0] != "[":
                # Not something we know: skip a line rather than get stuck on it
                newline = data.find("\n", start)
                self.pending = data[newline + 1:] if newline >= 0 else ""
                continue
            try:
                value, end = self._decoder.raw_decode(rest)
            except ValueError:
                break  # the array isn't complete yet
            self.pending = rest[end:]
            found.extend(_entries(value))
        return found


def _entries(value):
    found = []
    if not isinstance(value, list):
        return found
    for entry in value:
        if not (isinstance(entry, list) and len(entry) == 2 and isinstance(entry[1], list) and entry[1]):
            continue
        aid, body = entry
        name, values = body[0], body[1:]
        if not isinstance(name, str):
            continue
        if not values:
            payload = None
        elif len(values) == 1:
            payload = values[0]
        else:
            payload = values
        found.append(Message(name, payload, aid if isinstance(aid, int) else None))
    return found


def parse_body(text):
    """All messages in a complete response"""
    return StreamParser().feed(text)


def send_payload(messages, ofs):
    """The form for sending messages: count, ofs, then reqN__sc (the name) and reqN_key for each value"""
    data = {"count": str(len(messages)), "ofs": str(ofs)}
    for n, message in enumerate(messages):
        prefix = "req%d_" % n
        data[prefix + "_sc"] = message.name
        for key, value in (message.payload or {}).items():
            data[prefix + key] = text(value)
    return data


DEVICE_INFO = {
    "year": 0,
    "os": "Windows",
    "osVersion": "10.0",
    "chipset": "",
    "clientName": "TVHTML5",
    "dialAdditionalDataSupportLevel": "unsupported",
    "mdxDialServerType": "MDX_DIAL_SERVER_TYPE_UNKNOWN",
}


class BindParams(object):
    """What every call to the bind address carries; SID, gsessionid and AID come from the server"""

    def __init__(self, theme, device_id, screen_name, screen_app=SCREEN_APP, brand="Kodi", model="Kodi"):
        self.device = "LOUNGE_SCREEN"
        self.id = device_id
        self.name = screen_name
        self.app = screen_app
        self.theme = theme
        self.capabilities = "dsp,mic,dpa,ntb"
        self.cst = "m"
        self.mdx_version = 2
        self.ver = 8
        self.v = 2
        self.device_info = dict(DEVICE_INFO, brand=brand, model=model)
        self.cver = 1
        self.t = 1
        self.lounge_token = None
        self.screen_secret = None
        self.sid = None
        self.gsessionid = None
        self.rid = self._new_rid()
        self.aid = 3

    @staticmethod
    def _new_rid():
        return random.randint(41000, 49999)

    @staticmethod
    def _zx():
        return uuid.uuid4().hex[:12]

    def reset(self):
        self.sid = None
        self.lounge_token = None
        self.gsessionid = None
        self.rid = self._new_rid()
        self.aid = 3

    def update(self, messages):
        """The session's ids from the server's messages, and the last message number seen"""
        for m in messages:
            if m.name == "c" and isinstance(m.payload, list) and m.payload:
                self.sid = m.payload[0]
            elif m.name == "S":
                self.gsessionid = m.payload
            if m.aid:
                self.aid = max(self.aid, m.aid)

    def missing(self, kind):
        missing = []
        if not self.lounge_token:
            missing.append("loungeIdToken")
        if kind in ("send", "rpc"):
            if not self.sid:
                missing.append("SID")
            if not self.gsessionid:
                missing.append("gsessionid")
        return missing

    def _common(self):
        return [
            ("device", self.device), ("id", self.id), ("obfuscatedGaiaId", ""), ("name", self.name),
            ("app", self.app), ("theme", self.theme), ("capabilities", self.capabilities), ("cst", self.cst),
            ("mdxVersion", self.mdx_version), ("loungeIdToken", self.lounge_token), ("VER", self.ver),
            ("v", self.v), ("zx", self._zx()), ("t", self.t),
        ] + ([("screenIdSecret", self.screen_secret), ("enforce_screen_id_secret_validation", "true")]
             if self.screen_secret else [])

    def query(self, kind, aid=None):
        """kind: "init" (starting the session), "send" (sending messages) or "rpc" (listening)"""
        missing = self.missing(kind)
        if missing:
            raise ValueError("missing " + ", ".join(missing))
        params = self._common()
        if kind == "init":
            params += [("deviceInfo", json.dumps(self.device_info, separators=(",", ":"))), ("RID", self.rid),
                       ("CVER", self.cver)]
            self.rid += 1
        elif kind == "send":
            self.aid = max(aid, self.aid) if aid and self.aid else (aid or self.aid)
            params += [("deviceInfo", json.dumps(self.device_info, separators=(",", ":"))), ("SID", self.sid),
                       ("RID", self.rid), ("AID", self.aid), ("gsessionid", self.gsessionid)]
            if not aid:
                self.aid += 1
            self.rid += 1
        elif kind == "rpc":
            params += [("RID", "rpc"), ("SID", self.sid), ("CI", 0), ("AID", self.aid),
                       ("gsessionid", self.gsessionid), ("TYPE", "xmlhttp")]
        else:
            raise ValueError(kind)
        return urlencode([(k, text(v)) for k, v in params])


# What the receiver tells the senders


def now_playing(aid, state):
    payload = {}
    state = state or {}
    current = state.get("current")
    if current:
        payload.update(currentTime=state["position"], duration=state["duration"], cpn=state["cpn"],
                       loadedTime=0, videoId=current["id"], state=state["status"], seekableStartTime=0,
                       seekableEndTime=state["duration"])
        if current.get("list_id"):
            payload["listId"] = current["list_id"]
        if current.get("index") is not None:
            payload["currentIndex"] = current["index"]
        if current.get("ctt"):
            payload["ctt"] = current["ctt"]
        if current.get("params"):
            payload["params"] = current["params"]
    if state.get("status") in (PLAYING, PAUSED, LOADING):
        payload["loadedTime"] = state.get("duration", 0)
    return Message("nowPlaying", payload, aid)


def on_state_change(aid, state):
    payload = {"state": state["status"], "currentTime": state["position"], "duration": state["duration"],
               "loadedTime": 0, "seekableStartTime": 0, "seekableEndTime": state["duration"], "cpn": state["cpn"]}
    if state["status"] in (PLAYING, PAUSED, LOADING):
        payload["loadedTime"] = state["duration"]
    return Message("onStateChange", payload, aid)


def on_volume_changed(aid, level, muted):
    return Message("onVolumeChanged", {"volume": level, "muted": muted}, aid)


def on_autoplay_mode_changed(aid, mode=AUTOPLAY_UNSUPPORTED):
    return Message("onAutoplayModeChanged", {"autoplayMode": mode}, aid)


def on_has_previous_next_changed(aid, has_previous, has_next):
    return Message("onHasPreviousNextChanged", {"hasPrevious": has_previous, "hasNext": has_next}, aid)


def autoplay_up_next(aid, video_id=None):
    return Message("autoplayUpNext", {"videoId": video_id} if video_id else {}, aid)


def lounge_screen_disconnected():
    return Message("loungeScreenDisconnected", {}, None)
