# Copyright 2026 Eugeniusz-Gienek
# Licensed under the MIT License, see service.ytcast/LICENSE.txt
import http.client
import json
import os
import re
import socket
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from socketserver import ThreadingMixIn
from urllib.parse import parse_qs, urlsplit

ADDON = os.path.join(os.path.dirname(__file__), "..", "service.ytcast")
sys.path.insert(0, os.path.join(ADDON, "resources", "lib"))
from ytcast import protocol as p  # noqa: E402
from ytcast import account, audio, dial, lounge, receiver, ssdp, store, watch  # noqa: E402


# Protocol


class ProtocolTest(unittest.TestCase):
    BODY = ('461\n[[0,["c","cid","",8]\n]\n,[1,["S","gsid"]]\n,[2,["loungeStatus",{"devices":"[{\\"app\\":\\"x\\"}]",'
            '"connectionEventDetails":"{\\"deviceId\\":\\"id\\"}"}]]\n,[3,["getNowPlaying"]]\n]\n')

    def test_whole_body(self):
        found = p.parse_body(self.BODY)
        self.assertEqual([m.name for m in found], ["c", "S", "loungeStatus", "getNowPlaying"])
        self.assertEqual(found[0].payload, ["cid", "", 8])
        self.assertEqual(found[1].payload, "gsid")
        self.assertEqual(found[2].aid, 2)
        self.assertEqual(json.loads(found[2].payload["devices"]), [{"app": "x"}])

    def test_stream_in_any_pieces(self):
        stream = self.BODY + '20\n[[4,["noop"]]\n]\n' + self.BODY.replace("[0,", "[5,")
        for size in (1, 3, 7, 50, 1000):
            parser = p.StreamParser()
            found = []
            for i in range(0, len(stream), size):
                found += parser.feed(stream[i:i + size])
            self.assertEqual(len(found), 9, size)
            self.assertEqual(found[4].name, "noop")
            self.assertEqual(found[5].aid, 5)
            self.assertEqual(parser.pending, "")

    def test_text_in_values_with_brackets(self):
        body = '50\n[[7,["setPlaylist",{"listId":"RQ]]x","videoIds":"a,b"}]]]\n'
        found = p.parse_body(body)
        self.assertEqual(found[0].payload["listId"], "RQ]]x")

    def test_bind_params(self):
        b = p.BindParams("cl", "dev-1", "Living room")
        with self.assertRaises(ValueError):
            b.query("init")
        b.lounge_token = "tok"
        q = parse_qs(b.query("init"))
        self.assertEqual(q["device"], ["LOUNGE_SCREEN"])
        self.assertEqual(q["theme"], ["cl"])
        self.assertEqual(q["capabilities"], ["dsp,mic,dpa,ntb"])
        self.assertEqual(q["CVER"], ["1"])
        self.assertEqual(q["mdxVersion"], ["2"])
        self.assertIn("deviceInfo", q)
        self.assertEqual(json.loads(q["deviceInfo"][0])["clientName"], "TVHTML5")
        rid = int(q["RID"][0])
        with self.assertRaises(ValueError):
            b.query("rpc")
        b.update([p.Message("c", ["sid", "", 8], 0), p.Message("S", "gs", 1), p.Message("x", {}, 9)])
        q = parse_qs(b.query("rpc"))
        self.assertEqual((q["RID"], q["SID"], q["gsessionid"], q["CI"], q["TYPE"], q["AID"]),
                         (["rpc"], ["sid"], ["gs"], ["0"], ["xmlhttp"], ["9"]))
        q = parse_qs(b.query("send"))
        self.assertEqual(int(q["RID"][0]), rid + 1)
        self.assertEqual(q["AID"], ["9"])
        self.assertNotEqual(parse_qs(b.query("send"))["zx"], q["zx"])

    def test_send_payload(self):
        form = p.send_payload([p.on_volume_changed(3, 40, False), p.Message("nowPlaying", {})], 5)
        self.assertEqual(form, {"count": "2", "ofs": "5", "req0__sc": "onVolumeChanged", "req0_volume": "40",
                                "req0_muted": "false", "req1__sc": "nowPlaying"})

    def test_now_playing(self):
        state = {"status": p.PLAYING, "position": 12.5, "duration": 100.0, "cpn": "c",
                 "current": {"id": "vid", "index": 1, "list_id": "L", "ctt": "t", "params": None}}
        m = p.now_playing(1, state)
        self.assertEqual(m.payload["videoId"], "vid")
        self.assertEqual(m.payload["currentIndex"], 1)
        self.assertEqual(m.payload["loadedTime"], 100.0)
        self.assertNotIn("params", m.payload)
        self.assertEqual(p.now_playing(1, None).payload, {})


# Audio


class AudioTest(unittest.TestCase):
    DUB = {"index": 0, "language": "pol", "name": "Polish (auto-dubbed) (OPUS)", "codec": "opus", "isoriginal": False}
    ORIGINAL = {"index": 1, "language": "eng", "name": "English original (OPUS)", "codec": "opus", "isoriginal": True}
    ORIGINAL_AAC = {"index": 2, "language": "eng", "name": "English original (AAC)", "codec": "aac", "isoriginal": True}

    def test_original_stream(self):
        streams = [self.DUB, self.ORIGINAL_AAC, self.ORIGINAL]
        self.assertEqual(audio.original_stream(streams, self.DUB), self.ORIGINAL)  # same codec first
        self.assertIsNone(audio.original_stream(streams, self.ORIGINAL))  # already the original
        self.assertIsNone(audio.original_stream([self.DUB], self.DUB))  # nothing else to play
        unmarked = dict(self.ORIGINAL, isoriginal=False)
        self.assertIsNone(audio.original_stream([self.DUB, unmarked], self.DUB))  # nothing marked: left alone

    def test_track_from_the_phone(self):
        self.assertEqual(audio.track_id_in({"audioTrackId": "en.4", "videoId": "dQw4w9WgXcQ"}), "en.4")
        self.assertIsNone(audio.track_id_in({"videoId": "dQw4w9WgXcQ"}))
        streams = [self.DUB, self.ORIGINAL]
        to3 = {"en": "eng", "pl": "pol"}.get
        self.assertEqual(audio.stream_for_track(streams, "en.4", to3), self.ORIGINAL)
        self.assertEqual(audio.stream_for_track(streams, "pl.10", to3), self.DUB)
        self.assertEqual(audio.stream_for_track(streams, "pl-PL.10", to3), self.DUB)
        self.assertIsNone(audio.stream_for_track(streams, "de.10", to3))
        self.assertIsNone(audio.stream_for_track(streams, "nonsense", to3))


