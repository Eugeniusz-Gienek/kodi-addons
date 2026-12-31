# Copyright 2026 Eugeniusz-Gienek
# Licensed under the MIT License, see LICENSE.txt
"""Saving a cast into the library: yt-dlp (a fake that makes real video files), real ffmpeg, real mvtag with
MusicBrainz' answers given, and a Kodi that notes what it's told"""

import contextlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import types
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "script.module.ytcast.ytdlp", "lib"))
from ytcast_ytdlp import mvtag, saver, sound  # noqa: E402

FFMPEG = shutil.which("ffmpeg")
HAVE_TOOLS = bool(FFMPEG and shutil.which("ffprobe"))


def make_video(path, size, vcodec, seconds=4):
    """A short clip with sound, like a merged YouTube download"""
    v = {"vp9": ["-c:v", "libvpx-vp9", "-b:v", "400k", "-deadline", "realtime", "-cpu-used", "8"],
         "h264": ["-c:v", "libx264", "-preset", "ultrafast"]}[vcodec]
    subprocess.run([FFMPEG, "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc2=size=%s:rate=25:duration=%d"
                    % (size, seconds), "-f", "lavfi", "-i", "sine=f=440:duration=%d" % seconds] + v +
                   ["-g", "25", "-c:a", "libopus", "-shortest", path], check=True)


class FakeYoutubeDL(object):
    """What the saver uses of yt-dlp: extract, then download into outtmpl, with progress hooks"""
    made = {"size": "1920x1080", "vcodec": "h264"}
    info = {}

    def __init__(self, options):
        self.options = options

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def extract_info(self, url, download=False):
        FakeYoutubeDL.asked = (url, self.options)
        return dict(self.info, webpage_url=url)

    def process_ie_result(self, info, download=True):
        target = self.options["outtmpl"]["default"].replace("%(ext)s", "mkv")
        for fmt in info["requested_formats"]:
            for hook in self.options["progress_hooks"]:
                hook({"status": "downloading", "info_dict": fmt, "downloaded_bytes": 50, "total_bytes": 100})
                hook({"status": "downloading", "info_dict": fmt, "downloaded_bytes": 100, "total_bytes": 100})
        make_video(target, self.made["size"], self.made["vcodec"])
        subprocess.run([FFMPEG, "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc2=size=640x360", "-frames:v", "1",
                        target.replace(".mkv", ".jpg")], check=True)
        return info


class DownloadCancelled(Exception):
    pass


class FakeEngine(object):
    def __init__(self):
        self.module = types.SimpleNamespace(YoutubeDL=FakeYoutubeDL,
                                            utils=types.SimpleNamespace(DownloadCancelled=DownloadCancelled))
        self.saving = 0

    def ready(self):
        return True

    def options(self, **more):
        return dict({"quiet": True}, **more)

    @contextlib.contextmanager
    def using_ytdlp(self):
        self.saving += 1
        try:
            yield self.module
        finally:
            self.saving -= 1


RECORDING = {
    "id": "rec-1", "title": "Dark Christmas", "first-release-date": "2023-11-10",
    "artist-credit": [{"name": "Tarja", "joinphrase": "", "artist": {"id": "art-1", "name": "Tarja"}}],
    "releases": [{"status": "Official", "date": "2023-11-10", "title": "Dark Christmas",
                  "release-group": {"id": "rg-1", "title": "Dark Christmas", "primary-type": "Album",
                                    "secondary-types": []}}]}


def fake_web_json(self, url, interval, data=None, cache_key=None, cache_if=None):
    """MusicBrainz, as far as these tests ask it: the video's address is linked to RECORDING"""
    fake_web_json.asked.append(url)
    if "/url?" in url:
        return {"relations": [{"recording": {"id": "rec-1"}}]} if "resource=" in url else None
    if "/recording/rec-1" in url:
        return RECORDING
    if "/artist/art-1" in url:
        return {"aliases": [], "genres": [{"name": "symphonic metal", "count": 9}]}
    return {"recordings": []}


