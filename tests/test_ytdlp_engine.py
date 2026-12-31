# Copyright 2026 Eugeniusz-Gienek
# Licensed under the MIT License, see service.ytcast/LICENSE.txt
"""yt-dlp for YouTube Cast Receiver: fetching yt-dlp and a JavaScript runtime (from a stand-in for GitHub), the
lookup through a stand-in yt-dlp, and the DASH manifest's byte ranges from WebM and MP4 stream starts."""
import hashlib
import io
import json
import os
import shutil
import sys
import tempfile
import unittest
import zipfile
import xml.etree.ElementTree as ET

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "script.module.ytcast.ytdlp", "lib"))
from ytcast_ytdlp import engine, manifest, safe_source  # noqa: E402


# Stream starts


def vint(n):
    return b"\x01" + n.to_bytes(7, "big")


def el(element_id, payload):
    return element_id.to_bytes((element_id.bit_length() + 7) // 8, "big") + vint(len(payload)) + payload


def webm(cues_size=100, info_size=30):
    """A WebM start as YouTube's DASH streams have it: header, then Segment with SeekHead, Info, Tracks, Cues,
    Cluster; returns (bytes, cues offset, cues end)"""
    header = el(0x1A45DFA3, el(0x4282, b"webm"))
    info, tracks = el(0x1549A966, b"\x00" * info_size), el(0x1654AE6B, b"\x00" * 50)
    cues = el(0x1C53BB6B, b"\x01" * cues_size)
    cluster = el(0x1F43B675, b"\x02" * 500)

    def seek_head(position):
        return el(0x114D9B74, el(0x4DBB, el(0x53AB, bytes.fromhex("1C53BB6B")) + el(0x53AC, position.to_bytes(4, "big"))))
    position = len(seek_head(0)) + len(info) + len(tracks)
    body = seek_head(position) + info + tracks + cues + cluster
    segment = (0x18538067).to_bytes(4, "big") + vint(len(body))
    start = len(header) + len(segment)
    return header + segment + body, start + position, start + position + len(cues) - 1


def box(kind, payload):
    return (8 + len(payload)).to_bytes(4, "big") + kind + payload


def mp4():
    ftyp, moov, sidx = box(b"ftyp", b"\x00" * 16), box(b"moov", b"\x00" * 192), box(b"sidx", b"\x00" * 52)
    return ftyp + moov + sidx + box(b"moof", b"\x00" * 100), len(ftyp + moov), len(ftyp + moov + sidx) - 1


class ManifestTest(unittest.TestCase):
    def reader(self, data):
        calls = []

        def read(offset, length):
            calls.append((offset, length))
            return data[offset:offset + length]
        return read, calls

    def test_webm(self):
        data, cues, end = webm()
        read, calls = self.reader(data)
        self.assertEqual(manifest.ranges({"ext": "webm"}, read), ((0, cues - 1), (cues, end)))
        self.assertEqual(len(calls), 1)  # all in the first read

    def test_webm_index_further_in(self):
        data, cues, end = webm(info_size=70000)  # the index starts past the first read: fetched by itself
        read, calls = self.reader(data)
        self.assertEqual(manifest.ranges({"ext": "webm"}, read), ((0, cues - 1), (cues, end)))
        self.assertEqual(calls, [(0, manifest.HEAD), (cues, 16)])

    def test_webm_seek_head_wrong(self):
        data, cues, end = webm()
        data = data[:cues] + b"\x00" + data[cues:]  # the SeekHead points a byte off: an error, not a bad manifest
        read, calls = self.reader(data)
        with self.assertRaises(manifest.ManifestError):
            manifest.ranges({"ext": "webm"}, read)

    def test_mp4(self):
        data, sidx, end = mp4()
        read, _ = self.reader(data)
        self.assertEqual(manifest.ranges({"ext": "m4a"}, read), ((0, sidx - 1), (sidx, end)))
        self.assertEqual(manifest.ranges({"ext": "mp4"}, read), ((0, sidx - 1), (sidx, end)))

    def test_not_a_stream(self):
        read, _ = self.reader(b"<html>nope</html>")
        for ext in ("webm", "mp4"):
            with self.assertRaises(manifest.ManifestError):
                manifest.ranges({"ext": ext}, read)

    def test_build(self):
        video = {"format_id": "248", "ext": "webm", "vcodec": "vp9", "width": 1920, "height": 1080, "fps": 25,
                 "tbr": 2600.5, "url": "https://rr1.googlevideo.com/videoplayback?a=1&b=2"}
        audio = {"format_id": "251", "ext": "webm", "acodec": "opus", "asr": 48000, "tbr": 135, "language": "en",
                 "audio_channels": 2, "url": "https://rr1.googlevideo.com/videoplayback?a=1&c=3"}
        text = manifest.build(281.5, (video, (0, 219), (220, 1240)), (audio, (0, 260), (261, 900)))
        root = ET.fromstring(text)
        ns = {"d": "urn:mpeg:dash:schema:mpd:2011"}
        self.assertEqual(root.get("mediaPresentationDuration"), "PT281.500S")
        sets = root.findall("d:Period/d:AdaptationSet", ns)
        self.assertEqual([s.get("mimeType") for s in sets], ["video/webm", "audio/webm"])
        self.assertEqual(sets[1].get("lang"), "en")
        self.assertEqual(sets[1].get("original"), "true")
        rep = sets[0].find("d:Representation", ns)
        self.assertEqual((rep.get("codecs"), rep.get("bandwidth"), rep.get("height")), ("vp9", "2600500", "1080"))
        self.assertEqual(rep.find("d:BaseURL", ns).text, video["url"])  # & escaped in the file, back here
        self.assertEqual(rep.find("d:SegmentBase", ns).get("indexRange"), "220-1240")
        self.assertEqual(rep.find("d:SegmentBase/d:Initialization", ns).get("range"), "0-219")
        self.assertIn("&amp;b=2", text)


# Fetching and looking up


class Response(io.BytesIO):
    def __init__(self, data):
        io.BytesIO.__init__(self, data)
        self.headers = {"Content-Length": str(len(data))}

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()


FAKE_YTDLP = '''
import json
LAST = {}
class YoutubeDL(object):
    def __init__(self, options):
        LAST["options"] = options
    def __enter__(self):
        return self
    def __exit__(self, *args):
        return False
    def extract_info(self, url, download=False):
        LAST["url"] = url
        if "broken" in url:
            raise Exception("ERROR: [youtube] broken: Video unavailable\\nmore")
        return json.loads(INFO)
INFO = %r
VERSION = %r
COMMA = ', '.join(['a', 'b']).replace(',', '\\N{FULLWIDTH COMMA}')
import datetime as dt
DAY = dt.datetime.strptime('20261224', '%%Y%%m%%d').strftime('%%d.%%m.%%Y')
'''


def fake_ytdlp(info, version):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("yt_dlp/__init__.py", FAKE_YTDLP % (json.dumps(info), version))
        z.writestr("__main__.py", "")
    return buf.getvalue()


def fake_zip(name, script):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr(name, script)
    return buf.getvalue()


def sha(data):
    return hashlib.sha256(data).hexdigest()


class GitHub(object):
    """What the engine downloads, by address; Range requests answered too"""

    def __init__(self):
        self.files = {}
        self.asked = []

    def put(self, url, data):
        self.files[url] = data.encode() if isinstance(data, str) else data

    def open(self, request, timeout):
        url = request.full_url
        self.asked.append(url)
        if url not in self.files:
            raise OSError("404 %s" % url)
        data = self.files[url]
        rng = request.get_header("Range")
        if rng:
            start, end = (int(x) for x in rng.split("=")[1].split("-"))
            data = data[start:end + 1]
        return Response(data)


INFO = {
    "title": "Dark Christmas", "artist": "TARJA", "thumbnail": "https://i.ytimg.com/x.jpg", "duration": 281,
    "requested_formats": [
        {"format_id": "248", "ext": "webm", "vcodec": "vp9", "acodec": "none", "width": 1920, "height": 1080,
         "fps": 25, "tbr": 2600, "protocol": "https", "url": "https://v.example/video",
         "http_headers": {"User-Agent": "Mozilla/5.0 (SMART-TV)", "Accept": "*/*"}},
        {"format_id": "140", "ext": "m4a", "vcodec": "none", "acodec": "mp4a.40.2", "asr": 44100, "tbr": 130,
         "protocol": "https", "url": "https://a.example/audio", "language": "fi",
         "http_headers": {"User-Agent": "Mozilla/5.0 (SMART-TV)", "Accept": "*/*"}},
    ]}

DENO = "deno-x86_64-unknown-linux-gnu.zip"


class SafeSourceTest(unittest.TestCase):
    """yt-dlp's source without \\N{} escapes: the same strings, nothing else touched"""

    SOURCE = (
        "# -*- coding: utf-8 -*-\n"
        "a = 'x\\N{FULLWIDTH COMMA}y'\n"
        "b = r'\\N{DIGIT ONE}'\n"
        "c = '\\\\N{DIGIT ONE}'\n"
        "d = f'{1 + 1}\\N{EM DASH}{\"z\"}'\n"
        "e = \"\"\"\n\\N{grinning face} \\N{latin small letter a}\"\"\"\n"
        "f = b'\\\\N{x}'\n"
        "h = 'caf\u00e9 \\N{BULLET}'\n")

    def test_rewrite(self):
        source = self.SOURCE.encode("utf-8")
        before, after = {}, {}
        exec(compile(source, "before", "exec"), before)
        rewritten = safe_source.rewrite(source)
        exec(compile(rewritten, "after", "exec"), after)
        for name in "abcdefh":
            self.assertEqual(after[name], before[name], name)
        text = rewritten.decode("utf-8")
        self.assertNotIn("FULLWIDTH", text)
        self.assertIn("\\uff0c", text)
        self.assertIn("\\U0001f600", text)  # past the first 65536 code points
        self.assertIn("r'\\N{DIGIT ONE}'", text)  # raw: as it was
        self.assertIn("'\\\\N{DIGIT ONE}'", text)  # an escaped backslash: as it was
        unknown = b"g = '\\N{NOT A REAL NAME}'\n"  # no such character: left for Python to complain about
        self.assertEqual(safe_source.rewrite(unknown), unknown)
        self.assertEqual(safe_source.rewrite(b"x = 1\n"), b"x = 1\n")

    def test_strptime(self):
        """datetime's strptime through this interpreter's _strptime: the same results; nothing else touched"""
        source = (
            "import datetime\n"
            "import datetime as dt\n"
            "import time\n"
            "from datetime import datetime as DT\n"
            "a = dt.datetime.strptime('2026-12-24 18:02:07.5+0100', '%Y-%m-%d %H:%M:%S.%f%z')\n"
            "b = datetime.datetime.strptime(\n    '24.12.2026', '%d.%m.%Y')  # datetime.datetime.strptime(x)\n"
            "c = 'dt.datetime.strptime(x, y)'\n"
            "d = time.strptime('2026', '%Y')\n"
            "class Holder:\n    datetime = dt.datetime\n"
            "def holder():\n    return Holder\n"
            "e = holder().datetime.strptime('2026', '%Y')\n"
            "f = Holder.datetime.strptime('7', '%H')\n")
        rewritten = safe_source.rewrite(source.encode()).decode()
        import _strptime
        if hasattr(_strptime, "_strptime_datetime"):  # Python 3.13 and older: the rewritten calls run
            before, after = {}, {}
            exec(compile(source, "before", "exec"), before)
            exec(compile(rewritten, "after", "exec"), after)
            for key in "abcdef":
                self.assertEqual(after[key], before[key], key)
        self.assertEqual(safe_source.rewrite(source.encode(), False).decode(), source)  # 3.12 and newer
        self.assertEqual(rewritten.count("_strptime_datetime("), 3)  # a, b and f
        self.assertIn("__import__('_strptime')._strptime_datetime(dt.datetime, '2026-12-24", rewritten)
        self.assertIn("c = 'dt.datetime.strptime(x, y)'", rewritten)
        self.assertIn("# datetime.datetime.strptime(x)", rewritten)
        self.assertIn("time.strptime('2026', '%Y')", rewritten)
        self.assertIn("holder().datetime.strptime(", rewritten)

    def test_tokens_of_python_3_11(self):
        """Before 3.12 an f-string is one STRING token: the same result from those"""
        import tokenize
        text = "d = f'{1}\\N{EM DASH}'\n"
        real = tokenize.generate_tokens
        try:
            tokenize.generate_tokens = lambda readline: iter([
                tokenize.TokenInfo(tokenize.NAME, "d", (1, 0), (1, 1), text),
                tokenize.TokenInfo(tokenize.OP, "=", (1, 2), (1, 3), text),
                tokenize.TokenInfo(tokenize.STRING, text[4:-1], (1, 4), (1, len(text) - 1), text)])
            self.assertEqual(safe_source.rewrite(text.encode()), b"d = f'{1}\\u2014'\n")
        finally:
            tokenize.generate_tokens = real


class EngineTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.now = [1000000.0]
        self.gh = GitHub()
        self.logged = []
        self.publish_ytdlp(INFO, "one")
        self.deno = fake_zip("deno", "#!/bin/sh\necho deno 2.9.10\n")
        self.gh.put(engine.DENO_URL + DENO, self.deno)
        self.gh.put(engine.DENO_URL + DENO + ".sha256sum", "%s  %s\n" % (sha(self.deno), DENO))
        self.gh.put(engine.QUICKJS_URL + "qjs-linux-x86_64", b"#!/bin/sh\nexit 0\n")
        self.saved_path = list(sys.path)

    def tearDown(self):
        sys.path[:] = self.saved_path
        for name in list(sys.modules):
            if name == "yt_dlp" or name.startswith("yt_dlp."):
                del sys.modules[name]
        shutil.rmtree(self.tmp, ignore_errors=True)

    def publish_ytdlp(self, info, version):
        data = fake_ytdlp(info, version)
        self.gh.put(engine.YTDLP_URL + "yt-dlp", data)
        self.gh.put(engine.YTDLP_URL + "SHA2-256SUMS", "%s  yt-dlp\n%s  yt-dlp.exe\n" % (sha(data), "0" * 64))

    def make(self, **kwargs):
        options = dict(system="Linux", machine="x86_64", bits=64, opener=self.gh.open, clock=lambda: self.now[0],
                       log=self.logged.append)
        options.update(kwargs)
        return engine.Engine(os.path.join(self.tmp, "data"), **options)

    def test_fetched_by_another(self):
        """A run over days next to the receiver: that one fetches a newer yt-dlp and takes the old one away"""
        here, receiver = self.make(), self.make()
        receiver.prepare()
        here.refresh()
        self.assertTrue(here.ready())
        with here.using_ytdlp() as module:
            self.assertEqual(module.VERSION, "one")
        self.publish_ytdlp(INFO, "two")
        self.now[0] += 10 * 24 * 3600
        receiver.prepare()
        with receiver.using_ytdlp():
            pass
        old = here._ytdlp_path()
        self.assertTrue(old is None or not os.path.exists(old))
        here.refresh()
        with here.using_ytdlp() as module:
            self.assertEqual(module.VERSION, "two")

    def test_prepare_and_look_up(self):
        e = self.make()
        self.assertFalse(e.ready())
        seen = []
        e.prepare(lambda what, fraction: seen.append(what))
        self.assertTrue(e.ready())
        self.assertEqual(e.runtime(), "deno")
        self.assertIn("ytdlp", seen)
        self.assertIn("runtime", seen)
        video, cues, cues_end = webm()
        audio, sidx, sidx_end = mp4()
        self.gh.put("https://v.example/video", video)
        self.gh.put("https://a.example/audio", audio)
        result = e.lookup("dlrQFzLneY4", 1080, False)
        module = sys.modules["yt_dlp"]
        self.assertEqual(module.COMMA, "a\uff0c b")  # from the copy rewritten for Kodi's Python
        self.assertEqual(module.DAY, "24.12.2026")
        self.assertTrue(module.__file__.startswith(os.path.join(self.tmp, "data", "yt-dlp-")))
        self.assertIn("-kodi3-py%d%d.zip" % sys.version_info[:2], module.__file__)
        options = sys.modules["yt_dlp"].LAST["options"]
        self.assertEqual(sys.modules["yt_dlp"].LAST["url"], "https://www.youtube.com/watch?v=dlrQFzLneY4")
        self.assertEqual(list(options["js_runtimes"]), ["deno"])
        self.assertTrue(options["js_runtimes"]["deno"]["path"].endswith(os.path.join("bin", "deno")))
        self.assertIn("bv[height<=1080][vcodec^=vp9]", options["format"])
        self.assertEqual(result["mimetype"], "application/dash+xml")
        self.assertEqual((result["title"], result["artist"], result["duration"]), ("Dark Christmas", "TARJA", 281))
        self.assertIn("User-Agent=Mozilla%2F5.0%20%28SMART-TV%29", result["headers"])  # %20: Kodi reads no +
        with open(result["path"], encoding="utf-8") as f:
            text = f.read()
        self.assertIn('indexRange="%d-%d"' % (cues, cues_end), text)
        self.assertIn('indexRange="%d-%d"' % (sidx, sidx_end), text)
        self.assertIn('lang="fi"', text)
        with self.assertRaises(engine.EngineError) as caught:
            e.lookup("broken", 1080, False)
        self.assertEqual(caught.exception.kind, "lookup")
        self.assertEqual(str(caught.exception), "[youtube] broken: Video unavailable")

    def test_updates(self):
        e = self.make()
        e.prepare()
        e.lookup  # noqa: B018
        self.gh.put("https://v.example/video", webm()[0])
        self.gh.put("https://a.example/audio", mp4()[0])
        e.lookup("a", 720, False)
        self.assertEqual(sys.modules["yt_dlp"].VERSION, "one")
        asked = len(self.gh.asked)
        self.now[0] += 3600
        e.prepare()
        self.assertEqual(len(self.gh.asked), asked)  # not yet time to look
        self.publish_ytdlp(INFO, "two")
        self.now[0] += engine.YTDLP_EVERY
        e.prepare()
        self.assertIn(engine.YTDLP_URL + "yt-dlp", self.gh.asked[asked:])
        self.assertNotIn(engine.DENO_URL + DENO, self.gh.asked[asked:])  # the runtime only monthly
        e.lookup("a", 720, False)
        self.assertEqual(sys.modules["yt_dlp"].VERSION, "two")  # the newer one, imported anew
        names = [n for n in os.listdir(e.dir) if n.startswith("yt-dlp-")]
        self.assertEqual(len(names), 2, names)  # the new one and its copy for Kodi's Python; the old ones gone
        self.assertEqual(len([n for n in names if n.endswith("-kodi3-py%d%d.zip" % sys.version_info[:2])]), 1, names)
        # A failed check keeps what's there
        del self.gh.files[engine.YTDLP_URL + "SHA2-256SUMS"]
        self.now[0] += engine.RUNTIME_EVERY
        e.prepare()
        self.assertTrue(e.ready())
        self.assertTrue(any("newer yt-dlp failed" in m for m in self.logged))
        # A new engine on the same folder knows what it has
        again = self.make()
        self.assertTrue(again.ready())

    def test_copy_for_each_python(self):
        """strptime calls rewritten only for Python 3.11 and older; a copy of its own for each Python"""
        video, _, _ = webm()
        audio, _, _ = mp4()
        self.gh.put("https://v.example/video", video)
        self.gh.put("https://a.example/audio", audio)
        e = self.make(python=(3, 11))
        e.prepare()
        path = e._kodi_copy(e._ytdlp_path())
        self.assertTrue(path.endswith("-kodi3-py311.zip"), path)
        with zipfile.ZipFile(path) as z:
            source = z.read("yt_dlp/__init__.py").decode()
        self.assertIn("__import__('_strptime')._strptime_datetime(dt.datetime, '20261224'", source)
        self.assertIn("\\uff0c", source)
        newer = self.make(python=(3, 14))._kodi_copy(e._ytdlp_path())
        self.assertTrue(newer.endswith("-kodi3-py314.zip"), newer)
        with zipfile.ZipFile(newer) as z:
            source = z.read("yt_dlp/__init__.py").decode()
        self.assertIn("dt.datetime.strptime('20261224'", source)
        self.assertIn("\\uff0c", source)

    def test_checksum_mismatch(self):
        self.gh.put(engine.YTDLP_URL + "SHA2-256SUMS", "%s  yt-dlp\n" % ("1" * 64))
        with self.assertRaises(engine.EngineError) as caught:
            self.make().prepare()
        self.assertEqual(caught.exception.kind, "download")
        self.assertFalse([n for n in os.listdir(os.path.join(self.tmp, "data")) if n.startswith("yt-dlp-")])

    def test_quickjs_when_deno_doesnt_run(self):
        broken = fake_zip("deno", "#!/bin/sh\necho 'missing libatomic.so.1' >&2\nexit 127\n")
        self.gh.put(engine.DENO_URL + DENO, broken)
        self.gh.put(engine.DENO_URL + DENO + ".sha256sum", "%s  %s\n" % (sha(broken), DENO))
        e = self.make()
        e.prepare()
        self.assertEqual(e.runtime(), "quickjs")
        self.assertTrue(any("libatomic" in m for m in self.logged))

    def test_unsupported(self):
        with self.assertRaises(engine.EngineError) as caught:
            self.make(android=True).prepare()
        self.assertEqual(caught.exception.kind, "unsupported")
        with self.assertRaises(engine.EngineError) as caught:
            self.make(system="Plan9", machine="mips").prepare()
        self.assertEqual(caught.exception.kind, "unsupported")

    def test_choices(self):
        self.assertEqual([c[0] for c in engine.runtime_choices("Linux", "x86_64", 64)], ["deno", "quickjs"])
        self.assertEqual(engine.runtime_choices("Linux", "aarch64", 32), [("quickjs", "qjs-linux-armv7", "qjs")])
        self.assertEqual(engine.runtime_choices("Linux", "armv7l", 32), [("quickjs", "qjs-linux-armv7", "qjs")])
        self.assertEqual(engine.runtime_choices("Windows", "AMD64", 64)[0][1], "deno-x86_64-pc-windows-msvc.zip")
        spec = engine.format_spec(1080, False)
        self.assertTrue(spec.startswith("(bv[height<=1080][vcodec^=vp9][protocol=https]/"))
        self.assertIn("[vcodec!^=av01][protocol=https]", spec)
        self.assertIn("+(ba[acodec^=opus][protocol=https]/", spec)
        self.assertTrue(engine.format_spec(2160, True).startswith("(bv[height<=2160][vcodec^=av01][protocol=https]/"))

    def test_hls(self):
        """Live: YouTube's whole playlist. A video that only came as one HLS stream: that stream's playlist"""
        hls = {"format_id": "96", "ext": "mp4", "vcodec": "avc1.640028", "acodec": "mp4a.40.2", "height": 1080,
               "protocol": "m3u8_native", "url": "https://m.example/variant/96",
               "manifest_url": "https://m.example/master", "http_headers": {"User-Agent": "x"}}
        for info, path, live in (
                (dict(hls, title="Live", is_live=True, live_status="is_live"), "https://m.example/master", True),
                (dict(hls, title="Old", is_live=False, live_status="not_live"), "https://m.example/variant/96", False)):
            self.publish_ytdlp(info, info["title"])
            self.now[0] += 7 * 3600
            e = self.make()
            e.prepare()
            result = e.lookup("x", 1080, False)
            self.assertEqual((result["path"], result["live"]), (path, live))
            self.assertEqual(result["mimetype"], "application/vnd.apple.mpegurl")


if __name__ == "__main__":
    unittest.main()