# Receiver


class FakePlayer(receiver.Player):
    def __init__(self):
        self.calls = []
        self.level, self.muted = 50, False
        self.pos = 0.0
        self.broke = False
        self.didnt_start = False

    def play(self, video_id, position, theme, again=False):
        self.calls.append(("play again" if again else "play", video_id, position, theme))
        self.broke = self.didnt_start = False

    def stream_broke(self):
        return self.broke

    def start_failed(self):
        return self.didnt_start

    def pause(self):
        self.calls.append(("pause",))

    def resume(self):
        self.calls.append(("resume",))

    def stop(self):
        self.calls.append(("stop",))

    def seek(self, position):
        self.calls.append(("seek", position))

    def position(self):
        return self.pos

    def duration(self):
        return 200.0

    def volume(self):
        return self.level, self.muted

    def set_volume(self, level, muted):
        self.level, self.muted = level, muted
        self.calls.append(("volume", level, muted))


class FakeSession(object):
    def __init__(self, theme):
        self.theme = theme
        self.sent = []

    def send(self, messages):
        self.sent.extend(messages)

    def names(self):
        names = [m.name for m in self.sent]
        self.sent = []
        return names


def device(sender_id, name="Phone", theme="cl"):
    return {"type": "REMOTE_CONTROL", "id": sender_id, "name": name, "theme": theme, "app": "android-phone",
            "capabilities": "que,mus"}


def status(theme, devices, event_device=None, ui=True):
    payload = {"devices": json.dumps(devices)}
    if event_device:
        payload["connectionEventDetails"] = json.dumps({"deviceId": event_device, "ui": "true" if ui else "false"})
    return p.Message("loungeStatus", payload, 1)


