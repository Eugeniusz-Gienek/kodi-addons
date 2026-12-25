# Copyright 2026 Eugeniusz-Gienek
# Licensed under the MIT License, see LICENSE.txt
"""mvtag's reading of names: file names and YouTube titles"""

import json
import os
import socket
import sys
import threading
import time
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "script.module.ytcast.ytdlp", "lib"))
from ytcast_ytdlp import mvtag  # noqa: E402

NAMES = [
    # as labels name their videos: the quoted part is the title
    ("TARJA 'Last Christmas' - Official Video", ("TARJA", "Last Christmas")),
    ("TARJA \u2018Frosttide\u2019 (Official Video)", ("TARJA", "Frosttide")),
    ('Lindsey Stirling "Crystallize" (Official Video)', ("Lindsey Stirling", "Crystallize")),
    ("NIGHTWISH 'Élan' [OFFICIAL VIDEO]", ("NIGHTWISH", "Élan")),
    ("TARJA 'Don't Stop Believin'' - Official Video", ("TARJA", "Don't Stop Believin'")),
    ("TARJA 'Railroads' - Live", ("TARJA", "Railroads (Live)")),
    ("TARJA 'Railroads' - Live at Wacken 2023", ("TARJA", "Railroads (Live at Wacken 2023)")),
    ('Tarja "Until My Last Breath" feat. Someone - Official Video', ("Tarja", "Until My Last Breath feat. Someone")),
    ("Epica 'Cry for the Moon' - Our Second Single from the Album", ("Epica", "Cry for the Moon")),
    ('Ayreon - "The Day That The World Breaks Down" (Official Video)',
     ("Ayreon", "The Day That The World Breaks Down (Official Video)")),
    # a cover that names its performer: that's the artist, not the original's
    ("KISS - I Was Made For Lovin' You (cover by @A & B feat. @C)", ("A & B feat. C", "I Was Made For Lovin' You (KISS Cover)")),
    # Without brackets: the song's own words stay the song's
    ("AC/DC - Highway To Hell cover by A&B (feat. C, D and E)", ("A&B", "Highway To Hell (feat. C, D and E) (AC/DC Cover)")),
    ("AC/DC - Thunderstruck cover by A feat. B", ("A feat. B", "Thunderstruck (AC/DC Cover)")),
    ("Nightwish - Nemo symphonic metal cover by A", ("A", "Nemo (Nightwish Cover)")),
    ("Nightwish - Nemo (one woman choir cover by A)", ("A", "Nemo (Nightwish Cover)")),
    ("Nightwish - Nemo (Metal Cover by Dianne)", ("Dianne", "Nemo (Nightwish Cover)")),
    ("Within Temptation - Ice Queen (performed by Within Temptation)",
     ("Within Temptation", "Ice Queen (performed by Within Temptation)")),
    # quotes that aren't a title: as before
    ("Johnny 'Guitar' Watson - Song", ("Johnny 'Guitar' Watson", "Song")),
    ("Guns N' Roses - Patience", ("Guns N' Roses", "Patience")),
    ("Dio - Rock 'n' Roll Children", ("Dio", "Rock 'n' Roll Children")),
    ("Rock 'n' Roll Children", (None, "Rock 'n' Roll Children")),
    # the usual: as before
    ("BEYOND THE BLACK - Reincarnation (OFFICIAL VIDEO)", ("BEYOND THE BLACK", "Reincarnation (OFFICIAL VIDEO)")),
    ("Theatre of Tragedy - Image", ("Theatre of Tragedy", "Image")),
    ("Beyond The Black feat. Elize Ryd - Hallelujah (Live)", ("Beyond The Black feat. Elize Ryd", "Hallelujah (Live)")),
    ("tarja - Frosttide [dlrQFzLneY4]", ("tarja", "Frosttide")),
]


class ParseTest(unittest.TestCase):
    def test_names(self):
        for name, expected in NAMES:
            self.assertEqual(mvtag.parse_stem(name), expected, name)

    def test_hint_for_a_label_title(self):
        """What mvtag searches MusicBrainz with for a video named like that"""
        artist, title = mvtag.parse_stem("TARJA 'Last Christmas' - Official Video")
        hint = mvtag.make_hint(artist, title)
        self.assertEqual((hint["mains"], hint["base"]), (["TARJA"], "Last Christmas"))


if __name__ == "__main__":
    unittest.main()


