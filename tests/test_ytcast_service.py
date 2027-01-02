# Copyright 2026 Eugeniusz-Gienek
# Licensed under the MIT License, see service.ytcast/LICENSE.txt
"""The whole YouTube Cast Receiver service, run against a stand-in for Kodi and one for YouTube's servers:
found by SSDP, paired by DIAL, then a video cast, played through the YouTube add-on, and the app told so."""
import http.client
import importlib
import importlib.util
import json
import os
import shutil
import socket
import sys
import tempfile
import threading
import time
import types
import unittest
import urllib.error
import urllib.request

sys.path.insert(0, os.path.dirname(__file__))
from test_ytcast import ADDON, FAILED, NOT_OPENED, SIGN_IN, STALLED, FakeYouTube, device, wait_for  # noqa: E402


class Kodi(object):
    """What the service sees of Kodi"""

    def __init__(self, data):
        self.abort = False
        self.notes = []
        self.played = []
        self.player_calls = []
        self.volume = {"volume": 70, "muted": False}
        self.audio = [{"index": 0, "language": "pol", "name": "Polish (auto-dubbed)", "codec": "opus",
                       "isoriginal": False},
                      {"index": 1, "language": "eng", "name": "English original", "codec": "opus",
                       "isoriginal": True}]
        self.audio_now = 0
        self.settings = {"name": "Living room", "player": "auto", "audio": "original", "port": "0",
                         "notify": "true", "detailed_log": "true"}
        self.addons = {"plugin.video.youtube"}
        self.data = data
        self.log = []
        self.playing = False
        self.questions = []
        self.answer = True  # Try again (yes), with the YouTube add-on signed in
        self.custom_answer = 1  # Sign in (1), Not now (0), Try again (2)
        self.builtins = []
        self.failure_box = False  # Kodi's "Playback failed"
        self.items = []  # what Kodi was asked to play with a ListItem: (path, item)
        self.engine_ready = False
        self.engine_version = "0.1.0"
        self.engine_fail = set()
        self.lookups = []
        self.lookup_gate = threading.Event()
        self.lookup_gate.set()
        self.progress = []  # what Kodi's small progress bar showed: (percent, message), None when closed
        self.home = {}  # Window(Home)'s properties
        self.files = set()  # paths xbmcvfs.exists finds
        self.browsed = []
        self.browse_answer = ""
        self.title, self.artist = "Dark Christmas", "TARJA"
        self.select_answer = 0
        self.progress_headings = []
        self.selects = []
        self.rpc_calls = []
        self.opened_settings = 0

    def modules(self):
        kodi = self
        xbmc = types.ModuleType("xbmc")
        xbmc.getIPAddress = lambda: "192.168.0.5"
        xbmc.LOGINFO = 1
        xbmc.log = lambda message, level=1: kodi.log.append(message)

        class Monitor(object):
            def abortRequested(self):
                return kodi.abort

            def waitForAbort(self, t=0):
                time.sleep(min(t, 0.05))
                return kodi.abort

        class Player(object):
            def play(self, item, listitem=None):
                kodi.played.append(item)
                if listitem is not None:
                    kodi.items.append((item, listitem))
                kodi.playing = True

            def stop(self):
                kodi.player_calls.append("stop")
                kodi.playing = False

            def pause(self):
                kodi.player_calls.append("pause")

            def isPlaying(self):
                return kodi.playing

            def getTime(self):
                return 12.0

            def getTotalTime(self):
                return 300.0

            def seekTime(self, t):
                kodi.player_calls.append(("seek", t))

        def cond(text):
            if text == "Window.IsActive(okdialog)":
                return kodi.failure_box
            if text.startswith(("System.HasAddon(", "System.AddonIsEnabled(")):
                return text.split("(", 1)[1].rstrip(")") in kodi.addons
            return False

        def rpc(request):
            r = json.loads(request)
            kodi.rpc_calls.append(r)
            if r["method"] == "Application.GetProperties":
                return json.dumps({"result": dict(kodi.volume)})
            if r["method"] == "Player.GetActivePlayers":
                return json.dumps({"result": [{"playerid": 1, "type": "video"}] if kodi.playing else []})
            if r["method"] == "Player.GetProperties":
                return json.dumps({"result": {"audiostreams": kodi.audio,
                                              "currentaudiostream": kodi.audio[kodi.audio_now]}})
            if r["method"] == "Player.SetAudioStream":
                kodi.audio_now = r["params"]["stream"]
            if r["method"] == "Application.SetVolume":
                kodi.volume["volume"] = r["params"]["volume"]
            if r["method"] == "Application.SetMute":
                kodi.volume["muted"] = r["params"]["mute"]
            return json.dumps({"result": "OK"})

        xbmc.Monitor = Monitor
        xbmc.Player = Player
        xbmc.getCondVisibility = cond
        xbmc.getInfoLabel = lambda label: {"System.FriendlyName": "Kodi",
                                           "System.AddonVersion(plugin.video.youtube)": "7.4.4",
                                           "VideoPlayer.Title": kodi.title,
                                           "VideoPlayer.Artist": kodi.artist}.get(label, "")
        def builtin(command):
            kodi.builtins.append(command)
            if command.startswith("Dialog.Close(okdialog"):
                kodi.failure_box = False

        xbmc.executebuiltin = builtin
        xbmc.executeJSONRPC = rpc
        xbmc.ISO_639_2 = 1
        xbmc.convertLanguage = lambda code, fmt: {"en": "eng", "pl": "pol"}.get(code, code)

        xbmcaddon = types.ModuleType("xbmcaddon")

        class Addon(object):
            def __init__(self, addon_id=None):
                self.addon_id = addon_id

            def getAddonInfo(self, key):
                if self.addon_id == "script.module.ytcast.ytdlp":
                    return {"path": os.path.join(kodi.data, "engine-addon"), "version": kodi.engine_version}[key]
                return {"id": "service.ytcast", "path": ADDON, "profile": kodi.data, "name": "YouTube Cast Receiver",
                        "icon": "icon.png", "version": "0.0.1"}[key]

            def getSetting(self, key):
                return kodi.settings.get(key, "")

            def setSetting(self, key, value):
                kodi.settings[key] = value

            def openSettings(self):
                kodi.opened_settings += 1

            def getSettingBool(self, key):
                return kodi.settings[key] == "true"

            def getSettingInt(self, key):
                return int(kodi.settings[key])

            def getLocalizedString(self, string_id):
                return "#%d %%s" % string_id + (" %d" if string_id == 30188 else "")

        xbmcaddon.Addon = Addon
        xbmcgui = types.ModuleType("xbmcgui")
        xbmcgui.NOTIFICATION_WARNING = "warning"

        class Dialog(object):
            def notification(self, heading, message, icon=None, time=0):
                kodi.notes.append(message)

            def yesno(self, heading, message, nolabel="", yeslabel="", autoclose=0):
                kodi.questions.append((message, yeslabel, nolabel, None))
                return kodi.answer

            def yesnocustom(self, heading, message, customlabel, nolabel="", yeslabel="", autoclose=0):
                kodi.questions.append((message, yeslabel, nolabel, customlabel))
                return kodi.custom_answer

            def select(self, heading, items, *args, **kwargs):
                kodi.selects.append(list(items))
                return kodi.select_answer

            def browse(self, kind, heading, shares, *args, **kwargs):
                kodi.browsed.append((kind, heading, shares))
                return kodi.browse_answer

        xbmcgui.Dialog = Dialog

        class Window(object):
            def __init__(self, window_id):
                self.window_id = window_id

            def setProperty(self, key, value):
                kodi.home[key] = value

            def getProperty(self, key):
                return kodi.home.get(key, "")

            def clearProperty(self, key):
                kodi.home.pop(key, None)

        xbmcgui.Window = Window

        class DialogProgressBG(object):
            def create(self, heading, message=""):
                kodi.progress.append((0, message))
                kodi.progress_headings.append(heading)

            def update(self, percent=0, heading=None, message=None):
                kodi.progress.append((percent, message))
                kodi.progress_headings.append(heading)

            def close(self):
                kodi.progress.append(None)

        xbmcgui.DialogProgressBG = DialogProgressBG

        class InfoTag(object):
            def __init__(self):
                self.values = {}

            def setTitle(self, title):
                self.values["title"] = title

            def setArtists(self, artists):
                self.values["artists"] = artists

        class ListItem(object):
            def __init__(self, label="", label2="", path="", offscreen=False):
                self.path = path
                self.properties = {}
                self.tag = InfoTag()
                self.art = {}
                self.mimetype = None
                self.lookup = True

            def setMimeType(self, mimetype):
                self.mimetype = mimetype

            def setContentLookup(self, value):
                self.lookup = value

            def setProperty(self, key, value):
                self.properties[key] = value

            def getVideoInfoTag(self):
                return self.tag

            def setArt(self, art):
                self.art.update(art)

        xbmcgui.ListItem = ListItem
        xbmcvfs = types.ModuleType("xbmcvfs")
        places = {"special://logpath": kodi.data,
                  "special://profile/addon_data/plugin.video.youtube": os.path.join(kodi.data, "youtube")}
        xbmcvfs.translatePath = lambda path: places.get(path, path)
        xbmcvfs.exists = lambda path: path in kodi.files or os.path.exists(path)
        engine = types.ModuleType("ytcast_ytdlp")

        class Engine(object):
            """A stand-in for yt-dlp for YouTube Cast Receiver"""

            def __init__(self, data_dir, log=None, android=False):
                self.prepared = 0

            def ready(self):
                return kodi.engine_ready

            def runtime(self):
                return "deno"

            def prepare(self, status=None):
                self.prepared += 1
                kodi.engine_ready = True

            def lookup(self, video_id, quality, av1):
                kodi.lookups.append((video_id, quality, av1))
                kodi.lookup_gate.wait(5)
                if video_id in kodi.engine_fail:
                    raise Exception("[youtube] %s: Video unavailable" % video_id)
                folder = os.path.join(kodi.data, "manifests")
                os.makedirs(folder, exist_ok=True)
                path = os.path.join(folder, "%s.mpd" % video_id)
                with open(path, "w") as f:
                    f.write("<MPD>%s</MPD>" % video_id)
                return {"path": path, "mimetype": "application/dash+xml",
                        "headers": "User-Agent=Mozilla%2F5.0", "title": "Dark Christmas", "artist": "TARJA",
                        "thumbnail": "https://i.ytimg.com/x.jpg", "duration": 281, "live": False}

        engine.Engine = Engine
        return {"xbmc": xbmc, "xbmcaddon": xbmcaddon, "xbmcgui": xbmcgui, "xbmcvfs": xbmcvfs,
                "ytcast_ytdlp": engine}