class ReceiverTest(unittest.TestCase):
    def setUp(self):
        self.player = FakePlayer()
        self.sessions = {"cl": FakeSession("cl"), "m": FakeSession("m")}
        self.notes = []
        self.troubles = []
        self.r = receiver.Receiver(self.player, self.sessions, lambda kind, s: self.notes.append((kind, s.name)),
                                   trouble=lambda kind, cause: self.troubles.append((kind, cause)))
        self.yt = self.sessions["cl"]
        self.r.handle("cl", [status("cl", [])])
        self.r.handle("m", [status("m", [])])

    def connect(self, sender_id="p1", name="Phone"):
        self.r.launch("cl")
        self.r.handle("cl", [status("cl", [device(sender_id, name)], sender_id)])

    def set_playlist(self, video="v1", index=0, ids="v1,v2,v3", at="0"):
        self.r.handle("cl", [p.Message("setPlaylist", {"listId": "L1", "videoId": video, "currentIndex": str(index),
                                                       "videoIds": ids, "currentTime": at, "ctt": "ct"}, 5)])

    def test_connect_and_play(self):
        self.connect()
        self.assertEqual(self.notes, [("connected", "Phone")])
        self.assertEqual(self.yt.names(), ["onAutoplayModeChanged", "onHasPreviousNextChanged", "nowPlaying",
                                           "onStateChange"])
        self.set_playlist(at="30")
        self.assertEqual(self.player.calls, [("play", "v1", 30, "cl")])
        sent = self.yt.sent
        self.assertEqual(sent[0].name, "onStateChange")
        self.assertEqual(sent[0].payload["state"], p.LOADING)
        self.assertIn("nowPlaying", [m.name for m in sent])
        self.yt.sent = []
        self.r.player_started()
        self.assertEqual(self.yt.sent[0].payload["state"], p.PLAYING)
        self.assertEqual(self.yt.sent[0].payload["duration"], 200.0)

    def test_controls(self):
        self.connect()
        self.set_playlist()
        self.r.player_started()
        self.yt.sent = []
        self.r.handle("cl", [p.Message("pause", None, 6)])
        self.assertEqual(self.player.calls[-1], ("pause",))
        self.assertEqual(self.yt.sent[-1].payload["state"], p.PAUSED)
        self.r.handle("cl", [p.Message("play", None, 7)])
        self.assertEqual(self.player.calls[-1], ("resume",))
        self.assertEqual(self.r.status, p.PLAYING)
        self.yt.sent = []
        self.r.handle("cl", [p.Message("seekTo", {"newTime": "95"}, 8)])
        self.assertEqual(self.player.calls[-1], ("seek", 95))
        self.assertEqual([(m.payload["state"], m.payload["currentTime"]) for m in self.yt.sent],
                         [(p.LOADING, 95), (p.PLAYING, 95)])
        self.r.handle("cl", [p.Message("setVolume", {"volume": "20", "muted": "false"}, 9)])
        self.assertEqual(self.player.calls[-1], ("volume", 20, False))
        self.assertEqual(self.yt.sent[-1].name, "onVolumeChanged")
        self.assertEqual(self.yt.sent[-1].payload, {"volume": 20, "muted": False})
        calls = len(self.player.calls)
        self.r.handle("cl", [p.Message("setVolume", {"volume": "20", "muted": "false"}, 10)])
        self.assertEqual(len(self.player.calls), calls)  # nothing to change
        self.r.handle("cl", [p.Message("stopVideo", None, 11)])
        self.assertEqual(self.player.calls[-1], ("stop",))
        self.assertEqual(self.r.status, p.STOPPED)

    def test_queue(self):
        self.connect()
        self.set_playlist()
        self.r.player_started()
        self.r.handle("cl", [p.Message("next", None, 6)])
        self.assertEqual(self.player.calls[-1], ("play", "v2", 0, "cl"))
        self.r.player_started()
        self.r.handle("cl", [p.Message("previous", None, 7)])
        self.assertEqual(self.player.calls[-1], ("play", "v1", 0, "cl"))
        self.r.player_started()
        self.r.player_ended()
        self.assertEqual(self.player.calls[-1], ("play", "v2", 0, "cl"))
        self.r.player_started()
        self.r.player_ended()
        self.assertEqual(self.player.calls[-1], ("play", "v3", 0, "cl"))
        self.r.player_started()
        self.yt.sent = []
        self.r.player_ended()
        self.assertEqual(self.r.status, p.STOPPED)
        self.assertEqual(self.yt.sent[0].payload["state"], p.STOPPED)

    def test_stream_breaks(self):
        """YouTube stops sending the video: it's asked for again from a little before, once; then it stops"""
        self.connect()
        self.set_playlist()
        self.r.player_started()
        self.r.check()
        self.assertEqual(self.troubles, [])
        self.player.pos, self.player.broke = 58.7, True
        self.yt.sent = []
        self.r.check()
        self.assertEqual(self.player.calls[-1], ("play again", "v1", 55, "cl"))
        self.assertEqual(self.troubles, [("retrying", "broke")])
        self.assertEqual(self.yt.sent[0].payload["state"], p.LOADING)
        self.r.check()  # still starting: nothing more
        self.assertEqual(len(self.player.calls), 2)
        self.r.player_started()
        self.assertEqual(self.r.status, p.PLAYING)
        self.player.pos, self.player.broke = 70.0, True
        self.yt.sent = []
        self.r.check()
        self.assertEqual(self.player.calls[-1], ("stop",))
        self.assertEqual(self.troubles, [("retrying", "broke"), ("stopped", "broke")])
        self.assertEqual(self.r.status, p.STOPPED)
        self.assertEqual(self.yt.sent[-1].payload["state"], p.STOPPED)
        # The next video cast gets its own second chance
        self.r.handle("cl", [p.Message("next", None, 9)])
        self.r.player_started()
        self.player.pos, self.player.broke = 30.0, True
        self.r.check()
        self.assertEqual(self.player.calls[-1], ("play again", "v2", 27, "cl"))
        # Paused, it waits until it plays on; stopped, nothing is checked
        self.r.player_started()
        self.r.handle("cl", [p.Message("pause", None, 10)])
        self.player.broke = True
        self.r.check()
        self.assertEqual(self.player.calls[-1], ("pause",))
        self.r.handle("cl", [p.Message("play", None, 11)])
        self.r.check()
        self.assertEqual(self.player.calls[-1], ("stop",))
        self.assertEqual(self.troubles, [("retrying", "broke"), ("stopped", "broke")] * 2)
        self.r.handle("cl", [p.Message("stopVideo", None, 12)])
        self.r.check()
        self.assertEqual(len(self.troubles), 4)

    def test_second_try_doesnt_start(self):
        self.connect()
        self.set_playlist()
        self.r.player_failed()  # no start within the time allowed: nothing more to try, the TV says so
        self.assertEqual(self.troubles, [("stopped", "start")])
        self.assertEqual(self.r.status, p.STOPPED)
        self.troubles = []
        self.set_playlist(video="v2", index=1)
        self.r.player_started()
        self.player.broke = True
        self.r.check()
        self.assertEqual(self.troubles, [("retrying", "broke")])
        self.player.didnt_start = True
        self.r.check()
        self.assertEqual(self.troubles, [("retrying", "broke"), ("stopped", "broke")])
        self.assertEqual(self.r.status, p.STOPPED)

    def test_try_again_on_the_tv(self):
        self.connect()
        self.set_playlist()
        self.r.player_started()
        self.player.pos, self.player.broke = 58.0, True
        self.r.check()
        self.r.player_started()
        self.player.pos, self.player.broke = 60.0, True
        self.r.check()
        self.assertEqual(self.r.status, p.STOPPED)
        self.r.try_again()  # from where it stopped, as a new cast
        self.assertEqual(self.player.calls[-1], ("play", "v1", 57, "cl"))
        self.assertEqual(self.r.status, p.LOADING)
        self.player.didnt_start = True
        self.r.check()
        self.assertEqual(self.player.calls[-1], ("play again", "v1", 57, "cl"))  # with a second try of its own
        self.r.player_failed(retry=True)
        self.assertEqual(self.r.status, p.STOPPED)
        self.set_playlist(video="v2", index=1)  # something else cast since: the button does nothing
        self.r.try_again()
        self.assertEqual(self.player.calls[-1], ("play", "v2", 0, "cl"))
        self.r.try_again()
        self.assertEqual(self.player.calls[-1], ("play", "v2", 0, "cl"))

    def test_doesnt_start(self):
        """Kodi couldn't open the video: asked for again once, from where the phone asked"""
        self.connect()
        self.set_playlist(at="40")
        self.r.check()
        self.player.didnt_start = True
        self.r.check()
        self.assertEqual(self.player.calls[-1], ("play again", "v1", 40, "cl"))
        self.assertEqual(self.troubles, [("retrying", "start")])
        self.assertEqual(self.r.status, p.LOADING)
        self.r.player_failed(retry=True)  # Kodi's own error, the second time
        self.assertEqual(self.troubles, [("retrying", "start"), ("stopped", "start")])
        self.assertEqual(self.r.status, p.STOPPED)
        self.assertEqual([m.payload["state"] for m in self.yt.sent if m.name == "onStateChange"][-1], p.STOPPED)
        # The next video has a second try of its own, and it plays
        self.r.handle("cl", [p.Message("next", None, 9)])
        self.r.player_failed(retry=True)
        self.r.player_started()
        self.assertEqual(self.r.status, p.PLAYING)
        self.assertEqual(self.troubles[-1], ("retrying", "start"))

    def test_update_playlist(self):
        self.connect()
        self.set_playlist(video="v2", index=1)
        self.r.player_started()
        self.yt.sent = []
        self.r.handle("cl", [p.Message("updatePlaylist", {"listId": "L1", "videoIds": "v0,v1,v2,v3"}, 6)])
        self.assertEqual(self.r.playlist.current["index"], 2)
        self.assertEqual(self.yt.sent[0].name, "nowPlaying")
        self.assertEqual(self.yt.sent[0].payload["currentIndex"], 2)
        self.r.handle("cl", [p.Message("updatePlaylist", {"listId": "L1", "videoIds": "v0,v1"}, 7)])
        self.assertEqual(self.player.calls[-1], ("stop",))
        self.assertEqual(self.r.status, p.STOPPED)

    def test_away_and_back_quietly(self):
        self.connect()
        self.set_playlist()
        self.r.player_started()
        self.r.handle("cl", [status("cl", [], "p1", ui=False)])
        self.assertEqual(self.r.senders, [])
        self.assertEqual(self.r.status, p.PLAYING)
        self.r.handle("cl", [status("cl", [device("p1")], "p1")])
        self.assertEqual(self.notes, [("connected", "Phone")])
        self.assertEqual(len(self.r.senders), 1)

    def test_stop_casting(self):
        now = [1000.0]
        self.r.clock = lambda: now[0]
        self.connect()
        self.set_playlist()
        self.r.player_started()
        self.r.handle("cl", [status("cl", [], "p1", ui=True)])
        self.r.check()
        self.assertEqual(self.r.status, p.PLAYING)  # not at once: it may be back in a moment
        now[0] += receiver.LEAVING_GRACE
        self.r.check()
        self.assertEqual(self.notes[-1], ("disconnected", "Phone"))
        self.assertEqual(self.player.calls[-1], ("stop",))
        self.assertEqual(self.r.status, p.IDLE)
        self.assertIsNone(self.r.playlist.current)

    def test_player_swiped_down_on_the_phone(self):
        """What the YouTube app does then: goodbye, hello again 3 s later, and the same video sent again"""
        now = [1000.0]
        self.r.clock = lambda: now[0]
        self.connect()
        self.set_playlist(at="8")
        self.r.player_started()
        self.player.pos = 47.0
        calls = len(self.player.calls)
        self.r.handle("cl", [status("cl", [], "p1", ui=True)])
        now[0] += 3
        self.r.check()
        self.r.handle("cl", [status("cl", [device("p1")], "p1")])
        self.yt.sent = []
        self.r.handle("cl", [p.Message("setPlaylist", {"listId": "RQnew", "videoId": "v1", "currentIndex": "0",
                                                       "videoIds": "v1,v2,v3", "currentTime": "0"}, 9)])
        now[0] += receiver.LEAVING_GRACE
        self.r.check()
        self.assertEqual(len(self.player.calls), calls)  # neither stopped nor started again
        self.assertEqual(self.r.status, p.PLAYING)
        self.assertEqual(self.notes, [("connected", "Phone")])  # nothing on the TV about it
        self.assertEqual(self.yt.sent[0].name, "nowPlaying")
        self.assertEqual(self.yt.sent[0].payload["currentTime"], 47.0)  # the phone learns where it is

    def test_music_takes_over(self):
        self.connect()
        self.set_playlist()
        self.r.player_started()
        self.yt.sent = []
        self.r.launch("m")
        self.assertEqual(self.r.active, "m")
        self.assertEqual(self.yt.names(), ["loungeScreenDisconnected"])
        self.assertEqual(self.notes[-1], ("disconnected", "Phone"))
        self.r.handle("m", [status("m", [device("p2", "Tablet", "m")], "p2")])
        self.assertEqual(self.notes[-1], ("connected", "Tablet"))
        self.r.handle("cl", [p.Message("pause", None, 3)])  # not the active one: ignored
        self.assertNotEqual(self.player.calls[-1], ("pause",))

    def test_kodi_side(self):
        self.connect()
        self.set_playlist()
        self.r.player_started()
        self.r.player_paused()
        self.assertEqual(self.r.status, p.PAUSED)
        self.r.player_resumed()
        self.assertEqual(self.r.status, p.PLAYING)
        self.yt.sent = []
        self.r.player_seeked(61.0)
        self.assertEqual(self.yt.sent[0].payload["currentTime"], 61.0)
        self.r.player_stopped()
        self.assertEqual(self.r.status, p.STOPPED)
        self.r.handle("cl", [p.Message("play", None, 9)])  # play again from the app
        self.assertEqual(self.player.calls[-1], ("play", "v1", 0, "cl"))
        self.r.player_failed()
        self.assertEqual(self.r.status, p.STOPPED)

    def test_senders_from_before(self):
        r = receiver.Receiver(self.player, self.sessions)
        r.handle("cl", [status("cl", [device("p1")])])
        self.assertEqual(r.active, "cl")
        self.assertEqual([s.id for s in r.senders], ["p1"])

    def test_remote_connected(self):
        self.r.launch("cl")
        self.r.handle("cl", [p.Message("remoteConnected", {"id": "p9", "name": "Old phone", "app": "x"}, 2)])
        self.assertEqual(self.notes, [("connected", "Old phone")])
        self.r.handle("cl", [status("cl", [device("p9", "Old phone")], "p9")])
        self.assertEqual(len(self.r.senders), 1)
        self.assertEqual(len(self.notes), 1)

    def test_audio_track_from_the_phone(self):
        picked = []
        self.player.set_audio_track = picked.append
        self.connect()
        self.r.handle("cl", [p.Message("setAudioTrack", {"videoId": "v1", "audioTrackId": "en.4"}, 3)])
        self.assertEqual(picked, ["en.4"])
        self.r.handle("m", [p.Message("setAudioTrack", {"audioTrackId": "en.4"}, 3)])  # not the active one
        self.assertEqual(picked, ["en.4"])

    def test_now_playing_when_asked(self):
        self.connect()
        self.yt.sent = []
        self.r.handle("cl", [p.Message("getNowPlaying", None, 4)])
        self.assertEqual(self.yt.sent[0].name, "nowPlaying")
        self.assertEqual(self.yt.sent[0].aid, 4)