class FakeKodi(object):
    """Kodi's JSON-RPC. As Kodi's scanner does (VideoInfoScanner), a scan takes the clips that have an .nfo, and
    remembers the folder by its videos' names, sizes and dates once it found something: while those stay the
    same, it skips the folder, whatever happens to the .nfo files. takes False: the folder isn't a music video
    source in Kodi. The update command is a toggle: asked while a scan or clean runs (busy), it stops that."""

    def __init__(self, home):
        self.home = home  # the folder scanned when no folder is given
        self.library = {}  # file name -> folder
        self.hashes = {}
        self.calls = []
        self.scanned = []
        self.takes = True
        self.scanning = []  # what Library.IsScanningVideo says next, one answer each time
        self.busy = 0  # Kodi scans or cleans: how many more looks Library.IsScanningVideo says so
        self.stopped = 0  # scans asked while busy, which stopped the running job instead
        self.sources = []  # Kodi's video sources; when set, a scan of a folder outside them does nothing

    def scan(self, folder):
        self.scanned.append(folder)
        if not self.takes:
            return
        folder = folder or (self.sources or [self.home])[0]
        videos = sorted(n for n in os.listdir(folder) if n.endswith(".mkv") and not n.startswith("."))
        stats = [os.stat(os.path.join(folder, n)) for n in videos]
        seen = [(n, s.st_size, int(s.st_mtime)) for n, s in zip(videos, stats)]
        key = os.path.realpath(folder)
        if self.hashes.get(key) == seen:
            return  # "Skipping dir due to no change"
        found = [n for n in videos if os.path.exists(os.path.join(folder, n[:-4] + ".nfo"))]
        self.library.update({n: folder for n in found})
        if found:
            self.hashes[key] = seen

    def __call__(self, request):
        r = json.loads(request)
        self.calls.append(r["method"])
        params = r.get("params") or {}
        if r["method"] == "XBMC.GetInfoBooleans":
            if self.scanning:
                answer = self.scanning.pop(0)
            else:
                answer = self.busy > 0
                self.busy = max(0, self.busy - 1)
            result = {"Library.IsScanningVideo": answer}
        else:
            result = {"Textures.GetTextures": {"textures": []}}.get(r["method"], "OK")
        if r["method"] == "Files.GetSources":
            result = {"sources": [{"file": f, "label": os.path.basename(f.rstrip("/"))} for f in self.sources]}
        if r["method"] == "VideoLibrary.Scan":
            folder = params.get("directory") or ""
            if self.busy:
                self.busy, self.stopped = 0, self.stopped + 1
            elif not folder or not self.sources or any(folder.startswith(f) for f in self.sources):
                self.scan(folder)
        if r["method"] == "VideoLibrary.GetMusicVideos":
            name = (params.get("filter") or {}).get("value")
            found = [{"musicvideoid": i + 1, "label": n, "file": os.path.join(folder, n)}
                     for i, (n, folder) in enumerate(sorted(self.library.items())) if name in (None, n)]
            result = {"musicvideos": found, "limits": {"start": 0, "end": len(found), "total": len(found)}}
        return json.dumps({"jsonrpc": "2.0", "id": r["id"], "result": result})