class ServiceTest(unittest.TestCase):
    def setUp(self):
        self.yt = FakeYouTube()
        self.tmp = tempfile.mkdtemp()
        self.kodi = Kodi(self.tmp)
        self.saved = {k: sys.modules.get(k) for k in ("xbmc", "xbmcaddon", "xbmcgui", "xbmcvfs", "ytcast_ytdlp")}
        sys.modules.update(self.kodi.modules())
        from ytcast import protocol, kodi_player, kodi_service
        self.protocol = protocol
        self.base = protocol.BASE
        protocol.BASE = self.yt.base
        importlib.reload(kodi_player)
        importlib.reload(kodi_service)  # with this test's Kodi
        spec = importlib.util.spec_from_file_location("ytcast_service", os.path.join(ADDON, "service.py"))
        self.module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.module)
        self.service = self.module.Service()
        self.thread = threading.Thread(target=self.service.run, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.kodi.abort = True
        self.thread.join(10)
        self.protocol.BASE = self.base
        for k, v in self.saved.items():
            if v is None:
                sys.modules.pop(k, None)
            else:
                sys.modules[k] = v
        self.yt.close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def dial(self, method, path, body=None):
        c = http.client.HTTPConnection("127.0.0.1", self.service.dial.port, timeout=10)
        c.request(method, path, body=body)
        r = c.getresponse()
        data = r.read().decode()
        c.close()
        return r, data

    def test_edit_lists(self):
        """What isn't music, handed over by Kinopilot"""
        home = self.kodi.home
        self.assertTrue(wait_for(lambda: home.get("ytcast.skips"), 10))
        self.service.monitor.onNotification("kinopilot", "Other.ytcast.skips", json.dumps({"ask": "k1", "clips": []}))
        self.assertTrue(wait_for(lambda: "k1" in home.get("ytcast.skips.answer", ""), 5))
        self.service.monitor.onNotification("kinopilot", "Other.ytcast.skips_clear", json.dumps({"ask": "k2"}))
        self.assertTrue(wait_for(lambda: "k2" in home.get("ytcast.skips.answer", ""), 5))
        self.assertEqual({"ask": "k2", "removed": 0, "failed": []}, json.loads(home["ytcast.skips.answer"]))

    def sent(self, name):
        return [f for q, f in self.yt.sent if f.get("req0__sc") == name or name in f.values()]

    def test_cast(self):
        k, yt = self.kodi, self.yt
        self.assertTrue(wait_for(lambda: self.service.dial is not None and
                                 all(s.connected for s in self.service.sessions.values()), 10))
        self.assertEqual(sorted(yt.sids.values()), ["cl", "m"])
        self.assertTrue(any("#30100" in n and "Living room" in n for n in k.notes))  # the first-start hint

        # Found on the network
        if self.service.ssdp:
            c = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            c.settimeout(3)
            c.sendto(b"M-SEARCH * HTTP/1.1\r\nHOST: 239.255.255.250:1900\r\nMAN: \"ssdp:discover\"\r\nMX: 1\r\n"
                     b"ST: urn:dial-multiscreen-org:service:dial:1\r\n\r\n", ("127.0.0.1", 1900))
            while True:
                data = c.recv(4096).decode()
                if self.service.uuid in data:
                    break
            c.close()
            self.assertIn(":%d/ssdp/device-desc.xml" % self.service.dial.port, data)
        r, body = self.dial("GET", "/ssdp/device-desc.xml")
        self.assertIn("<friendlyName>Living room</friendlyName>", body)
        r, body = self.dial("GET", "/apps/YouTube")
        self.assertIn("<state>running</state>", body)

        # Paired
        r, _ = self.dial("POST", "/apps/YouTube", "pairingCode=1111-2222&theme=cl")
        self.assertEqual(r.status, 200)
        self.assertEqual(yt.paired[-1]["pairing_code"], "1111-2222")
        self.assertEqual(yt.paired[-1]["screen_name"], "Living room")
        payload = {"devices": json.dumps([device("p1", "Pixel")]),
                   "connectionEventDetails": json.dumps({"deviceId": "p1", "ui": "true"})}
        body = json.dumps([[3, ["loungeStatus", payload]]])
        yt.push("%d\n%s\n" % (len(body), body))
        self.assertTrue(wait_for(lambda: any("#30101" in n and "Pixel" in n for n in k.notes)))
        self.assertTrue(wait_for(lambda: self.sent("onStateChange")))

        # Cast a video
        body = json.dumps([[4, ["setPlaylist", {"listId": "L1", "videoId": "dQw4w9WgXcQ", "currentIndex": "0",
                                                "videoIds": "dQw4w9WgXcQ,aaaaaaaaaaa", "currentTime": "12"}]]])
        yt.push("%d\n%s\n" % (len(body), body))
        self.assertTrue(wait_for(lambda: k.played))
        self.assertEqual(k.played, ["plugin://plugin.video.youtube/play/?video_id=dQw4w9WgXcQ&seek=12"])
        self.assertTrue(wait_for(lambda: any(f.get("req0_state") == "3" for q, f in yt.sent)))  # loading
        self.service.player.onAVStarted()
        self.assertTrue(wait_for(lambda: any(f.get("req0__sc") == "onStateChange" and f.get("req0_state") == "1"
                                             and f.get("req0_duration") == "300" for q, f in yt.sent)))
        self.assertEqual(k.audio_now, 1)  # the YouTube add-on started the dub: the original plays instead

        # The phone picks the dub after all
        body = json.dumps([[5, ["setAudioTrack", {"videoId": "dQw4w9WgXcQ", "audioTrackId": "pl.10"}]]])
        yt.push("%d\n%s\n" % (len(body), body))
        self.assertTrue(wait_for(lambda: k.audio_now == 0))

        # Volume from the phone
        body = json.dumps([[6, ["setVolume", {"volume": "30", "muted": "false"}]]])
        yt.push("%d\n%s\n" % (len(body), body))
        self.assertTrue(wait_for(lambda: k.volume["volume"] == 30))
        self.assertTrue(wait_for(lambda: any(f.get("req0__sc") == "onVolumeChanged" and f.get("req0_volume") == "30"
                                             for q, f in yt.sent)))

        # The end of the video brings the next one
        self.service.player.onPlayBackEnded()
        self.assertTrue(wait_for(lambda: len(k.played) == 2))
        self.assertEqual(k.played[1], "plugin://plugin.video.youtube/play/?video_id=aaaaaaaaaaa")

        # Kodi stops: the receiver says goodbye on both sessions
        self.kodi.abort = True
        self.thread.join(10)
        self.assertFalse(self.thread.is_alive())
        goodbyes = [q["theme"] for q, f in yt.sent if f.get("req0__sc") == "loungeScreenDisconnected"]
        self.assertEqual(sorted(goodbyes), ["cl", "m"])
        self.assertFalse(any("Traceback" in line or "failed" in line for line in k.log), k.log)

    def kodi_logs(self, text):
        with open(os.path.join(self.tmp, "kodi.log"), "a", encoding="utf-8") as f:
            f.write(text)

    def break_twice(self):
        """A cast whose stream YouTube stops sending a minute in, twice"""
        k, yt = self.kodi, self.yt
        kodi_logs = self.kodi_logs
        kodi_logs("Starting Kodi\n")
        self.assertTrue(wait_for(lambda: self.service.receiver is not None and
                                 all(s.connected for s in self.service.sessions.values()), 10))
        payload = {"devices": json.dumps([device("p1", "Pixel")]),
                   "connectionEventDetails": json.dumps({"deviceId": "p1", "ui": "true"})}
        self.service.receiver.launch("cl")
        body = json.dumps([[3, ["loungeStatus", payload]], [4, ["setPlaylist", {
            "listId": "L1", "videoId": "dQw4w9WgXcQ", "currentIndex": "0", "videoIds": "dQw4w9WgXcQ"}]]])
        yt.push("%d\n%s\n" % (len(body), body))
        self.assertTrue(wait_for(lambda: k.played))
        kodi_logs(SIGN_IN)
        self.service.player.onAVStarted()
        self.assertTrue(wait_for(lambda: any(f.get("req0_state") == "1" for q, f in yt.sent)))  # playing
        kodi_logs(FAILED + STALLED)
        self.assertTrue(wait_for(lambda: len(k.played) == 2))
        self.assertEqual(k.played[1], "plugin://plugin.video.youtube/play/?video_id=dQw4w9WgXcQ&seek=9")
        self.assertEqual(k.player_calls, ["stop"])  # the broken picture goes at once
        self.assertTrue(wait_for(lambda: any(x and "#30107" in x[1] and "#30116 60" in x[1] for x in k.progress)))
        self.service.player.onPlayBackStopped()  # Kodi's, for the stop: the cast is still on
        self.service.player.onAVStarted()
        time.sleep(1.5)
        self.assertEqual(len(k.played), 2)
        kodi_logs(FAILED + STALLED)
        self.assertTrue(wait_for(lambda: k.player_calls == ["stop", "stop"]))
        self.assertTrue(wait_for(lambda: any(f.get("req0_state") == "4" for q, f in yt.sent)))  # stopped
        self.assertEqual(len(k.played), 2)

    def test_youtube_stops_sending(self):
        """Asked for again once, then stopped; the TV offers the YouTube add-on's sign-in, as it isn't signed in
        and YouTube asked for it"""
        k = self.kodi
        self.break_twice()
        self.assertTrue(wait_for(lambda: k.builtins))
        self.assertEqual(k.builtins, ["RunPlugin(plugin://plugin.video.youtube/sign/in/)"])
        self.assertEqual(len(k.questions), 1)
        message, yes, no, again = k.questions[0]
        self.assertIn("#30108", message)
        self.assertIn("#30109", message)
        self.assertEqual((yes[:6], no[:6], again[:6]), ("#30111", "#30112", "#30117"))
        self.assertEqual(len(k.played), 2)
        self.assertFalse(any("Traceback" in line or "failed" in line for line in k.log), k.log)

    def test_youtube_stops_sending_try_again(self):
        """Try again on the TV: the video plays again from where it stopped"""
        k = self.kodi
        k.custom_answer = 2
        self.break_twice()
        self.assertTrue(wait_for(lambda: len(k.played) == 3))
        self.assertEqual(k.played[2], "plugin://plugin.video.youtube/play/?video_id=dQw4w9WgXcQ&seek=9")
        self.assertEqual(k.builtins, [])
        self.assertTrue(wait_for(lambda: any(f.get("req0_state") == "3" for q, f in self.yt.sent[-3:])))  # loading

    def test_youtube_stops_sending_signed_in(self):
        """Signed in already: the TV says what happened, with Try again"""
        k = self.kodi
        k.answer = False
        os.makedirs(os.path.join(self.tmp, "youtube"))
        with open(os.path.join(self.tmp, "youtube", "access_manager.json"), "w", encoding="utf-8") as f:
            json.dump({"access_manager": {"current_user": 0, "users": {"0": {"refresh_token": "tv|||"}}}}, f)
        self.break_twice()
        self.assertTrue(wait_for(lambda: k.questions))
        message, yes, no, again = k.questions[0]
        self.assertIn("#30108", message)
        self.assertNotIn("#30109", message)  # no sign-in words
        self.assertNotIn("#30110", message)
        self.assertEqual((yes[:6], no[:6], again), ("#30117", "#30118", None))
        time.sleep(1.5)
        self.assertEqual((len(k.played), k.builtins), (2, []))
        self.assertFalse(any("Traceback" in line or "failed" in line for line in k.log), k.log)

    def test_doesnt_start(self):
        """The YouTube add-on doesn't hand the video over in time, twice: Kodi's "Playback failed" box makes way
        for the receiver's own words and the sign-in question"""
        k, yt = self.kodi, self.yt
        self.kodi_logs("Starting Kodi\n")
        self.assertTrue(wait_for(lambda: self.service.receiver is not None and
                                 all(s.connected for s in self.service.sessions.values()), 10))
        payload = {"devices": json.dumps([device("p1", "Pixel")]),
                   "connectionEventDetails": json.dumps({"deviceId": "p1", "ui": "true"})}
        self.service.receiver.launch("cl")
        body = json.dumps([[3, ["loungeStatus", payload]], [4, ["setPlaylist", {
            "listId": "L1", "videoId": "dQw4w9WgXcQ", "currentIndex": "0", "videoIds": "dQw4w9WgXcQ",
            "currentTime": "40"}]]])
        yt.push("%d\n%s\n" % (len(body), body))
        self.assertTrue(wait_for(lambda: k.played))
        url = "plugin://plugin.video.youtube/play/?video_id=dQw4w9WgXcQ&seek=40"
        k.playing = False
        self.kodi_logs(SIGN_IN + NOT_OPENED % url)
        k.failure_box = True
        self.assertTrue(wait_for(lambda: len(k.played) == 2))
        self.assertEqual(k.played[1], url)
        self.assertTrue(wait_for(lambda: any(x and "#30113" in x[1] for x in k.progress)))
        self.assertTrue(wait_for(lambda: not k.failure_box))
        k.playing = False
        self.kodi_logs(NOT_OPENED % url)
        k.failure_box = True
        self.assertTrue(wait_for(lambda: k.questions))
        self.assertFalse(k.failure_box)
        self.assertIn("#30114", k.questions[0][0])
        self.assertIn("#30109", k.questions[0][0])
        self.assertTrue(wait_for(lambda: any(f.get("req0_state") == "4" for q, f in yt.sent)))  # stopped
        self.assertEqual(len(k.played), 2)
        self.assertFalse(any("Traceback" in line for line in k.log), k.log)

    def test_slow_start(self):
        """A cast that takes long to start: after a few seconds Kodi's small progress bar counts down, and goes
        when the video plays"""
        k, yt = self.kodi, self.yt
        self.assertTrue(wait_for(lambda: self.service.receiver is not None and
                                 all(s.connected for s in self.service.sessions.values()), 10))
        payload = {"devices": json.dumps([device("p1", "Pixel")]),
                   "connectionEventDetails": json.dumps({"deviceId": "p1", "ui": "true"})}
        self.service.receiver.launch("cl")
        body = json.dumps([[3, ["loungeStatus", payload]], [4, ["setPlaylist", {
            "listId": "L1", "videoId": "dQw4w9WgXcQ", "currentIndex": "0", "videoIds": "dQw4w9WgXcQ"}]]])
        yt.push("%d\n%s\n" % (len(body), body))
        self.assertTrue(wait_for(lambda: k.played))
        time.sleep(2)
        self.assertEqual(k.progress, [])  # most casts start within a few seconds: no bar for those
        self.service.player.asked_at -= 10  # as if it had been asking for 12 s
        self.assertTrue(wait_for(lambda: any(x and "#30115" in x[1] and "#30116 48" in x[1] for x in k.progress)))
        percent = [x[0] for x in k.progress if x][-1]
        self.assertTrue(18 <= percent <= 22, percent)
        self.service.player.onAVStarted()
        self.assertTrue(wait_for(lambda: k.progress[-1] is None))

    def receiver_threads(self):
        """The receiver's threads still running: its own and its DIAL server's"""
        def ours(t):
            target = getattr(t, "_target", None)
            owner = getattr(target, "__self__", None)
            names = (getattr(target, "__module__", None) or "", type(owner).__module__ if owner else "")
            return t.is_alive() and any(n.startswith("ytcast") for n in names)
        return [t for t in threading.enumerate() if ours(t)]

    def test_stops_quickly(self):
        """Kodi waits for every thread of the add-on when it stops it (to update it, say), and kills it after
        5 s: all of them end within 2 s, a phone's open DIAL connection (kept alive) included"""
        k = self.kodi
        self.assertTrue(wait_for(lambda: self.service.receiver is not None and
                                 all(s.connected for s in self.service.sessions.values()), 10))
        phone = http.client.HTTPConnection("127.0.0.1", self.service.dial.port, timeout=10)
        phone.request("GET", "/apps/YouTube")
        phone.getresponse().read()  # the connection stays open, as the app keeps it
        self.assertTrue(self.receiver_threads())
        start = time.time()
        k.abort = True
        self.thread.join(10)
        self.assertTrue(wait_for(lambda: not self.receiver_threads(), 10), self.receiver_threads())
        took = time.time() - start
        phone.close()
        self.assertLess(took, 2.0, "took %.1f s" % took)

    def test_stops_quickly_with_a_slow_youtube(self):
        """YouTube taking its time over the goodbyes: the sessions say it at once, and wait 2 s at most"""
        k = self.kodi
        self.assertTrue(wait_for(lambda: self.service.receiver is not None and
                                 all(s.connected for s in self.service.sessions.values()), 10))
        self.assertEqual(len(self.service.sessions), 2)
        for session in self.service.sessions.values():
            real = session.http.request

            def slow(method, url, form=None, timeout=20, real=real):
                if form and "loungeScreenDisconnected" in str(form):
                    time.sleep(min(timeout, 1.5))
                return real(method, url, form=form, timeout=timeout)
            session.http.request = slow
        start = time.time()
        k.abort = True
        self.thread.join(10)
        self.assertTrue(wait_for(lambda: not self.receiver_threads(), 10), self.receiver_threads())
        took = time.time() - start
        self.assertLess(took, 2.5, "took %.1f s" % took)

    def connect_and_cast(self, video_ids, at="0"):
        k, yt = self.kodi, self.yt
        self.assertTrue(wait_for(lambda: self.service.receiver is not None and
                                 all(s.connected for s in self.service.sessions.values()), 10))
        payload = {"devices": json.dumps([device("p1", "Pixel")]),
                   "connectionEventDetails": json.dumps({"deviceId": "p1", "ui": "true"})}
        self.service.receiver.launch("cl")
        body = json.dumps([[3, ["loungeStatus", payload]], [4, ["setPlaylist", {
            "listId": "L1", "videoId": video_ids[0], "currentIndex": "0", "videoIds": ",".join(video_ids),
            "currentTime": at}]]])
        yt.push("%d\n%s\n" % (len(body), body))

    def test_ytdlp(self):
        """Played through yt-dlp: looked up on its own thread (the progress bar says so), played from the
        manifest through InputStream Adaptive, from where the phone asked; the next video looked up ahead"""
        k, yt = self.kodi, self.yt
        k.settings["player"] = "ytdlp"
        k.addons = {"script.module.ytcast.ytdlp", "inputstream.adaptive", "plugin.video.youtube"}
        self.service.player.prepare_engine()  # as the service's tick does
        self.assertTrue(wait_for(lambda: any("#30121" in n for n in k.notes)))  # ready, the first time
        k.lookup_gate.clear()
        self.connect_and_cast(["dlrQFzLneY4", "aaaaaaaaaaa"], at="12")
        self.assertTrue(wait_for(lambda: k.lookups))
        self.assertEqual(k.lookups[0], ("dlrQFzLneY4", 1080, False))
        self.assertTrue(wait_for(lambda: any(x and "#30119" in x[1] for x in k.progress)))  # looking it up
        self.assertTrue(wait_for(lambda: any(f.get("req0_state") == "3" for q, f in yt.sent)))  # loading
        self.assertEqual(k.items, [])
        k.lookup_gate.set()
        self.assertTrue(wait_for(lambda: k.items))
        path, item = k.items[0]
        port = self.service.dial.port
        self.assertEqual(path, "http://127.0.0.1:%d/manifest/dlrQFzLneY4.mpd" % port)
        with urllib.request.urlopen(path, timeout=5) as response:  # as InputStream Adaptive reads it
            self.assertEqual(response.read(), b"<MPD>dlrQFzLneY4</MPD>")
            self.assertEqual(response.headers["Content-Type"], "application/dash+xml")
        for other in ("other.mpd", "..%2Fmanifests%2FdlrQFzLneY4.mpd", "%2Fetc%2Fpasswd"):
            with self.assertRaises(urllib.error.HTTPError) as caught:
                urllib.request.urlopen("http://127.0.0.1:%d/manifest/%s" % (port, other), timeout=5)
            self.assertEqual(caught.exception.code, 404)
        self.assertEqual(item.mimetype, "application/dash+xml")
        self.assertFalse(item.lookup)
        self.assertEqual(item.properties["inputstream"], "inputstream.adaptive")
        self.assertEqual(item.properties["inputstream.adaptive.stream_headers"], "User-Agent=Mozilla%2F5.0")
        self.assertNotIn("inputstream.adaptive.manifest_headers", item.properties)  # its own server, no headers
        self.assertEqual(item.properties["StartOffset"], "12")
        self.assertEqual(item.tag.values, {"title": "Dark Christmas", "artists": ["TARJA"]})
        self.assertEqual(item.art["thumb"], "https://i.ytimg.com/x.jpg")
        self.assertNotIn("plugin://", " ".join(k.played))  # not through the YouTube add-on
        self.service.player.onAVStarted()
        self.assertTrue(wait_for(lambda: k.progress and k.progress[-1] is None))
        self.assertTrue(wait_for(lambda: any(f.get("req0_state") == "1" for q, f in yt.sent)))  # playing
        self.assertTrue(wait_for(lambda: ("aaaaaaaaaaa", 1080, False) in k.lookups))  # the next one, ahead
        self.service.player.onPlayBackEnded()
        self.assertTrue(wait_for(lambda: len(k.items) == 2))
        self.assertEqual(k.items[1][0], "http://127.0.0.1:%d/manifest/aaaaaaaaaaa.mpd" % port)
        self.assertEqual(len(k.lookups), 2)  # played from the lookup made ahead of time
        self.assertNotIn("StartOffset", k.items[1][1].properties)
        self.assertFalse(any("Traceback" in line for line in k.log), k.log)

    def test_ytdlp_updated(self):
        """The yt-dlp add-on updated while the service runs: its new code is used from the next lookup on, and
        what the old code looked up ahead isn't played"""
        k = self.kodi
        k.settings["player"] = "ytdlp"
        k.addons = {"script.module.ytcast.ytdlp", "inputstream.adaptive"}
        k.engine_ready = True
        self.connect_and_cast(["dlrQFzLneY4", "aaaaaaaaaaa"])
        self.assertTrue(wait_for(lambda: k.items))
        self.service.player.onAVStarted()
        self.assertTrue(wait_for(lambda: ("aaaaaaaaaaa", 1080, False) in k.lookups))  # ahead, with the old code
        self.assertTrue(wait_for(lambda: any("ahead of time" in line for line in k.log)))
        lib = os.path.join(k.data, "engine-addon", "lib", "ytcast_ytdlp")
        os.makedirs(lib)
        with open(os.path.join(lib, "__init__.py"), "w") as f:
            f.write("class Engine(object):\n"
                    "    def __init__(self, data_dir, log=None, android=False):\n        pass\n"
                    "    def ready(self):\n        return True\n"
                    "    def runtime(self):\n        return 'deno'\n"
                    "    def prepare(self, status=None):\n        pass\n"
                    "    def lookup(self, video_id, quality, av1):\n"
                    "        return {'path': 'https://new.example/%s.mpd' % video_id, 'mimetype': 'application/dash+xml',\n"
                    "                'headers': '', 'title': '', 'artist': '', 'thumbnail': '', 'duration': 0,\n"
                    "                'live': False}\n")
        k.engine_version = "0.1.1"
        self.service.player.onPlayBackEnded()
        self.assertTrue(wait_for(lambda: len(k.items) == 2))
        self.assertEqual(k.items[1][0], "https://new.example/aaaaaaaaaaa.mpd")
        self.assertTrue(any("0.1.1 in use from now on (was 0.1.0)" in line for line in k.log))
        self.assertFalse(any("Traceback" in line for line in k.log), k.log)

    def cast_playing(self):
        """A cast that plays (through the YouTube add-on)"""
        k = self.kodi
        self.connect_and_cast(["dlrQFzLneY4"])
        self.assertTrue(wait_for(lambda: k.playing))
        self.service.player.onAVStarted()
        # All of it told: which video, its title, and at last whether it was saved before
        self.assertTrue(wait_for(lambda: k.home.get("ytcast.video_id") == "dlrQFzLneY4"
                                 and k.home.get("ytcast.saved") is not None))

    def queue(self):
        return json.loads(self.kodi.home.get("ytcast.save.queue") or '{"jobs": [], "done": []}')

    def fake_saver(self, fail=None, in_library=True, gate=None):
        saves = []
        seen = self.seen_states = []
        home = self.kodi.home
        test = self

        class Saver(object):
            def save(self, video_id, library, max_height=2160, hevc=True, av1=False, status=None, cancelled=None):
                saves.append((video_id, library, max_height, hevc))
                if gate is not None:
                    while not gate.is_set():
                        if cancelled():
                            raise Exception("stopped")
                        time.sleep(0.01)
                for step, fraction in (("looking", None), ("video", 0.5), ("audio", 1.0), ("convert", 0.4),
                                       ("tagging", None), ("library", None)):
                    status(step, fraction)
                    time.sleep(0.02)
                    running = {}
                    for _ in range(100):  # what a remote app reads, once Kodi's thread has had the news
                        running = (test.queue()["jobs"] or [{}])[0]
                        if running.get("step") == step:
                            break
                        time.sleep(0.01)
                    seen.append((running.get("state"), running.get("step"), running.get("percent")))
                if fail:
                    error = Exception("no ffmpeg here")
                    error.kind = fail
                    raise error
                return {"file": video_id == "dlrQFzLneY4" and "TARJA - Dark Christmas.mkv" or video_id + ".mkv",
                        "title": "Dark Christmas", "artists": ["Tarja"], "status": "musicbrainz", "sure": True,
                        "note": "", "kept": None, "in_library": in_library}
        self.service.player.saver = lambda: Saver()
        return saves

    def test_automatic_without_inputstream_adaptive(self):
        """yt-dlp plays through InputStream Adaptive: without it, Automatic takes the YouTube add-on"""
        k = self.kodi
        k.addons = {"plugin.video.youtube", "script.module.ytcast.ytdlp"}
        self.connect_and_cast(["dlrQFzLneY4"])
        self.assertTrue(wait_for(lambda: k.played))
        self.assertTrue(k.played[0].startswith("plugin://plugin.video.youtube/"), k.played)
        self.assertEqual(k.lookups, [])

    def test_save_to_library(self):
        """Save asked by a remote (already confirmed there) while a cast plays: the receiver's saver gets it,
        the small progress bar shows the steps, and the TV says where it went. The playing cast is a property
        remotes can read"""
        k = self.kodi
        k.addons = {"plugin.video.youtube", "script.module.ytcast.ytdlp", "inputstream.adaptive"}
        k.settings.update(library="/media/KitchenMedia/Wideo")
        self.service.settings_changed = True
        self.cast_playing()
        self.assertEqual(k.home["ytcast.title"], "TARJA - Dark Christmas")
        saves = self.fake_saver()
        self.service.monitor.onNotification("kinopilot", "Other.ytcast.save", '{"confirmed": true}')
        self.assertTrue(wait_for(lambda: any("#30162" in n for n in k.notes)))
        self.assertEqual(saves, [("dlrQFzLneY4", "/media/KitchenMedia/Wideo", 2160, True)])
        self.assertEqual(k.questions, [])  # confirmed by the remote: not asked again
        shown = [x[1] for x in k.progress if x]
        for step in (30154, 30155, 30156, 30157, 30159):
            self.assertTrue(any(("#%d" % step) in m for m in shown), (step, shown))
        self.assertTrue(any(x and x[0] == 50 and "#30155" in x[1] for x in k.progress))  # half the video
        self.assertIsNone(k.progress[-1])
        self.assertTrue(any("TARJA - Dark Christmas" in n for n in k.notes if "#30162" in n))
        # what remote apps read of it: each step as it went, then the result
        self.assertEqual(self.seen_states, [("saving", "looking", -1), ("saving", "video", 50),
                                            ("saving", "audio", 100), ("saving", "convert", 40),
                                            ("saving", "tagging", -1), ("saving", "library", -1)])
        self.assertTrue(any("#30173" in m for m in shown))
        self.assertTrue(wait_for(lambda: self.queue()["done"]))
        done = self.queue()["done"][0]
        self.assertEqual(self.queue()["jobs"], [])
        self.assertEqual({key: done[key] for key in ("id", "video_id", "state", "where", "title", "file", "sure",
                                                       "in_library")},
                         {"id": 1, "video_id": "dlrQFzLneY4", "state": "done", "where": "box",
                          "title": "TARJA - Dark Christmas", "file": "TARJA - Dark Christmas", "sure": True,
                          "in_library": True})
        self.assertIn("#30162", done["message"])
        # saved before: remotes can tell while it plays, once the file is there
        k.files.add(os.path.join("/media/KitchenMedia/Wideo", "TARJA - Dark Christmas.mkv"))
        self.assertTrue(wait_for(lambda: k.home.get("ytcast.saved") == "TARJA - Dark Christmas.mkv"))
        self.service.player.onPlayBackEnded()
        k.playing = False
        self.assertTrue(wait_for(lambda: k.home.get("ytcast.video_id") == ""))

    def test_program_menu(self):
        """YouTube Cast Receiver under Programs: Save "..." while a cast plays (chosen there, so not asked again),
        delivered to the service as JSONRPC.NotifyAll's ytcast.save; otherwise only the settings"""
        k = self.kodi
        from ytcast import menu
        importlib.reload(menu)  # with this test's Kodi
        menu.main()
        self.assertEqual(k.selects[-1], ["#30147 %s"])
        self.assertEqual(k.opened_settings, 1)
        k.addons = {"plugin.video.youtube", "script.module.ytcast.ytdlp", "inputstream.adaptive"}
        k.settings.update(library="/lib")
        self.service.settings_changed = True
        self.cast_playing()
        saves = self.fake_saver()
        menu.main()
        self.assertEqual(k.selects[-1], ["#30146 TARJA - Dark Christmas", "#30147 %s"])
        notify = [r for r in k.rpc_calls if r["method"] == "JSONRPC.NotifyAll"][-1]["params"]
        self.assertEqual((notify["sender"], notify["message"], notify["data"]),
                         ("service.ytcast", "ytcast.save", {"confirmed": True}))
        self.service.monitor.onNotification(notify["sender"], "Other." + notify["message"], json.dumps(notify["data"]))
        self.assertTrue(wait_for(lambda: saves))
        self.assertEqual(k.questions, [])

    def test_save_asks_and_picks_the_folder(self):
        """From the TV without confirmation: Kodi asks; the first time the library folder is chosen and kept"""
        k = self.kodi
        k.addons = {"plugin.video.youtube", "script.module.ytcast.ytdlp", "inputstream.adaptive"}
        k.browse_answer = "/media/KitchenMedia/Wideo/"
        self.cast_playing()
        saves = self.fake_saver()
        self.service.monitor.onNotification("service.ytcast", "Other.ytcast.save", "")
        self.assertTrue(wait_for(lambda: saves))
        self.assertIn("#30150 TARJA - Dark Christmas", k.questions[0][0])
        self.assertEqual(k.browsed[0][0], 0)  # a folder
        self.assertEqual(k.settings["library"], "/media/KitchenMedia/Wideo/")
        self.assertEqual(saves[0][1], "/media/KitchenMedia/Wideo/")

    def test_save_said_no(self):
        k = self.kodi
        k.addons = {"plugin.video.youtube", "script.module.ytcast.ytdlp", "inputstream.adaptive"}
        k.settings.update(library="/lib")
        self.service.settings_changed = True
        k.answer = False
        self.cast_playing()
        saves = self.fake_saver()
        self.service.monitor.onNotification("service.ytcast", "Other.ytcast.save", "")
        self.assertTrue(wait_for(lambda: k.questions))
        time.sleep(0.5)
        self.assertEqual(saves, [])

    def test_save_nothing_playing(self):
        k = self.kodi
        self.assertTrue(wait_for(lambda: self.service.receiver is not None))
        self.service.monitor.onNotification("kinopilot", "Other.ytcast.save", '{"confirmed": true}')
        self.assertTrue(wait_for(lambda: any("#30151" in n for n in k.notes)))
        self.service.monitor.onNotification("kinopilot", "Other.ytcast.save", '{"confirmed": true, "ask": "a1"}')
        self.assertTrue(wait_for(lambda: k.home.get("ytcast.save.answer")))
        self.assertEqual(json.loads(k.home["ytcast.save.answer"]), {"ask": "a1", "answer": "nothing"})

    def test_save_not_in_the_library(self):
        """Saved, but Kodi's library scan didn't take it: the TV says how to fix that, remote apps can tell"""
        k = self.kodi
        k.addons = {"plugin.video.youtube", "script.module.ytcast.ytdlp", "inputstream.adaptive"}
        k.settings.update(library="/media/KitchenMedia/Wideo")
        self.service.settings_changed = True
        self.cast_playing()
        self.fake_saver(in_library=False)
        self.service.monitor.onNotification("kinopilot", "Other.ytcast.save", '{"confirmed": true}')
        self.assertTrue(wait_for(lambda: any("#30174" in n for n in k.notes)))
        self.assertTrue(wait_for(lambda: self.queue()["done"]))
        self.assertIs(self.queue()["done"][0]["in_library"], False)

    def test_save_queue_from_a_remote(self):
        """Saves wait their turn: a remote sees them (ytcast.save.queue), gets an answer to each ask, can't add the
        same video twice, and can reorder and take them back"""
        k = self.kodi
        k.addons = {"plugin.video.youtube", "script.module.ytcast.ytdlp", "inputstream.adaptive"}
        k.settings.update(library="/media/KitchenMedia/Wideo")
        self.service.settings_changed = True
        self.cast_playing()
        gate = threading.Event()
        saves = self.fake_saver(gate=gate)

        def ask(token):
            self.service.monitor.onNotification("kinopilot", "Other.ytcast.save",
                                                json.dumps({"confirmed": True, "ask": token}))
            self.assertTrue(wait_for(lambda: '"%s"' % token in k.home.get("ytcast.save.answer", "")))
            return json.loads(k.home["ytcast.save.answer"])
        self.assertEqual(ask("one"), {"ask": "one", "answer": "queued", "id": 1, "ahead": 0})
        self.assertEqual(ask("again"), {"ask": "again", "answer": "duplicate", "id": 1})  # already saving
        self.assertTrue(any("#30176" in n for n in k.notes))
        # two more casts get in the queue behind it
        for video, token in (("aaaaaaaaaaa", "two"), ("bbbbbbbbbbb", "three")):
            self.service.receiver.playlist.current = dict(self.service.receiver.playlist.current, id=video)
            self.assertTrue(wait_for(lambda: k.home.get("ytcast.video_id") == video))
            self.assertEqual(ask(token)["answer"], "queued")
        self.assertTrue(wait_for(lambda: len(self.queue()["jobs"]) == 3))
        self.assertEqual([(j["video_id"], j["state"]) for j in self.queue()["jobs"]],
                         [("dlrQFzLneY4", "saving"), ("aaaaaaaaaaa", "waiting"), ("bbbbbbbbbbb", "waiting")])
        self.assertTrue(any(h and "#30178" in h for h in k.progress_headings))  # "2 waiting" on the TV
        ids = {j["video_id"]: j["id"] for j in self.queue()["jobs"]}
        self.service.monitor.onNotification("kinopilot", "Other.ytcast.save_move",
                                            json.dumps({"id": ids["bbbbbbbbbbb"], "position": 0}))
        self.assertTrue(wait_for(lambda: self.queue()["jobs"][1]["video_id"] == "bbbbbbbbbbb"))
        self.service.monitor.onNotification("kinopilot", "Other.ytcast.save_cancel",
                                            json.dumps({"id": ids["aaaaaaaaaaa"]}))
        self.assertTrue(wait_for(lambda: len(self.queue()["jobs"]) == 2))
        self.assertEqual(self.queue()["done"][0]["state"], "cancelled")
        gate.set()
        self.assertTrue(wait_for(lambda: not self.queue()["jobs"]))
        self.assertEqual([v for v, _, _, _ in saves], ["dlrQFzLneY4", "bbbbbbbbbbb"])
        self.assertEqual([(j["video_id"], j["state"]) for j in self.queue()["done"]],
                         [("bbbbbbbbbbb", "done"), ("dlrQFzLneY4", "done"), ("aaaaaaaaaaa", "cancelled")])

    def test_save_stopped_from_a_remote(self):
        k = self.kodi
        k.addons = {"plugin.video.youtube", "script.module.ytcast.ytdlp", "inputstream.adaptive"}
        k.settings.update(library="/media/KitchenMedia/Wideo")
        self.service.settings_changed = True
        self.cast_playing()
        self.fake_saver(gate=threading.Event())
        self.service.monitor.onNotification("kinopilot", "Other.ytcast.save", '{"confirmed": true}')
        self.assertTrue(wait_for(lambda: self.queue()["jobs"]))
        self.service.monitor.onNotification("kinopilot", "Other.ytcast.save_cancel",
                                            json.dumps({"id": self.queue()["jobs"][0]["id"]}))
        self.assertTrue(wait_for(lambda: self.queue()["done"] and not self.queue()["jobs"]))
        self.assertEqual(self.queue()["done"][0]["state"], "cancelled")
        self.assertIsNone(k.progress[-1])  # the TV's bar went

    def test_saved_before(self):
        """A video saved before (and still there): the TV asks before saving it again, unless the remote says
        "again" (it asked already)"""
        k = self.kodi
        k.addons = {"plugin.video.youtube", "script.module.ytcast.ytdlp", "inputstream.adaptive"}
        k.settings.update(library="/media/KitchenMedia/Wideo")
        self.service.settings_changed = True
        self.service.saved.set("dlrQFzLneY4", {"file": "TARJA - Dark Christmas.mkv", "at": 1,
                                               "library": "/media/KitchenMedia/Wideo"})
        self.cast_playing()
        self.assertEqual(k.home.get("ytcast.saved"), "")  # the file is gone: not saved any more
        k.files.add("/media/KitchenMedia/Wideo/TARJA - Dark Christmas.mkv")
        self.assertTrue(wait_for(lambda: k.home.get("ytcast.saved") == "TARJA - Dark Christmas.mkv"))
        saves = self.fake_saver()
        k.answer = False
        self.service.monitor.onNotification("kinopilot", "Other.ytcast.save", '{"confirmed": true, "ask": "x"}')
        self.assertTrue(wait_for(lambda: '"cancelled"' in k.home.get("ytcast.save.answer", "")))
        self.assertTrue(any("#30177" in q[0] for q in k.questions))
        self.assertEqual(saves, [])
        questions = len(k.questions)
        self.service.monitor.onNotification("kinopilot", "Other.ytcast.save",
                                            '{"confirmed": true, "again": true, "ask": "y"}')
        self.assertTrue(wait_for(lambda: '"queued"' in k.home.get("ytcast.save.answer", "")))
        self.assertEqual(len(k.questions), questions)  # not asked again
        self.assertTrue(wait_for(lambda: saves))

    def ask_save(self, token, **data):
        """What a remote is told about a save it asks for"""
        k = self.kodi
        self.service.monitor.onNotification("firefox", "Other.ytcast.save", json.dumps(dict(data, ask=token)))
        self.assertTrue(wait_for(lambda: '"%s"' % token in k.home.get("ytcast.save.answer", "")))
        return json.loads(k.home["ytcast.save.answer"])

    def test_save_a_link(self):
        """A remote sends a link: saved without a cast, one that plays isn't touched, and the TV isn't asked when
        the remote can (nobody may be there)"""
        k = self.kodi
        k.addons = {"plugin.video.youtube", "script.module.ytcast.ytdlp", "inputstream.adaptive"}
        k.settings.update(library="/media/KitchenMedia/Wideo")
        self.service.settings_changed = True
        self.assertTrue(wait_for(lambda: k.home.get("ytcast.version")))  # how a remote knows links are taken
        from ytcast import links
        self.addCleanup(setattr, links, "look_up_title", links.look_up_title)
        links.look_up_title = lambda video: "Dark Christmas"
        gate = threading.Event()
        saves = self.fake_saver(gate=gate)
        link = "https://www.youtube.com/watch?v=dlrQFzLneY4&list=RDMM&t=12s"
        self.assertEqual(self.ask_save("a", url=link, title="TARJA - [B]Dark[/B] Christmas", confirmed=True),
                         {"ask": "a", "answer": "queued", "id": 1, "ahead": 0})
        self.assertTrue(wait_for(lambda: self.queue()["jobs"]))
        self.assertEqual(self.queue()["jobs"][0]["title"], "TARJA - Dark Christmas")
        self.assertEqual(self.ask_save("b", url="https://youtu.be/dlrQFzLneY4", confirmed=True),
                         {"ask": "b", "answer": "duplicate", "id": 1})
        self.assertEqual(self.ask_save("c", url="https://example.com/watch?v=dlrQFzLneY4", confirmed=True),
                         {"ask": "c", "answer": "link"})
        self.assertFalse(any("#30184" in n for n in k.notes))  # the remote says it
        gate.set()
        self.assertTrue(wait_for(lambda: self.queue()["done"]))
        self.assertEqual(saves, [("dlrQFzLneY4", "/media/KitchenMedia/Wideo", 2160, True)])
        self.assertEqual((k.questions, k.played), ([], []))
        k.files.add("/media/KitchenMedia/Wideo/TARJA - Dark Christmas.mkv")
        self.assertEqual(self.ask_save("d", url=link, confirmed=True),
                         {"ask": "d", "answer": "saved", "file": "TARJA - Dark Christmas"})
        self.assertEqual(k.questions, [])
        self.assertEqual(self.ask_save("e", url=link, confirmed=True, again=True)["answer"], "queued")
        self.assertTrue(wait_for(lambda: len(saves) == 2))
        self.assertFalse(any("Traceback" in line for line in k.log), k.log)

    def test_save_a_link_unconfirmed(self):
        """A link from something that doesn't say it has asked: the TV asks. Without a title it's looked up"""
        k = self.kodi
        k.addons = {"plugin.video.youtube", "script.module.ytcast.ytdlp", "inputstream.adaptive"}
        k.settings.update(library="/lib")
        self.service.settings_changed = True
        saves = self.fake_saver()
        from ytcast import links
        self.addCleanup(setattr, links, "look_up_title", links.look_up_title)
        links.look_up_title = lambda video: "Nemo (Live)"
        k.answer = False
        self.assertEqual(self.ask_save("n", url="aaaaaaaaaaa")["answer"], "cancelled")
        self.assertIn("#30150 Nemo (Live)", k.questions[0][0])
        self.assertEqual(saves, [])
        links.look_up_title = lambda video: ""  # YouTube doesn't say: its id then
        k.answer = True
        self.assertEqual(self.ask_save("y", url="aaaaaaaaaaa")["answer"], "queued")
        self.assertIn("#30150 aaaaaaaaaaa", k.questions[1][0])
        self.service.monitor.onNotification("script", "Other.ytcast.save", '{"url": "https://example.com/"}')
        self.assertTrue(wait_for(lambda: any("#30184" in n for n in k.notes)))

    def test_links(self):
        from ytcast import links
        for link in ("https://www.youtube.com/watch?v=dlrQFzLneY4", "youtube.com/watch?t=3&v=dlrQFzLneY4#x",
                     "https://music.youtube.com/watch?v=dlrQFzLneY4&list=x", "https://m.youtube.com/watch?v=dlrQFzLneY4",
                     "https://youtu.be/dlrQFzLneY4?si=abc", "https://www.youtube.com/shorts/dlrQFzLneY4",
                     "https://www.youtube.com/live/dlrQFzLneY4?feature=share", " dlrQFzLneY4 ",
                     "https://www.youtube-nocookie.com/embed/dlrQFzLneY4"):
            self.assertEqual(links.video_id(link), "dlrQFzLneY4", link)
        for link in ("", None, 5, "https://www.youtube.com/", "https://www.youtube.com/@tarja", "https://youtu.be/",
                     "https://www.youtube.com/playlist?list=PLx", "https://notyoutube.com/watch?v=dlrQFzLneY4",
                     "https://youtube.com.example.org/watch?v=dlrQFzLneY4", "file:///watch?v=dlrQFzLneY4",
                     "https://www.youtube.com/watch?v=../../etc/x", "https://[bad", "javascript:alert(1)"):
            self.assertIsNone(links.video_id(link), link)
        self.assertEqual(links.clean_title(" A\n[COLOR red]B[/COLOR] [Live]\x07 "), "A B [Live]")
        self.assertEqual(len(links.clean_title("x" * 900)), 200)

        class Reply(object):
            def __init__(self, body):
                self.body = body

            def read(self, size):
                return self.body

            def __enter__(self):
                return self

            def __exit__(self, *_):
                pass
        asked = []

        def opener(url, timeout):
            asked.append(url)
            return Reply(b'{"title": "TARJA - Dark Christmas", "author_name": "Tarja"}')
        self.assertEqual(links.look_up_title("dlrQFzLneY4", opener), "TARJA - Dark Christmas")
        self.assertIn("watch%3Fv%3DdlrQFzLneY4", asked[0])
        self.assertEqual(links.look_up_title("dlrQFzLneY4", lambda url, timeout: Reply(b"Unauthorized")), "")

    def test_program_menu_queue(self):
        """The program menu lists the saves; one picked there can be stopped"""
        k = self.kodi
        from ytcast import menu
        importlib.reload(menu)
        k.home["ytcast.save.queue"] = json.dumps({"jobs": [
            {"id": 4, "video_id": "dlrQFzLneY4", "title": "TARJA - Dark Christmas", "state": "saving",
             "step": "video", "percent": 30, "where": "box"},
            {"id": 5, "video_id": "aaaaaaaaaaa", "title": "Nemo", "state": "waiting", "where": "box"}], "done": []})
        k.home["ytcast.video_id"] = "dlrQFzLneY4"  # already being saved: no Save "..." for it
        k.home["ytcast.title"] = "TARJA - Dark Christmas"
        k.select_answer = 1
        k.answer = True
        menu.main()
        self.assertEqual(k.selects[-1], ["#30179 TARJA - Dark Christmas (30%)", "#30180 Nemo", "#30147 %s"])
        self.assertTrue(any("#30182" in q[0] and "Nemo" in q[0] for q in k.questions))
        self.assertTrue(any(c["method"] == "JSONRPC.NotifyAll" and c["params"]["message"] == "ytcast.save_cancel"
                            and c["params"]["data"] == {"id": 5} for c in k.rpc_calls))

    def test_premium_login(self):
        """YouTube wants to see somebody: the TV says so once, remote apps see it for as long as it lasts, the program menu
        leads to what helps, and a video saved meanwhile says it has the usual sound"""
        k = self.kodi
        k.addons = {"plugin.video.youtube", "script.module.ytcast.ytdlp", "inputstream.adaptive"}
        # It says hello the first time. That mustn't come in between
        self.assertTrue(wait_for(lambda: any("#30100" in n for n in k.notes), 10))
        states, did = [{"there": True, "trouble": None, "since": None, "last": 1798700000, "today": 3}], []

        class Premium(object):
            def __init__(self, engine, data_dir):
                pass

            def state(self):
                return dict(states[0])

            def retry(self):
                did.append("retry")

            def forget(self):
                did.append("forget")

        self.saved["ytcast_ytdlp.premium"] = None
        sys.modules["ytcast_ytdlp.premium"] = types.SimpleNamespace(Premium=Premium)
        from ytcast import menu, premium_login
        importlib.reload(premium_login)
        importlib.reload(menu)
        self.service.check_login()
        self.assertIsNone(self.service.login_trouble)
        states[0] = {"there": True, "trouble": "check", "since": 5, "last": 1798700000, "today": 3}
        for _ in range(3):
            self.service.check_login()
        self.assertEqual(len([n for n in k.notes if "#30189" in n and "#30193" in n]), 1)
        self.assertEqual(self.queue()["login"]["trouble"], "check")
        self.assertIn("#30189", self.queue()["login"]["message"])
        # The program menu: what it is and what helps, or once more
        k.select_answer, k.custom_answer = 0, 2
        menu.main()
        self.assertEqual(k.selects[-1], ["#30189 %s", "#30147 %s"])
        self.assertIn("#30194", k.questions[-1][0])
        self.assertEqual(did, ["retry"])
        # A save meanwhile
        k.settings.update(library="/lib")
        self.service.settings_changed = True
        self.service.saving_news({"state": "done", "job": {"id": 1, "video_id": "dlrQFzLneY4", "title": "T"}, "result": {
            "file": "T.mkv", "sure": True, "in_library": True, "login": "check", "better_sound": False}})
        self.assertIn("#30200", k.notes[-1])
        self.service.saving_news({"state": "done", "job": {"id": 2, "video_id": "dlrQFzLneY4", "title": "T"}, "result": {
            "file": "T.mkv", "sure": True, "in_library": True, "login": None, "better_sound": True, "better_picture": False}})
        self.assertIn("#30201", k.notes[-1])
        # A new login: it's gone everywhere
        states[0] = {"there": True, "trouble": None, "since": None, "last": None, "today": 0}
        self.service.check_login()
        self.assertNotIn("login", self.queue())
        # From the settings: removed only when that's confirmed
        k.answer = True
        premium_login.dialog()
        self.assertIn("#30188", k.questions[-2][0])
        self.assertIn("#30198", k.questions[-1][0])
        self.assertEqual(did, ["retry", "forget"])

    def test_save_needs_ffmpeg(self):
        """No ffmpeg on LibreELEC: Kodi offers LibreELEC's ffmpeg tools"""
        k = self.kodi
        k.addons = {"plugin.video.youtube", "script.module.ytcast.ytdlp", "inputstream.adaptive",
                    "repository.libreelec.tv"}
        k.settings.update(library="/lib")
        self.service.settings_changed = True
        self.cast_playing()
        self.fake_saver(fail="ffmpeg")
        self.service.monitor.onNotification("kinopilot", "Other.ytcast.save", '{"confirmed": true}')
        self.assertTrue(wait_for(lambda: "InstallAddon(tools.ffmpeg-tools)" in k.builtins))
        self.assertTrue(any("#30165" in q[0] for q in k.questions))

    def test_save_without_the_ytdlp_addon(self):
        """Saving on this box needs the yt-dlp add-on: Kodi offers to install it"""
        k = self.kodi
        k.settings.update(library="/lib")
        self.service.settings_changed = True
        self.cast_playing()
        self.service.monitor.onNotification("kinopilot", "Other.ytcast.save", '{"confirmed": true}')
        self.assertTrue(wait_for(lambda: "InstallAddon(script.module.ytcast.ytdlp)" in k.builtins))
        self.service.monitor.onNotification("kinopilot", "Other.ytcast.save", '{"confirmed": true, "ask": "b2"}')
        self.assertTrue(wait_for(lambda: k.home.get("ytcast.save.answer")))
        self.assertEqual(json.loads(k.home["ytcast.save.answer"])["answer"], "engine")

    def test_ytdlp_cant_get_it(self):
        """yt-dlp can't get the video: a second try, then the TV says so (no sign-in for yt-dlp)"""
        k = self.kodi
        k.settings["player"] = "ytdlp"
        k.addons = {"script.module.ytcast.ytdlp", "inputstream.adaptive"}
        k.engine_ready = True
        k.engine_fail = {"dlrQFzLneY4"}
        k.answer = False
        self.connect_and_cast(["dlrQFzLneY4"])
        self.assertTrue(wait_for(lambda: k.questions))
        self.assertEqual(len(k.lookups), 2)
        message, yes, no, again = k.questions[0]
        self.assertIn("#30114", message)
        self.assertEqual((yes[:6], no[:6], again), ("#30117", "#30118", None))
        self.assertTrue(wait_for(lambda: any(f.get("req0_state") == "4" for q, f in self.yt.sent)))  # stopped
        self.assertEqual(k.items, [])

    def test_ytdlp_not_installed(self):
        """yt-dlp chosen in the settings without its add-on: Kodi offers to install it"""
        k = self.kodi
        self.assertTrue(wait_for(lambda: self.service.receiver is not None))
        k.settings["player"] = "ytdlp"
        self.service.monitor.onSettingsChanged()
        self.assertTrue(wait_for(lambda: "InstallAddon(script.module.ytcast.ytdlp)" in k.builtins))

    def test_nothing_to_play_with(self):
        k = self.kodi
        k.addons = set()
        self.assertTrue(wait_for(lambda: self.service.receiver is not None and
                                 all(s.connected for s in self.service.sessions.values()), 10))
        payload = {"devices": json.dumps([device("p1", "Pixel")]),
                   "connectionEventDetails": json.dumps({"deviceId": "p1", "ui": "true"})}
        self.service.receiver.launch("cl")
        body = json.dumps([[3, ["loungeStatus", payload]], [4, ["setPlaylist", {
            "listId": "L1", "videoId": "dQw4w9WgXcQ", "currentIndex": "0", "videoIds": "dQw4w9WgXcQ"}]]])
        self.yt.push("%d\n%s\n" % (len(body), body))
        self.assertTrue(wait_for(lambda: any("#30105" in n for n in k.notes)))
        self.assertTrue(wait_for(lambda: any(f.get("req0_state") == "4" for q, f in self.yt.sent)))  # stopped
        self.assertEqual(k.played, [])


if __name__ == "__main__":
    unittest.main()