# Lounge session against a stand-in for YouTube's servers


class FakeYouTube(object):
    def __init__(self):
        self.lock = threading.Lock()
        self.sent = []
        self.paired = []
        self.inits = 0
        self.sids = {}  # sid -> theme
        self.rpc_status = 200
        self.queues = {"cl": [], "m": []}
        self.screen_ids = 0
        self.tokens_for = []

        fake = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args):
                pass

            def _form(self):
                n = int(self.headers.get("Content-Length") or 0)
                return {k: v[0] for k, v in parse_qs(self.rfile.read(n).decode()).items()}

            def _reply(self, status, body):
                data = body.encode()
                self.send_response(status)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self):
                url = urlsplit(self.path)
                q = {k: v[0] for k, v in parse_qs(url.query).items()}
                if url.path.endswith("/generate_screen_id"):
                    fake.screen_ids += 1
                    if q.get("enable_screen_id_secret_generation") == "true":
                        self._reply(200, json.dumps({"screenId": "screen-%d" % fake.screen_ids,
                                                     "screenIdSecret": "secret-%d" % fake.screen_ids}))
                    else:
                        self._reply(200, "screen-%d" % fake.screen_ids)
                elif url.path.endswith("/bc/bind") and q.get("RID") == "rpc":
                    if not fake.secret_ok(q):
                        self._reply(403, "Invalid or missing screen id secret")
                        return
                    if fake.rpc_status != 200:
                        self._reply(fake.rpc_status, "Unknown SID")
                        return
                    assert fake.sids.get(q["SID"]) == q["theme"] and q["gsessionid"] == "gs"
                    theme = q["theme"]
                    self.send_response(200)
                    self.send_header("Transfer-Encoding", "chunked")
                    self.end_headers()
                    deadline = time.time() + 0.6
                    try:
                        while time.time() < deadline:
                            with fake.lock:
                                items, fake.queues[theme] = fake.queues[theme], []
                            for item in items:
                                data = item.encode()
                                self.wfile.write(b"%x\r\n%s\r\n" % (len(data), data))
                                self.wfile.flush()
                            time.sleep(0.05)
                        self.wfile.write(b"0\r\n\r\n")
                    except OSError:
                        pass  # the session hung up (stopping)
                else:
                    self._reply(404, "")

            def do_POST(self):
                url = urlsplit(self.path)
                q = {k: v[0] for k, v in parse_qs(url.query).items()}
                form = self._form()
                if url.path.endswith("/get_lounge_token_batch"):
                    fake.tokens_for.append(form["screen_ids"])
                    self._reply(200, json.dumps({"screens": [{"screenId": form["screen_ids"], "loungeToken": "tok",
                                                              "refreshIntervalInMillis": 3600000}]}))
                elif url.path.endswith("/register_pairing_code"):
                    if not fake.secret_ok(form) or form.get("screenId") != form.get("screen_id"):
                        self._reply(403, "Invalid or missing screen id secret")
                        return
                    fake.paired.append(form)
                    self._reply(200, "")
                elif url.path.endswith("/bc/bind") and not fake.secret_ok(q):
                    self._reply(403, "Invalid or missing screen id secret")
                elif url.path.endswith("/bc/bind") and "SID" not in q:
                    assert q["loungeIdToken"] == "tok" and q["CVER"] == "1"
                    with fake.lock:
                        fake.inits += 1
                        sid = "sid-%d" % fake.inits
                        fake.sids[sid] = q["theme"]
                    body = ('[[0,["c","%s","",8]]\n,[1,["S","gs"]]\n,[2,["loungeStatus",{"devices":"[]"}]]\n]\n'
                            % sid)
                    self._reply(200, "%d\n%s" % (len(body), body))
                elif url.path.endswith("/bc/bind"):
                    fake.sent.append((q, form))
                    self._reply(200, "")
                else:
                    self._reply(404, "")

        class Server(ThreadingMixIn, HTTPServer):
            daemon_threads = True

        self.server = Server(("127.0.0.1", 0), Handler)
        self.base = "http://127.0.0.1:%d" % self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    @staticmethod
    def secret_ok(q):
        """As YouTube since December 2026: the screen's secret with every request about it"""
        return q.get("enforce_screen_id_secret_validation") == "true" and \
            q.get("screenIdSecret", "").startswith("secret-")

    def push(self, text, theme="cl"):
        with self.lock:
            self.queues[theme].append(text)

    def close(self):
        self.server.shutdown()
        self.server.server_close()