@unittest.skipUnless(HAVE_TOOLS, "needs ffmpeg and ffprobe")
class SaverTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.library = os.path.join(self.tmp, "Wideo")
        os.makedirs(self.library)
        make_video(os.path.join(self.library, "NIGHTWISH - Nemo.mkv"), "320x180", "h264", 2)
        self.data = os.path.join(self.tmp, "data")
        self.logged = []
        with open(os.path.join(self.library, "NIGHTWISH - Nemo.nfo"), "w", encoding="utf-8") as f:
            f.write("<musicvideo><title>Nemo</title><artist>Nightwish</artist></musicvideo>")
        self.kodi = FakeKodi(self.library)
        self.steps = []
        FakeYoutubeDL.made = {"size": "1920x1080", "vcodec": "h264"}
        FakeYoutubeDL.info = {
            "id": "dlrQFzLneY4", "title": "TARJA - Dark Christmas (Official Video)", "channel": "TARJA",
            "uploader": "earMUSIC", "upload_date": "20231110", "duration": 4,
            "requested_formats": [{"format_id": "137", "vcodec": "avc1", "acodec": "none", "height": 1080,
                                   "filesize": 4 << 20},
                                  {"format_id": "251", "vcodec": "none", "acodec": "opus", "filesize": 1 << 20}]}
        self.saved = (mvtag.Web.json, mvtag.Web.download, saver._RpcKodi.wait_scan)
        fake_web_json.asked = []
        mvtag.Web.json = fake_web_json
        mvtag.Web.download = lambda self, url, dest, interval=0.5: False  # no cover art
        saver._RpcKodi.wait_scan = lambda self, limit=1800: None

    def tearDown(self):
        mvtag.Web.json, mvtag.Web.download, saver._RpcKodi.wait_scan = self.saved
        shutil.rmtree(self.tmp, ignore_errors=True)

    def make(self, **kwargs):
        options = dict(log=self.logged.append, rpc=self.kodi)
        options.update(kwargs)
        return saver.Saver(FakeEngine(), self.data, **options)

    def status(self, step, fraction=None):
        self.steps.append((step, fraction))

    def test_save_1080(self):
        """Repacked, not converted; YouTube's thumbnail kept; mvtag names, tags and files it; Kodi told"""
        result = self.make().save("dlrQFzLneY4", self.library, status=self.status)
        self.assertEqual(result["file"], "TARJA - Dark Christmas.mkv")
        self.assertEqual((result["status"], result["sure"], result["kept"]), ("musicbrainz", True, None))
        self.assertEqual(result["artists"], ["Tarja"])
        names = sorted(os.listdir(self.library))
        self.assertEqual([n for n in names if n.startswith("TARJA")],
                         ["TARJA - Dark Christmas-fanart.jpg", "TARJA - Dark Christmas-thumb.jpg",
                          "TARJA - Dark Christmas.mkv", "TARJA - Dark Christmas.nfo"])
        self.assertNotIn(saver.WORK, names)  # the downloads are gone
        nfo = open(os.path.join(self.library, "TARJA - Dark Christmas.nfo"), encoding="utf-8").read()
        self.assertIn("<album>Dark Christmas</album>", nfo)
        self.assertIn("<year>2023</year>", nfo)
        self.assertIn("<genre>Symphonic Metal</genre>", nfo)
        # Its link, for Kodi's library; put in later by sound.py, it's in the same place, so mvtag has nothing to change
        line = '  <uniqueid type="youtube" default="true">dlrQFzLneY4</uniqueid>\n'
        self.assertIn(line, nfo)
        path = os.path.join(self.tmp, "x.nfo")
        with open(path, "w", encoding="utf-8") as f:
            f.write(nfo.replace(line, ""))
        self.assertIs(sound.write_nfo_id(path, "dlrQFzLneY4"), True)
        with open(path, encoding="utf-8") as f:
            self.assertEqual(f.read(), nfo)
        self.assertIs(sound.write_nfo_id(path, "dlrQFzLneY4"), False)
        self.assertTrue(any("url?resource=https%3A%2F%2Fwww.youtube.com%2Fwatch%3Fv%3DdlrQFzLneY4" in u
                            for u in fake_web_json.asked))  # MusicBrainz asked by the video's address first
        probe = saver.ffprobe("ffprobe", os.path.join(self.library, "TARJA - Dark Christmas.mkv"))
        self.assertEqual([s["codec_name"] for s in probe["streams"]], ["h264", "opus"])
        self.assertIn(self.library + os.sep, self.kodi.scanned)
        self.assertIs(result["in_library"], True)
        for step in ("looking", "video", "audio", "repack", "tagging", "library"):
            self.assertIn(step, [s for s, _ in self.steps])
        url, options = FakeYoutubeDL.asked
        self.assertEqual(url, "https://www.youtube.com/watch?v=dlrQFzLneY4")
        self.assertEqual(options["format_sort"], ["hdr:sdr", "res:2160", "fps", "vcodec:vp9", "br"])
        self.assertIn("ba[format_id!*=drc]", options["format"])

    def test_mvtag_keeps_the_link(self):
        """A link that's only in the .nfo, not in the file's tags, is still there after mvtag wrote the .nfo anew"""
        clip = {"probe": {"tags": {}}, "status": "tag", "credits": [], "nfo_text":
                '<musicvideo><uniqueid type="youtube" default="true">dlrQFzLneY4</uniqueid></musicvideo>'}
        plan = {"title": "Title", "home": ["Band"], "genres": [], "plot": ""}
        line = '<uniqueid type="youtube" default="true">dlrQFzLneY4</uniqueid>'
        self.assertIn(line, mvtag.build_nfo(clip, plan))
        clip.update(nfo_text=None)
        self.assertNotIn("uniqueid", mvtag.build_nfo(clip, plan))
        clip["probe"]["tags"]["purl"] = "https://youtu.be/dlrQFzLneY4"
        self.assertIn(line, mvtag.build_nfo(clip, plan))

    def test_save_not_taken_by_kodi(self):
        """Saved, but Kodi's scan doesn't take it (the folder isn't a music video source there): said so"""
        self.kodi.takes = False
        self.kodi.scanning = [False, True, False, True, False]  # idle; its scan; once more, another scan
        result = self.make().save("dlrQFzLneY4", self.library, status=self.status)
        self.assertEqual(result["file"], "TARJA - Dark Christmas.mkv")
        self.assertIs(result["in_library"], False)
        self.assertTrue(os.path.exists(os.path.join(self.library, "TARJA - Dark Christmas.mkv")))

    def test_save_while_kodi_is_busy(self):
        """Kodi still scans or cleans when the clip is ready (mvtag's clean after a rename): a scan asked now
        would stop that instead of scanning, so the saver waits until Kodi is done, then asks"""
        def status(step, fraction=None):
            self.steps.append((step, fraction))
            if step == "library":
                self.kodi.busy = 3
        result = self.make().save("dlrQFzLneY4", self.library, status=status)
        self.assertIs(result["in_library"], True)
        self.assertEqual(self.kodi.stopped, 0)

    def test_save_into_kodis_folder_name(self):
        """The library folder chosen as /var/media/..., Kodi's source as /media/... (the same folder on
        LibreELEC): Kodi's scan is asked for the source's name, which is the one it scans"""
        real = os.path.join(self.tmp, "var", "media")
        os.makedirs(real)
        shutil.move(self.library, os.path.join(real, "Wideo"))
        os.symlink(real, os.path.join(self.tmp, "media"))
        self.library = os.path.join(real, "Wideo")
        source = os.path.join(self.tmp, "media", "Wideo") + os.sep
        self.kodi.sources = [source]
        result = self.make().save("dlrQFzLneY4", self.library, status=self.status)
        self.assertIs(result["in_library"], True)
        self.assertIn(source, self.kodi.scanned)

    def test_save_when_musicbrainz_fails(self):
        """MusicBrainz can't be reached: mvtag tries once more a while later, then the clip gets a plain .nfo
        with what YouTube said, so Kodi takes it all the same"""
        def down(self, url, interval, data=None, cache_key=None, cache_if=None):
            raise mvtag.NetError("MusicBrainz: HTTP 503")
        mvtag.Web.json = down
        retry, saver.MVTAG_RETRY = saver.MVTAG_RETRY, 0.2
        try:
            result = self.make().save("dlrQFzLneY4", self.library, status=self.status)
        finally:
            saver.MVTAG_RETRY = retry
        self.assertEqual((result["status"], result["sure"], result["tagged"]), ("error", False, False))
        self.assertIs(result["in_library"], True)
        self.assertEqual(sum("once more" in line for line in self.logged), 1)
        stem = os.path.splitext(result["file"])[0]
        nfo = open(os.path.join(self.library, stem + ".nfo"), encoding="utf-8").read()
        self.assertIn("<title>Dark Christmas</title>", nfo)
        self.assertIn("<artist>TARJA</artist>", nfo)
        self.assertIn("<year>2023</year>", nfo)

    def test_every_clip_gets_an_nfo(self):
        """mvtag can't tell the artist, or breaks halfway: Kodi can still take the clip"""
        pick, saver.pick_name = saver.pick_name, lambda info: ("NOAPOLOGY - (feat. Kim) (AC-DC Cover)", {})
        try:
            result = self.make().save("dlrQFzLneY4", self.library, status=self.status)
        finally:
            saver.pick_name = pick
        self.assertEqual((result["status"], result["sure"]), ("unknown", False))
        self.assertIs(result["in_library"], True)

        def broken(*args):
            raise OSError("disk full")
        apply, mvtag.apply_clip = mvtag.apply_clip, broken
        try:
            with self.assertRaises(saver.SaveError) as e:
                self.make().save("dlrQFzLneY4", self.library, status=self.status)
        finally:
            mvtag.apply_clip = apply
        self.assertIn("disk full", str(e.exception))
        names = os.listdir(self.library)
        self.assertEqual([n for n in names if n.endswith(".mkv") and n[:-4] + ".nfo" not in names], [])

    def test_cancelled_while_tagging(self):
        """The clip isn't left behind half done"""
        before = sorted(os.listdir(self.library))
        with self.assertRaises(saver.Cancelled):
            self.make().save("dlrQFzLneY4", self.library, status=self.status,
                             cancelled=lambda: bool(self.steps) and self.steps[-1][0] == "tagging")
        self.assertEqual(sorted(os.listdir(self.library)), before)

    def test_kodi_saw_it_without_its_nfo(self):
        """Kodi scans the folder while the clip has no .nfo yet: it rejects the clip, remembers the folder, and
        would skip it from then on. The saver makes it look again."""
        def status(step, fraction=None):
            if step == "tagging":
                self.kodi.scan(self.library)
                self.assertIn("NIGHTWISH - Nemo.mkv", self.kodi.library)
                self.assertNotIn("TARJA - Dark Christmas.mkv", self.kodi.library)
        result = self.make().save("dlrQFzLneY4", self.library, status=status)
        self.assertIs(result["in_library"], True)

    def test_mvtag_run_by_hand(self):
        """A clip Kodi rejected for want of an .nfo, then mvtag run on it by hand: mvtag gets it into Kodi"""
        shutil.copy(os.path.join(self.library, "NIGHTWISH - Nemo.mkv"),
                    os.path.join(self.library, "TARJA - Dark Christmas.mkv"))
        self.kodi.scan(self.library)
        clip = os.path.join(self.library, "TARJA - Dark Christmas.mkv")
        date = int(os.stat(clip).st_mtime)
        kodi = saver._RpcKodi(mvtag, self.kodi)
        kodi.adds_new = True  # as mvtag's own connection to Kodi
        work = os.path.join(self.data, "hand")
        mvtag.run(mvtag.parse_args([self.library, "--match", "Dark Christmas", "--apply", "--workdir", work,
                                    "--config", os.path.join(work, "config.toml")]), kodi=kodi)
        self.assertIn("TARJA - Dark Christmas.mkv", self.kodi.library)
        self.assertLessEqual(abs(int(os.stat(clip).st_mtime) - date), 1)  # its date as good as kept

    def test_folder_gets_a_new_second(self):
        """A folder without folders inside is remembered by its own time instead: it gets a new second"""
        before = int(os.stat(self.library).st_mtime)
        saver.Saver._show_kodi(self.library, "NIGHTWISH - Nemo.mkv")
        self.assertGreater(int(os.stat(self.library).st_mtime), before)

    def test_save_cover(self):
        """A cover named "ORIGINAL - Title (cover by PERFORMER)" on the performer's channel, which has the band's
        new name; YouTube's music details and MusicBrainz both offer the original. It's filed under the band, as a
        cover, and marked as worth a look."""
        FakeYoutubeDL.info = dict(
            FakeYoutubeDL.info, id="loKqHFV5o2M", channel="NOAPOLOGY", uploader="NOAPOLOGY", artist="KISS",
            track="I Was Made For Lovin' You",
            title="KISS - I Was Made For Lovin' You (cover by @Sershen & Zar\u00edtskaya feat. @Halocene)")
        original = dict(RECORDING, id="rec-9", title="I Was Made for Lovin\u2019 You")
        original["artist-credit"] = [{"name": "KISS", "joinphrase": "", "artist": {"id": "kiss", "name": "KISS"}}]
        original["first-release-date"] = "1979-05-23"

        def web(self, url, interval, data=None, cache_key=None, cache_if=None):
            if "/url?" in url:
                return {"relations": []}
            return {"recordings": [original]} if "/recording?" in url else {"aliases": [], "genres": []}
        mvtag.Web.json = web
        os.makedirs(os.path.join(self.data, "mvtag"))
        with open(os.path.join(self.data, "mvtag", "config.toml"), "w", encoding="utf-8") as f:
            # capitals in names aren't trusted (file names have them) without an alias
            f.write('[aliases]\n"Noapology" = "NOAPOLOGY"\n"Sershen & Zaritskaya" = "NOAPOLOGY"\n')
        result = self.make().save("loKqHFV5o2M", self.library, status=self.status)
        self.assertEqual(result["file"], "NOAPOLOGY - I Was Made For Lovin' You (feat. Halocene) (KISS Cover).mkv")
        self.assertEqual(result["artists"], ["NOAPOLOGY"])
        self.assertFalse(result["sure"])
        self.assertIs(result["in_library"], True)

    def test_covers(self):
        """Who performs a cover: the channel, unless it's a label's, a guest's or the original artist's"""
        for title, channel, name in (
                ("AC/DC - Back in Black (cover by Sershen&Zaritskaya)", "NOAPOLOGY",
                 "NOAPOLOGY - Back in Black (AC-DC Cover)"),
                ("AC/DC - Highway To Hell cover by Sershen&Zaritskaya (feat. Kim, Ross and Shturmak)", "NOAPOLOGY",
                 "NOAPOLOGY - Highway To Hell (feat. Kim, Ross, Shturmak) (AC-DC Cover)"),
                ("AC/DC - Highway To Hell cover by Sershen&Zaritskaya", "NOAPOLOGY",
                 "NOAPOLOGY - Highway To Hell (AC-DC Cover)"),
                ("KISS - Lovin' You (cover by A & B feat. Halocene)", "Halocene",
                 "A & B - Lovin' You (feat. Halocene) (KISS Cover)"),
                ("Nightwish - Nemo (Metal Cover by Dianne)", "Napalm Records", "Dianne - Nemo (Nightwish Cover)"),
                ("Adele - Hello (Metal Cover)", "Leo Moracchioli", "Leo Moracchioli - Hello (Adele Cover)"),
                ("Zombie (cover by Violet Orlandi)", "Violet Orlandi", "Violet Orlandi - Zombie (Cover)"),
                # not a stranger's cover: as before
                ("HALESTORM - Bad Romance (Cover)", "Halestorm", "HALESTORM - Bad Romance (Cover)"),
                ("Beyond The Black - In The Air Tonight (Phil Collins Cover)", "Napalm Records",
                 "Beyond The Black - In The Air Tonight (Phil Collins Cover)"),
                ("Discover - Covered in Snow", "Discover", "Discover - Covered in Snow")):
            self.assertEqual(saver.pick_name({"title": title, "channel": channel})[0], name)
        kiss = {"title": "KISS - Lovin' You", "channel": "Some Band", "description": "Our cover of the KISS classic!"}
        self.assertTrue(saver.may_be_cover(kiss, ["KISS"]))
        self.assertFalse(saver.may_be_cover(dict(kiss, channel="KISS"), ["KISS"]))
        self.assertFalse(saver.may_be_cover(dict(kiss, description="Official video"), ["KISS"]))

    def test_save_without_kodi(self):
        """No Kodi to ask (rpc None): saved, and nobody can tell about the library"""
        result = self.make(rpc=None).save("dlrQFzLneY4", self.library, status=self.status)
        self.assertIsNone(result["in_library"])
        self.assertNotIn("library", [s for s, _ in self.steps])

    def test_save_label_title(self):
        """YouTube's title as earMUSIC writes it, and MusicBrainz doesn't know the video's address: found by
        artist and the quoted title instead"""
        FakeYoutubeDL.info = dict(FakeYoutubeDL.info, id="H46CY5RgVCU", channel="earMUSIC", uploader="earMUSIC",
                                  title="TARJA 'Last Christmas' - Official Video")
        last = dict(RECORDING, id="rec-2", title="Last Christmas", **{"first-release-date": "2023-11-10"})
        asked = []

        def web(self, url, interval, data=None, cache_key=None, cache_if=None):
            asked.append(url)
            if "/url?" in url:
                return {"relations": []}  # no video linked to a recording
            if "/recording?" in url and "Last+Christmas" in url and "TARJA" in url:
                return {"recordings": [last]}
            if "/artist/art-1" in url:
                return {"aliases": [], "genres": [{"name": "symphonic metal", "count": 9}]}
            return {"recordings": []}
        mvtag.Web.json = web
        result = self.make().save("H46CY5RgVCU", self.library)
        self.assertEqual((result["file"], result["status"], result["artists"]),
                         ("TARJA - Last Christmas.mkv", "musicbrainz", ["Tarja"]))
        nfo = open(os.path.join(self.library, "TARJA - Last Christmas.nfo"), encoding="utf-8").read()
        self.assertIn("<title>Last Christmas</title>", nfo)
        self.assertIn("<artist>Tarja</artist>", nfo)

    def test_save_4k_converted(self):
        """Above 1080p in VP9: HEVC on the graphics chip (here the CPU's encoder stands in for VAAPI)"""
        FakeYoutubeDL.made = {"size": "2560x1440", "vcodec": "vp9"}
        real = saver.convert_cmd
        made = []

        def stand_in(ffmpeg, src, out, a, meta, mode, device=None, sound=None):
            cmd = real(ffmpeg, src, out, a, meta, mode, device)
            made.append((mode, list(cmd)))
            if mode == "vaapi-hw":
                return [ffmpeg, "-v", "error", "-i", "/nonexistent"]  # the chip can't decode this one
            if mode == "vaapi":
                i = cmd.index("-init_hw_device")
                del cmd[i:i + 4]
                cmd[cmd.index("hevc_vaapi")] = "libx265"
                cmd[cmd.index("-qp")] = "-crf"
                cmd[cmd.index("-vf") + 1] = "format=yuv420p"
                cmd[cmd.index("libx265") + 1:cmd.index("libx265") + 1] = ["-preset", "ultrafast"]
            return cmd
        saver.convert_cmd = stand_in
        try:
            result = self.make(device="/dev/dri/renderD128").save("dlrQFzLneY4", self.library, status=self.status)
        finally:
            saver.convert_cmd = real
        self.assertEqual([m for m, _ in made], ["vaapi-hw", "vaapi"])
        hw = made[0][1]
        self.assertEqual(hw[hw.index("-init_hw_device") + 1], "vaapi=va:/dev/dri/renderD128")
        self.assertIn("-hwaccel_output_format", hw)
        self.assertEqual(hw[hw.index("-c:v") + 1], "hevc_vaapi")
        self.assertEqual(hw[hw.index("-c:a") + 1], "copy")
        probe = saver.ffprobe("ffprobe", os.path.join(self.library, result["file"]))
        self.assertEqual([s["codec_name"] for s in probe["streams"]], ["hevc", "opus"])
        self.assertIsNone(result["kept"])
        self.assertIn("convert", [s for s, _ in self.steps])

    def test_save_4k_without_a_chip(self):
        """No graphics chip for HEVC: the video stays VP9, and the result says so"""
        FakeYoutubeDL.made = {"size": "2560x1440", "vcodec": "vp9"}
        saver_ = self.make()
        real = saver.vaapi_device
        saver.vaapi_device = lambda folder="/dev/dri": None
        try:
            result = saver_.save("dlrQFzLneY4", self.library, status=self.status)
        finally:
            saver.vaapi_device = real
        self.assertEqual(result["kept"], "vp9")
        probe = saver.ffprobe("ffprobe", os.path.join(self.library, result["file"]))
        self.assertEqual(probe["streams"][0]["codec_name"], "vp9")

    def test_not_enough_space(self):
        real = shutil.disk_usage
        saver.shutil.disk_usage = lambda path: types.SimpleNamespace(free=100 << 20, total=1, used=1)
        try:
            with self.assertRaises(saver.SaveError) as caught:
                self.make().save("dlrQFzLneY4", self.library)
        finally:
            saver.shutil.disk_usage = real
        self.assertEqual(caught.exception.kind, "space")
        self.assertNotIn(saver.WORK, os.listdir(self.library))

    def test_cancelled_while_downloading(self):
        stop = []
        with self.assertRaises(saver.Cancelled):
            self.make().save("dlrQFzLneY4", self.library, status=lambda s, f=None: stop.append(s),
                             cancelled=lambda: "video" in stop)
        self.assertEqual(sorted(os.listdir(self.library)), ["NIGHTWISH - Nemo.mkv", "NIGHTWISH - Nemo.nfo"])

    def test_no_ffmpeg(self):
        real = saver.find_tools
        saver.find_tools = lambda folders=(): None
        try:
            with self.assertRaises(saver.SaveError) as caught:
                self.make().save("dlrQFzLneY4", self.library)
        finally:
            saver.find_tools = real
        self.assertEqual(caught.exception.kind, "ffmpeg")

    def test_bad_folder(self):
        with self.assertRaises(saver.SaveError) as caught:
            self.make().save("dlrQFzLneY4", os.path.join(self.tmp, "nowhere"))
        self.assertEqual(caught.exception.kind, "folder")


