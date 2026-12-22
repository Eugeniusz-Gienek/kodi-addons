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

sys.path.insert(0, os.path.dirname(__file__))
from test_ytcast import ADDON, FakeYouTube, device, wait_for  # noqa: E402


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

    def modules(self):
        kodi = self
        xbmc = types.ModuleType("xbmc")
        xbmc.LOGINFO = 1
        xbmc.log = lambda message, level=1: kodi.log.append(message)

        class Monitor(object):
            def abortRequested(self):
                return kodi.abort

            def waitForAbort(self, t=0):
                time.sleep(min(t, 0.05))
                return kodi.abort

        class Player(object):
            def play(self, item):
                kodi.played.append(item)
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
            for addon in ("plugin.video.youtube", "plugin.video.tubed"):
                if addon in text:
                    return addon in kodi.addons
            return False

        def rpc(request):
            r = json.loads(request)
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
        xbmc.getInfoLabel = lambda label: "Kodi" if label == "System.FriendlyName" else ""
        xbmc.executeJSONRPC = rpc
        xbmc.ISO_639_2 = 1
        xbmc.convertLanguage = lambda code, fmt: {"en": "eng", "pl": "pol"}.get(code, code)

        xbmcaddon = types.ModuleType("xbmcaddon")

        class Addon(object):
            def getAddonInfo(self, key):
                return {"id": "service.ytcast", "path": ADDON, "profile": kodi.data, "name": "YouTube Cast Receiver",
                        "icon": "icon.png"}[key]

            def getSetting(self, key):
                return kodi.settings.get(key, "")

            def getSettingBool(self, key):
                return kodi.settings[key] == "true"

            def getSettingInt(self, key):
                return int(kodi.settings[key])

            def getLocalizedString(self, string_id):
                return "#%d %%s" % string_id

        xbmcaddon.Addon = Addon
        xbmcgui = types.ModuleType("xbmcgui")
        xbmcgui.NOTIFICATION_WARNING = "warning"

        class Dialog(object):
            def notification(self, heading, message, icon=None, time=0):
                kodi.notes.append(message)

        xbmcgui.Dialog = Dialog
        xbmcvfs = types.ModuleType("xbmcvfs")
        xbmcvfs.translatePath = lambda path: path
        return {"xbmc": xbmc, "xbmcaddon": xbmcaddon, "xbmcgui": xbmcgui, "xbmcvfs": xbmcvfs}


class ServiceTest(unittest.TestCase):
    def setUp(self):
        self.yt = FakeYouTube()
        self.tmp = tempfile.mkdtemp()
        self.kodi = Kodi(self.tmp)
        self.saved = {k: sys.modules.get(k) for k in ("xbmc", "xbmcaddon", "xbmcgui", "xbmcvfs")}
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