def wait_for(check, timeout=5.0):
    end = time.time() + timeout
    while time.time() < end:
        if check():
            return True
        time.sleep(0.02)
    return False


class LoungeTest(unittest.TestCase):
    def setUp(self):
        self.yt = FakeYouTube()
        self.tmp = tempfile.mkdtemp()
        self.store = store.Store(os.path.join(self.tmp, "state.json"))
        self.got = []
        self.states = []
        self.session = lounge.Session("cl", "Living room", self.store, lambda s, m: self.got.extend(m),
                                      lambda s, c: self.states.append(c), base=self.yt.base)

    def tearDown(self):
        self.session.stop()
        self.yt.close()

    def test_session(self):
        self.session.start()
        self.assertTrue(self.session.wait_connected(5))
        self.assertTrue(wait_for(lambda: [m.name for m in self.got] == ["loungeStatus"]))
        saved = store.Store(self.store.path).get("mdx.cl")
        self.assertEqual(saved["screenId"], "screen-1")
        self.assertEqual(saved["screenIdSecret"], "secret-1")
        self.assertEqual(saved["deviceId"], self.session.bind.id)
        # Messages from the long request, in pieces
        self.yt.push('120\n[[3,["remoteConnected",{"name":"Phone"}]]\n')
        self.yt.push(',[4,["setPlaylist",{"listId":"L","videoIds":"a,b"}]]\n]\n')
        self.assertTrue(wait_for(lambda: [m.name for m in self.got][-2:] == ["remoteConnected", "setPlaylist"]))
        self.assertEqual(self.session.bind.aid, 4)
        # Ours, in order
        self.session.send([p.on_volume_changed(4, 30, False)])
        self.session.send(p.now_playing(None, None))
        self.assertTrue(wait_for(lambda: len(self.yt.sent) == 2))
        (q1, f1), (q2, f2) = self.yt.sent
        self.assertEqual((f1["req0__sc"], f1["ofs"], q1["AID"]), ("onVolumeChanged", "0", "4"))
        self.assertEqual((f2["req0__sc"], f2["ofs"]), ("nowPlaying", "1"))
        self.assertEqual(q1["SID"], "sid-1")
        self.assertEqual(int(q2["RID"]), int(q1["RID"]) + 1)
        # Pairing
        self.session.register_pairing_code("1234-5678")
        self.assertEqual(self.yt.paired[0]["pairing_code"], "1234-5678")
        self.assertEqual(self.yt.paired[0]["screen_id"], "screen-1")
        self.assertEqual(self.yt.paired[0]["screen_name"], "Living room")
        self.assertEqual(self.yt.paired[0]["screenIdSecret"], "secret-1")
        # The long request ends and is made again by itself
        time.sleep(1.5)
        self.yt.push('30\n[[5,["getNowPlaying"]]]\n')
        self.assertTrue(wait_for(lambda: self.got[-1].name == "getNowPlaying"))
        self.assertEqual(self.yt.inits, 1)
        # Stopping says goodbye
        self.session.stop()
        self.assertEqual(self.yt.sent[-1][1]["req0__sc"], "loungeScreenDisconnected")
        self.assertEqual(self.states[0], True)
        self.assertEqual(self.states[-1], False)

    def test_new_session_when_the_old_one_is_gone(self):
        self.session.start()
        self.assertTrue(self.session.wait_connected(5))
        self.yt.rpc_status = 400
        self.assertTrue(wait_for(lambda: self.yt.inits >= 2, 8))
        self.yt.rpc_status = 200
        self.assertTrue(self.session.wait_connected(5))
        self.assertEqual(self.session.screen_id, "screen-1")  # same screen, new session

    def test_saved_screen_id_is_used(self):
        self.store.set("mdx.cl", {"screenId": "kept", "screenIdSecret": "secret-kept", "deviceId": "dev-kept"})
        s = lounge.Session("cl", "X", self.store, lambda s, m: None, base=self.yt.base)
        try:
            s.start()
            self.assertTrue(s.wait_connected(5))
            self.assertEqual((s.screen_id, s.bind.id), ("kept", "dev-kept"))
            self.assertEqual(self.yt.screen_ids, 0)
        finally:
            s.stop()

    def test_screen_saved_without_a_secret_is_replaced(self):
        """What 0.9.0 saved: an id without a secret, which YouTube refuses now"""
        self.store.set("mdx.cl", {"screenId": "old", "deviceId": "dev-kept"})
        s = lounge.Session("cl", "X", self.store, lambda s, m: None, base=self.yt.base)
        try:
            s.start()
            self.assertTrue(s.wait_connected(5))
            self.assertEqual((s.screen_id, s.bind.id), ("screen-1", "dev-kept"))
            self.assertNotIn("old", self.yt.tokens_for)
            self.assertEqual(self.store.get("mdx.cl")["screenIdSecret"], "secret-1")
        finally:
            s.stop()

    def test_refused_screen_is_replaced(self):
        self.store.set("mdx.cl", {"screenId": "kept", "screenIdSecret": "revoked", "deviceId": "dev-kept"})
        s = lounge.Session("cl", "X", self.store, lambda s, m: None, base=self.yt.base)
        try:
            s.start()
            self.assertTrue(s.wait_connected(15))
            self.assertEqual(s.screen_id, "screen-1")
        finally:
            s.stop()

    def test_no_youtube(self):
        s = lounge.Session("cl", "X", None, lambda s, m: None, base="http://127.0.0.1:1")
        s.start()
        try:
            self.assertFalse(s.wait_connected(1))
            self.assertTrue(wait_for(lambda: bool(s.error)))
            with self.assertRaises(lounge.HttpError):
                s._new_screen()
        finally:
            s.stop()