class FakeKodiTcp(object):
    """Kodi's TCP JSON-RPC: a notification first, then the answer in pieces (a character cut in two)"""

    def __init__(self):
        self.server = socket.socket()
        self.server.bind(("127.0.0.1", 0))
        self.server.listen(4)
        self.port = self.server.getsockname()[1]
        self.asked = []
        threading.Thread(target=self.serve, daemon=True).start()

    def serve(self):
        while True:
            try:
                conn, _ = self.server.accept()
            except OSError:
                return
            with conn:
                data = conn.recv(65536)
                if not data:
                    continue  # just a look whether something answers
                ask = json.loads(data)
                self.asked.append(ask)
                note = json.dumps({"jsonrpc": "2.0", "method": "VideoLibrary.OnScanStarted",
                                   "params": {"data": None, "sender": "xbmc"}})
                answer = json.dumps({"jsonrpc": "2.0", "id": ask["id"],
                                     "result": {"label": "Kawiarnia \u201eŻółć\u201d"}}, ensure_ascii=False).encode()
                cut = answer.index("Ż".encode()) + 1
                for piece in (note.encode() + b"\n", answer[:cut], answer[cut:]):
                    conn.sendall(piece)
                    time.sleep(0.05)

    def close(self):
        try:
            self.server.shutdown(socket.SHUT_RDWR)  # wakes the accept() waiting on its thread
        except OSError:
            pass
        self.server.close()


class KodiTcpTest(unittest.TestCase):
    def setUp(self):
        self.kodi = FakeKodiTcp()

    def tearDown(self):
        self.kodi.close()

    def test_call(self):
        """The answer found past Kodi's notification, put together from its pieces"""
        kodi = mvtag.KodiTcp("127.0.0.1", self.kodi.port)
        self.assertEqual(kodi.call("JSONRPC.Ping"), {"label": "Kawiarnia \u201eŻółć\u201d"})
        self.assertEqual(self.kodi.asked[-1]["method"], "JSONRPC.Ping")

    def test_found_without_kodi_conf(self):
        """No kodi.conf: Kodi's TCP port on the share's machine when it answers, nothing otherwise"""
        kodi = mvtag.find_kodi_tcp("root@127.0.0.1:/media/KitchenMedia/Wideo", port=self.kodi.port)
        self.assertEqual((kodi.host, kodi.port), ("127.0.0.1", self.kodi.port))
        self.kodi.close()
        self.assertIsNone(mvtag.find_kodi_tcp("/media/KitchenMedia/Wideo", port=self.kodi.port, wait=0.5))
        self.assertEqual(mvtag.kodi_host("/media/KitchenMedia/Wideo"), "localhost")

    def test_nothing_there(self):
        kodi = mvtag.KodiTcp("127.0.0.1", self.kodi.port)
        self.kodi.close()
        with self.assertRaises(mvtag.KodiError):
            kodi.call("JSONRPC.Ping", timeout=2)


class KodiSyncTest(unittest.TestCase):
    """mvtag telling Kodi about a renamed clip"""

    class Kodi(mvtag.Kodi):
        def __init__(self, busy):
            super().__init__("http://kodi.invalid/jsonrpc")
            self.busy = busy
            self.asked = []

        def call(self, method, params=None, timeout=60):
            if method == "XBMC.GetInfoBooleans":
                busy, self.busy = self.busy > 0, max(0, self.busy - 1)
                self.asked.append("busy" if busy else "idle")
                return {"Library.IsScanningVideo": busy}
            self.asked.append(method)
            return {"musicvideos": []} if method == "VideoLibrary.GetMusicVideos" else "OK"

        def wait_scan(self, limit=1800):
            pass

    def setUp(self):
        self.saved = (mvtag.LOGFILE, mvtag.QUIET)
        mvtag.LOGFILE, mvtag.QUIET = None, True  # no log file of an earlier run

    def tearDown(self):
        mvtag.LOGFILE, mvtag.QUIET = self.saved

    def test_waits_for_kodi_before_scanning(self):
        """Kodi's update command is a toggle: while Kodi scans or cleans, mvtag waits before asking for one"""
        kodi = self.Kodi(busy=2)
        old_sleep = mvtag.time.sleep
        mvtag.time.sleep = lambda s: None
        try:
            mvtag.kodi_sync(kodi, mvtag.Path("/nowhere"), [{"op": "rename", "src": "a.mkv", "dst": "TARJA - O Holy Night.mkv"}])
        finally:
            mvtag.time.sleep = old_sleep
        scan = kodi.asked.index("VideoLibrary.Scan")
        self.assertEqual(kodi.asked[scan - 1], "idle")
        self.assertEqual(kodi.asked.count("busy"), 2)
        self.assertEqual(kodi.asked[-1], "VideoLibrary.Clean")