class NamingTest(unittest.TestCase):
    def test_pick_name(self):
        base, tags = saver.pick_name({"title": "Odyssey of Dreams (Metal Version) [Official Video]",
                                      "artist": "LYRIEL", "track": "Odyssey of Dreams", "upload_date": "20240105",
                                      "webpage_url": "https://www.youtube.com/watch?v=XL-s_IzakAk"})
        self.assertEqual(base, "LYRIEL - Odyssey of Dreams (Metal Version)")
        self.assertEqual((tags["date"], tags["purl"]), ("2024-01-05", "https://www.youtube.com/watch?v=XL-s_IzakAk"))
        self.assertEqual(saver.pick_name({"title": "TARJA - Dark Christmas"})[0], "TARJA - Dark Christmas")
        base, tags = saver.pick_name({"title": "TARJA 'Last Christmas' - Official Video", "channel": "earMUSIC"})
        self.assertEqual((base, tags["artist"], tags["title"]), ("TARJA - Last Christmas", "TARJA", "Last Christmas"))
        self.assertEqual(saver.pick_name({"title": "Zoloto", "channel": "The Hardkiss Official"})[0],
                         "The Hardkiss - Zoloto")
        self.assertEqual(saver.pick_name({"title": "Hey: you?", "channel": "BandVEVO"})[0], "Band - Hey - you")

    def test_tools(self):
        tmp = tempfile.mkdtemp()
        try:
            for name in ("ffmpeg", "ffprobe"):
                path = os.path.join(tmp, name)
                open(path, "w").close()
                os.chmod(path, 0o755)
            self.assertEqual(saver.find_tools([os.path.join(tmp, "none"), tmp]),
                             (os.path.join(tmp, "ffmpeg"), os.path.join(tmp, "ffprobe")))
        finally:
            shutil.rmtree(tmp)


if __name__ == "__main__":
    unittest.main()