# DIAL and SSDP


class DialTest(unittest.TestCase):
    def setUp(self):
        self.launched = []
        self.fail = False
        self.running = True

        def launch(theme, code):
            if self.fail:
                raise RuntimeError("no")
            self.launched.append((theme, code))

        self.d = dial.DialServer(0, "uuid-1", "pid-1", lambda: "Living <room>", launch, lambda: self.running)
        self.port = self.d.start()

    def tearDown(self):
        self.d.stop()

    def req(self, method, path, body=None, headers=None):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        c.request(method, path, body=body, headers=headers or {})
        r = c.getresponse()
        data = r.read().decode()
        c.close()
        return r, data

    def test_device_description(self):
        r, body = self.req("GET", "/ssdp/device-desc.xml")
        self.assertEqual(r.status, 200)
        self.assertEqual(r.getheader("Application-URL"), "http://127.0.0.1:%d/apps" % self.port)
        self.assertIn("<friendlyName>Living &lt;room&gt;</friendlyName>", body)
        self.assertIn("<UDN>uuid:uuid-1</UDN>", body)
        self.assertIn("urn:dial-multiscreen-org:device:dial:1", body)

    def test_app_state(self):
        r, body = self.req("GET", "/apps/YouTube")
        self.assertEqual(r.status, 200)
        self.assertIn("<state>running</state>", body)
        self.assertIn('href="pid-1"', body)
        self.assertIn('allowStop="false"', body)
        self.running = False
        r, body = self.req("GET", "/apps//YouTube/")
        self.assertIn("<state>stopped</state>", body)
        self.assertNotIn("href", body)

    def test_launch(self):
        r, _ = self.req("POST", "/apps/YouTube", "pairingCode=abc-def&theme=m&v=xyz",
                        {"Content-Type": "text/plain;charset=utf-8"})
        self.assertEqual(r.status, 200)
        self.assertEqual(r.getheader("Location"), "http://127.0.0.1:%d/apps/YouTube/pid-1" % self.port)
        self.assertEqual(self.launched, [("m", "abc-def")])
        r, _ = self.req("POST", "/apps/YouTube", "pairingCode=x")
        self.assertEqual(self.launched[-1], ("cl", "x"))
        r, _ = self.req("POST", "/apps/YouTube", "theme=cl")
        self.assertEqual(r.status, 400)
        self.fail = True
        r, _ = self.req("POST", "/apps/YouTube", "pairingCode=y")
        self.assertEqual(r.status, 503)
        r, _ = self.req("DELETE", "/apps/YouTube/pid-1")
        self.assertEqual(r.status, 405)
        r, _ = self.req("GET", "/apps/Netflix")
        self.assertEqual(r.status, 404)

    def test_port_taken(self):
        other = dial.DialServer(self.port, "u", "p", lambda: "x", None, lambda: True)
        try:
            port = other.start()
            self.assertNotEqual(port, self.port)
        finally:
            other.stop()


    def test_manifest_only_for_this_machine(self):
        """Manifests go to Kodi on this machine; the network gets a 404 even for one that exists"""
        self.assertTrue(dial.local("127.0.0.1") and dial.local("::1") and dial.local("::ffff:127.0.0.1"))
        self.assertFalse(dial.local("192.168.0.88") or dial.local("::ffff:192.168.0.88") or dial.local("10.127.0.1"))


class SsdpTest(unittest.TestCase):
    def test_answers(self):
        search = ("M-SEARCH * HTTP/1.1\r\nHOST: 239.255.255.250:1900\r\nMAN: \"ssdp:discover\"\r\nMX: 1\r\n"
                  "ST: %s\r\n\r\n")
        self.assertEqual(ssdp.answer_for((search % ssdp.DIAL_SERVICE).encode(), "u1"), ssdp.DIAL_SERVICE)
        self.assertEqual(ssdp.answer_for((search % "ssdp:all").encode(), "u1"), ssdp.DIAL_SERVICE)
        self.assertEqual(ssdp.answer_for((search % "uuid:u1").encode(), "u1"), "uuid:u1")
        self.assertIsNone(ssdp.answer_for((search % "urn:schemas-upnp-org:device:MediaRenderer:1").encode(), "u1"))
        self.assertIsNone(ssdp.answer_for(b"NOTIFY * HTTP/1.1\r\nNT: " + ssdp.DIAL_SERVICE.encode() + b"\r\n\r\n",
                                          "u1"))

    def test_reply(self):
        s = ssdp.Ssdp("u1", 8098, boot_id=3)
        reply = s.reply(ssdp.DIAL_SERVICE, "192.168.1.5")
        self.assertTrue(reply.startswith("HTTP/1.1 200 OK\r\n"))
        self.assertIn("LOCATION: http://192.168.1.5:8098/ssdp/device-desc.xml\r\n", reply)
        self.assertIn("USN: uuid:u1::urn:dial-multiscreen-org:service:dial:1\r\n", reply)
        self.assertIn("BOOTID.UPNP.ORG: 3\r\n", reply)
        self.assertTrue(reply.endswith("\r\n\r\n"))
        alive = s.notify("ssdp:alive", ssdp.DIAL_DEVICE, "192.168.1.5")
        self.assertIn("NTS: ssdp:alive", alive)
        self.assertIn("LOCATION: http://192.168.1.5:8098/", alive)
        self.assertNotIn("LOCATION", s.notify("ssdp:byebye", ssdp.DIAL_DEVICE, "192.168.1.5"))

    def test_on_the_network(self):
        """A search sent to this machine gets an answer pointing at the DIAL server"""
        s = ssdp.Ssdp("u-test", 8098)
        try:
            s.start()
        except OSError as e:
            self.skipTest("can't use port 1900 here: %s" % e)
        try:
            c = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            c.settimeout(3)
            c.sendto(("M-SEARCH * HTTP/1.1\r\nHOST: 239.255.255.250:1900\r\nMAN: \"ssdp:discover\"\r\nMX: 1\r\n"
                      "ST: %s\r\n\r\n" % ssdp.DIAL_SERVICE).encode(), ("127.0.0.1", 1900))
            while True:
                data, _ = c.recvfrom(4096)
                if b"u-test" in data:
                    break
            self.assertIn(b"/ssdp/device-desc.xml", data)
            c.close()
        finally:
            s.stop()


# The add-on's files


# Kodi's log and the YouTube add-on's sign-in


SIGN_IN = ("2026-12-24 12:21:51.182 T:2133 warning <general>: [plugin.video.youtube] player_client:1806(load_stream_info)\n"
           "                                                   Failed to retrieve stream info\n"
           "                                                   Reason:        'Please sign in'\n")
FAILED = ("2026-12-24 12:21:53.488 T:2133   error <general>: AddOnLog: inputstream.adaptive: [AS-131] Download failed, "
          "HTTP error 403: http://127.0.0.1:50152/youtube/stream?itag=140\n")
RETRYING = ("2026-12-24 12:21:53.989 T:2133 warning <general>: AddOnLog: inputstream.adaptive: [AS-131] Segment download "
            "failed, attempt 2...\n")
STALLED = "2026-12-24 12:22:41.660 T:2133    info <general>: CVideoPlayerAudio::Process - stream stalled\n"
ADRIFT = "2026-12-24 13:09:48.875 T:969   warning <general>: ActiveAE - large audio sync error: -1012.183617\n"
OTHER = "2026-12-24 12:22:42.000 T:936      info <general>: GLES: Selecting single pass rendering\n"
URL = "plugin://plugin.video.youtube/play/?video_id=dQw4w9WgXcQ"
NOT_OPENED = ("2026-12-24 13:21:11.802 T:3054   error <general>: CVideoPlayer::OpenInputStream - error opening [%s]\n")


class WatchTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.path = os.path.join(self.tmp, "kodi.log")
        self.write("Starting Kodi\n" + FAILED + STALLED, "w")  # before the cast: not its business
        self.w = watch.StreamWatch(watch.LogTail(self.path))

    def tearDown(self):
        import shutil
        shutil.rmtree(self.tmp, ignore_errors=True)

    def write(self, text, mode="a"):
        with open(self.path, mode, encoding="utf-8") as f:
            f.write(text)

    def test_broke(self):
        self.assertFalse(self.w.poll())  # not started
        self.w.start()
        self.assertFalse(self.w.poll())
        self.write(SIGN_IN + OTHER)
        self.assertFalse(self.w.poll())
        self.assertTrue(self.w.sign_in_asked)
        self.write(FAILED + RETRYING + OTHER)
        self.assertFalse(self.w.poll())
        self.write(STALLED[:40])  # half a line so far
        self.assertFalse(self.w.poll())
        self.write(STALLED[40:])
        self.assertTrue(self.w.poll())
        self.w.start(again=True)  # the same video asked for again
        self.assertFalse(self.w.poll())
        self.assertTrue(self.w.sign_in_asked)
        self.w.start()  # the next video
        self.assertFalse(self.w.poll())
        self.assertFalse(self.w.sign_in_asked)

    def test_gave_up_on_a_piece(self):
        """A failed try with no next attempt after it: InputStream Adaptive gave up, the stream has ended"""
        now = [100.0]
        w = watch.StreamWatch(watch.LogTail(self.path), clock=lambda: now[0])
        w.start()
        self.write(FAILED)
        self.assertFalse(w.poll())
        now[0] += 1
        self.write(RETRYING)  # half a second after the failure: still trying
        self.assertFalse(w.poll())
        now[0] += 10
        self.assertFalse(w.poll())  # the next try can take a while (20 s to time out)
        self.write(FAILED)
        self.assertFalse(w.poll())
        now[0] += 2
        self.assertFalse(w.poll())
        now[0] += 1
        self.assertTrue(w.poll())
        w.start(again=True)
        self.assertFalse(w.poll())

    def test_didnt_start(self):
        self.w.start(URL)
        self.write(NOT_OPENED % (URL + "&seek=9"))  # not this cast
        self.w.poll()
        self.assertFalse(self.w.start_failed)
        self.write(NOT_OPENED % URL)
        self.w.poll()
        self.assertTrue(self.w.start_failed)
        self.w.start(URL, again=True)
        self.assertFalse(self.w.start_failed)
        self.write("2026-12-24 14:52:42.213 T:3178 warning <general>: [plugin.video.youtube] xbmc_plugin:133(run) - "
                   "Multiple busy dialogs active - Plugin call ended to avoid Kodi crash\n")
        self.w.poll()
        self.assertTrue(self.w.start_failed)

    def test_sound_adrift(self):
        now = [100.0]
        w = watch.StreamWatch(watch.LogTail(self.path), clock=lambda: now[0])
        w.start()
        self.write(ADRIFT * 50)  # no pieces missing: not this add-on's business
        self.assertFalse(w.poll())
        self.write(FAILED + RETRYING + ADRIFT * 19)
        self.assertFalse(w.poll())
        self.write(ADRIFT)
        self.assertTrue(w.poll())

    def test_stall_alone_is_a_slow_network(self):
        self.w.start()
        self.write(STALLED + OTHER)
        self.assertFalse(self.w.poll())
        self.write(FAILED)
        self.assertFalse(self.w.poll())

    def test_kodi_started_again(self):
        self.w.start()
        os.replace(self.path, self.path + ".old")  # as Kodi does: kodi.old.log, and a new kodi.log
        self.write("Starting Kodi\n" + FAILED + STALLED, "w")
        self.assertTrue(self.w.poll())
        self.w.start()
        self.write("Kodi\n" + FAILED + STALLED, "w")  # shorter than where it was
        self.assertTrue(self.w.poll())

    def test_no_log(self):
        w = watch.StreamWatch(watch.LogTail(os.path.join(self.tmp, "none.log")))
        w.start()
        self.assertFalse(w.poll())
        self.assertFalse(watch.StreamWatch(watch.LogTail(None)).poll())


class AccountTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()

    def tearDown(self):
        import shutil
        shutil.rmtree(self.tmp, ignore_errors=True)

    def save(self, name, data):
        with open(os.path.join(self.tmp, name), "w", encoding="utf-8") as f:
            f.write(data if isinstance(data, str) else json.dumps(data))

    def test_version_7(self):
        self.assertIs(account.signed_in("7.4.4", self.tmp), False)  # never used
        user = {"access_token": "", "refresh_token": "", "token_expires": -1, "id": "x"}
        self.save("access_manager.json", {"access_manager": {"current_user": 0, "users": {"0": user}}})
        self.assertIs(account.signed_in("7.4.4", self.tmp), False)
        user["refresh_token"] = "|tv-token||"
        self.save("access_manager.json", {"access_manager": {"current_user": "0", "users": {"0": user}}})
        self.assertIs(account.signed_in("7.4.4", self.tmp), True)
        self.save("access_manager.json", {"access_manager": {"current_user": 1, "users": {"0": user}}})
        self.assertIs(account.signed_in("7.4.4", self.tmp), False)
        self.save("access_manager.json", "{not json")
        self.assertIsNone(account.signed_in("7.4.4", self.tmp))
        self.assertEqual(account.sign_in_url("7.4.4"), "plugin://plugin.video.youtube/sign/in/")
        self.assertEqual(account.sign_in_url(""), "plugin://plugin.video.youtube/sign/in/")

    def test_version_8(self):
        self.assertIs(account.signed_in("8.0.0~beta21", self.tmp), False)
        self.save("accounts.json", {"accounts": {"a1": {"name": "Me", "refresh_token": "r"}}, "active": None})
        self.assertIs(account.signed_in("8.0.0~beta21", self.tmp), False)
        self.save("accounts.json", {"accounts": {"a1": {"name": "Me", "refresh_token": "r"}}, "active": "a1"})
        self.assertIs(account.signed_in("8.0.0~beta21", self.tmp), True)
        self.assertEqual(account.sign_in_url("8.0.0~beta21"), "plugin://plugin.video.youtube/account/sign_in")


class AddonFilesTest(unittest.TestCase):
    def test_kodi_files_compile(self):
        for path in ("service.py", "resources/lib/ytcast/kodi_service.py", "resources/lib/ytcast/kodi_player.py"):
            with open(os.path.join(ADDON, path), encoding="utf-8") as f:
                compile(f.read(), path, "exec")

    def test_entry_point_is_short(self):
        """Kodi's repository wants a service's entry point small (kodi-addon-checker allows 15 lines of code)"""
        with open(os.path.join(ADDON, "service.py"), encoding="utf-8") as f:
            code = [line for line in f.read().split('"""', 2)[2].splitlines() if line.strip()]
        self.assertLessEqual(len(code), 15)

    def test_every_text_is_translated(self):
        used = set()
        for path in ("resources/lib/ytcast/kodi_service.py", "resources/settings.xml"):
            with open(os.path.join(ADDON, path), encoding="utf-8") as f:
                used |= set(int(x) for x in re.findall(r"\b(30\d{3})\b", f.read()))
        self.assertTrue(used)
        for lang in ("en_gb", "pl_pl", "de_de", "uk_ua"):
            with open(os.path.join(ADDON, "resources", "language", "resource.language.%s" % lang, "strings.po"),
                      encoding="utf-8") as f:
                po = f.read()
            ids = set(int(x) for x in re.findall(r'msgctxt "#(\d+)"', po))
            self.assertEqual(used - ids, set(), lang)
            if lang != "en_gb":
                self.assertNotIn('msgstr ""\n\n', po.split("\n\n", 1)[1], lang)
            for fmt in re.findall(r'msgctxt "#(\d+)"\nmsgid "(.*)"\nmsgstr "(.*)"', po):
                if lang != "en_gb":
                    self.assertEqual(fmt[1].count("%s"), fmt[2].count("%s"), (lang, fmt[0]))


if __name__ == "__main__":
    unittest.main()
