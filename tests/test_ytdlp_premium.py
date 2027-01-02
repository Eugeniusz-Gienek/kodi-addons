# Copyright 2026 Eugeniusz-Gienek
# Licensed under the MIT License, see LICENSE.txt
"""YouTube Premium's sound and picture, with a login: a yt-dlp that answers as with one, real ffmpeg, no YouTube. And
the sign-in helper, with a Firefox and an ssh that only pretend"""

import contextlib
import importlib.util
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import types
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "script.module.ytcast.ytdlp", "lib"))
sys.path.insert(0, HERE)
from ytcast_ytdlp import premium, saver, sound  # noqa: E402
import test_ytdlp_saver as savers  # noqa: E402
from test_ytdlp_sound import RATE, SECONDS, FakeYouTube, ff, song  # noqa: E402

TOOLS = saver.find_tools()
SECRET = "SECRET-VALUE"


def cookie(name, host=".youtube.com", value=SECRET):
    return "\t".join((host, "TRUE", "/", "TRUE", "1900000000", name, value))


LOGIN = "\n".join(["# Netscape HTTP Cookie File", cookie("LOGIN_INFO"), "#HttpOnly_" + cookie("__Secure-3PAPISID")]) + "\n"


def audio(i, codec, abr, **more):
    return dict({"format_id": i, "vcodec": "none", "acodec": codec, "abr": abr, "url": "https://x/" + i, "ext": "webm"}, **more)


def video(i, codec, tbr, width=1920, height=1080, **more):
    return dict({"format_id": i, "vcodec": codec, "acodec": "none", "tbr": tbr, "width": width, "height": height,
                 "url": "https://x/" + i, "ext": "webm", "protocol": "https"}, **more)


USUAL = [audio("251", "opus", 130), audio("140", "mp4a.40.2", 129), video("248", "vp9", 1400)]
BETTER = [audio("774", "opus", 260), audio("141", "mp4a.40.2", 257)]


class FakeYtdlp(object):
    """What premium.py uses of yt-dlp"""
    formats, files, asked, says, fail, seen = USUAL + BETTER, {}, [], [], None, {}
    signed_in = True

    def __init__(self, options):
        self.options = options

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def extract_info(self, url, download=False, process=True):
        FakeYtdlp.asked.append(url)
        path = self.options["cookiefile"]
        with open(path) as f:
            FakeYtdlp.seen = {"text": f.read(), "mode": stat.S_IMODE(os.stat(path).st_mode), "path": path}
        logger = self.options["logger"]
        if self.signed_in:
            logger.debug("[debug] [youtube] Found YouTube account cookies")
        for message in self.says:
            (logger.debug if message.startswith("[debug]") else logger.warning)(message)
        if self.fail:
            raise RuntimeError(self.fail)
        with open(path, "a") as f:  # YouTube renews one
            f.write(cookie("SIDCC", value="RENEWED") + "\n")
        return {"id": url.split("=")[1], "duration": SECONDS, "formats": list(self.formats)}

    def process_ie_result(self, info, download=False):
        chosen = info["formats"][0]
        for hook in self.options["progress_hooks"]:
            hook({"status": "downloading", "info_dict": chosen, "downloaded_bytes": 1, "total_bytes": 2})
        source = self.files.get(chosen["format_id"])
        if source is None:
            raise RuntimeError("ERROR: HTTP Error 403: Forbidden")
        target = self.options["outtmpl"]["default"] % {"format_id": chosen["format_id"], "ext": chosen["ext"]}
        shutil.copyfile(source, target)


class Engine(object):
    module = FakeYtdlp

    @contextlib.contextmanager
    def using_ytdlp(self):
        yield types.SimpleNamespace(YoutubeDL=self.module, utils=types.SimpleNamespace(DownloadCancelled=savers.DownloadCancelled))

    def ready(self):
        return True

    def options(self, **more):
        return more

    def refresh(self):
        pass


class PremiumCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.made = tempfile.mkdtemp()
        if not TOOLS:
            return
        for name, samples in (("song", song(1)), ("other", song(2))):
            with open(cls.at(name + ".pcm"), "wb") as f:
                samples.tofile(f)
        raw = ["-f", "s16le", "-ar", str(RATE), "-ac", "1", "-i"]
        ff(*raw, cls.at("song.pcm"), "-ac", "2", "-c:a", "libopus", "-b:a", "256k", cls.at("774.webm"))
        ff(*raw, cls.at("other.pcm"), "-ac", "2", "-c:a", "libopus", "-b:a", "256k", cls.at("wrong.webm"))
        ff(*raw, cls.at("song.pcm"), "-ac", "2", "-ar", "44100", "-c:a", "aac", "-b:a", "128k", cls.at("usual.m4a"))
        ff("-f", "lavfi", "-i", "testsrc2=size=320x180:rate=25:duration=%d" % SECONDS, "-c:v", "libx264", "-preset", "ultrafast",
           cls.at("picture.mkv"))
        ff("-f", "lavfi", "-i", "testsrc=size=320x180:rate=25:duration=%d" % SECONDS, "-c:v", "libvpx-vp9", "-deadline",
           "realtime", "-cpu-used", "8", "-b:v", "300k", cls.at("356.webm"))
        ff("-i", cls.at("picture.mkv"), "-i", cls.at("usual.m4a"), "-c", "copy", cls.at("usual.mkv"))

    @classmethod
    def at(cls, name):
        return os.path.join(cls.made, name)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.made, ignore_errors=True)

    def setUp(self):
        self.data, self.work = tempfile.mkdtemp(), tempfile.mkdtemp()
        self.logged, self.now, self.slept = [], [1.8e9], []
        F = FakeYtdlp
        F.formats, F.asked, F.says, F.fail, F.signed_in = USUAL + BETTER, [], ["[debug] Detected YouTube Premium subscription"], \
            None, True
        F.files = {"774": self.at("774.webm"), "356": self.at("356.webm")} if TOOLS else {"774": __file__}

    def tearDown(self):
        shutil.rmtree(self.data)
        shutil.rmtree(self.work)

    def sleep(self, seconds):
        self.slept.append(seconds)
        self.now[0] += seconds

    def login(self, text=LOGIN):
        if text:
            with open(os.path.join(self.data, premium.COOKIES), "w") as f:
                f.write(text)
        return premium.Premium(Engine(), self.data, log=self.logged.append, clock=lambda: self.now[0], sleep=self.sleep)

    def cookies(self):
        with open(os.path.join(self.data, premium.COOKIES)) as f:
            return f.read()


class LoginTest(PremiumCase):
    def test_sound(self):
        """The best of what's there; only YouTube's cookies are kept, only for their owner, renewed ones, too; and nothing of
        them gets into the log or the notes"""
        login = self.login(LOGIN + cookie("SID", ".google.com") + "\n" + cookie("session", ".bank.example") + "\n")
        os.chmod(os.path.join(self.data, premium.COOKIES), 0o644)
        self.assertTrue(login.usable())
        path = login.sound("dlrQFzLneY4", self.work)
        self.assertEqual(os.path.basename(path), "premium-774.webm")
        self.assertEqual(FakeYtdlp.asked, ["https://music.youtube.com/watch?v=dlrQFzLneY4"])
        self.assertNotIn("bank", FakeYtdlp.seen["text"])
        self.assertNotIn("google.com", FakeYtdlp.seen["text"])
        self.assertEqual(FakeYtdlp.seen["mode"], 0o600)
        self.assertFalse(os.path.exists(FakeYtdlp.seen["path"]))  # its copy is gone
        kept = self.cookies()
        self.assertIn("LOGIN_INFO", kept)
        self.assertIn("RENEWED", kept)
        self.assertNotIn("bank", kept)
        self.assertEqual(stat.S_IMODE(os.stat(os.path.join(self.data, premium.COOKIES)).st_mode), 0o600)
        state = login.state()
        self.assertEqual((state["trouble"], state["today"], state["last"]), (None, 1, 1800000000))
        with open(os.path.join(self.data, premium.STATE)) as f:
            self.assertNotIn(SECRET, f.read() + "".join(self.logged))
        self.assertEqual(sorted(n for n in os.listdir(self.data) if not n.endswith(".lock")), [premium.COOKIES, premium.STATE])

    def test_a_check(self):
        """YouTube wants to see somebody: the login isn't used any more, until there's a new one or somebody says so"""
        login = self.login()
        FakeYtdlp.fail = "ERROR: [youtube] x: Sign in to confirm you\u2019re not a bot. Use --cookies"
        with self.assertRaises(premium.Trouble) as e:
            login.sound("dlrQFzLneY4", self.work)
        self.assertEqual(e.exception.kind, "check")
        self.assertEqual((login.state()["trouble"], login.state()["since"]), ("check", 1800000000))
        FakeYtdlp.fail = None
        for _ in range(2):
            with self.assertRaises(premium.Trouble):
                login.sound("dlrQFzLneY4", self.work)
        self.assertEqual(len(FakeYtdlp.asked), 1)
        login.retry()
        self.assertTrue(login.sound("dlrQFzLneY4", self.work))
        FakeYtdlp.fail = "HTTP Error 429: Too Many Requests"
        with self.assertRaises(premium.Trouble):
            login.sound("dlrQFzLneY4", self.work)
        FakeYtdlp.fail = None
        login = self.login(LOGIN + cookie("NEW") + "\n")
        self.assertTrue(login.usable())
        self.assertTrue(login.sound("dlrQFzLneY4", self.work))

    def test_no_login(self):
        """Run out, or never there"""
        FakeYtdlp.says = ["[youtube] The provided YouTube account cookies are no longer valid. They have likely been rotated"]
        login = self.login()
        with self.assertRaises(premium.Trouble) as e:
            login.sound("dlrQFzLneY4", self.work)
        self.assertEqual(e.exception.kind, "expired")
        self.assertNotIn("RENEWED", self.cookies())
        with self.assertRaises(premium.Trouble) as e:
            self.login("# Netscape HTTP Cookie File\n" + cookie("PREF") + "\n").sound("dlrQFzLneY4", self.work)
        self.assertEqual(e.exception.kind, "signedout")
        login.forget()
        self.assertEqual((login.state()["there"], login.usable()), (False, False))

    def test_songs_without(self):
        """A song without it isn't a trouble; an account that never gets any is"""
        FakeYtdlp.formats, login = USUAL, self.login()
        for _ in range(20):
            self.assertIsNone(login.sound("dlrQFzLneY4", self.work))
        FakeYtdlp.says = []
        for _ in range(premium.WITHOUT_ENOUGH - 1):
            self.assertIsNone(login.sound("dlrQFzLneY4", self.work))
        with self.assertRaises(premium.Trouble) as e:
            login.sound("dlrQFzLneY4", self.work)
        self.assertEqual(e.exception.kind, "premium")

    def test_pace(self):
        """Some seconds between two that somebody asked for; minutes between those of a long run, and a limit a day"""
        login = self.login()
        self.assertEqual(login.wait_needed(many=True), 0)
        login.sound("dlrQFzLneY4", self.work)
        self.assertEqual((login.wait_needed(), login.wait_needed(many=True)), (premium.HAND_BETWEEN, premium.BETWEEN))
        login.sound("dlrQFzLneY4", self.work)
        self.assertEqual(self.slept, [premium.HAND_BETWEEN])
        start = self.now[0]
        for _ in range(premium.PER_DAY - 2):
            self.sleep(login.wait_needed(many=True))
            login.sound("dlrQFzLneY4", self.work)
        self.assertLess(self.now[0] - start, 6 * 3600)
        self.assertGreater(login.wait_needed(many=True), 17 * 3600)
        self.assertEqual(login.wait_needed(), premium.HAND_BETWEEN)  # what somebody asks for still works
        self.sleep(login.wait_needed(many=True))
        self.assertLess(login.state()["today"], premium.PER_DAY)

    def test_picture(self):
        """1080p Premium only where there's nothing larger; AV1 only where it plays; the sound is there without it, too"""
        best = premium.Premium(Engine(), self.data)._best_picture
        vp9, av1, pieces = video("356", "vp9", 3000), video("721", "av01.0.09M.08", 2500), \
            video("616", "vp09.00.40.08", 3000, protocol="m3u8_native")
        all_of_them = USUAL + BETTER + [av1, pieces, vp9]
        self.assertEqual(best(all_of_them, (1920, 1080), False)["format_id"], "356")
        self.assertEqual(best(USUAL + [av1, pieces], (1920, 1080), False)["format_id"], "616")
        self.assertIsNone(best(USUAL + [av1], (1920, 1080), False))
        self.assertEqual(best(USUAL + [av1], (1920, 1080), True)["format_id"], "721")
        self.assertIsNone(best(all_of_them, (3840, 2160), True))
        self.assertEqual(best([dict(vp9, height=804)], (1920, 804), False)["format_id"], "356")
        login, FakeYtdlp.formats = self.login(), all_of_them
        steps = []
        got = login.fetch("dlrQFzLneY4", self.work, better_than=(1920, 1080), progress=lambda *a: steps.append(a))
        self.assertEqual({k: os.path.basename(v) for k, v in got.items()}, {"sound": "premium-774.webm", "picture": "premium-356.webm"})
        self.assertEqual(steps, [("audio", 0.5), ("video", 0.5)])
        FakeYtdlp.files = {"774": __file__}
        self.assertIsNone(login.fetch("dlrQFzLneY4", self.work, better_than=(1920, 1080))["picture"])
        self.assertIsNone(login.fetch("dlrQFzLneY4", self.work, better_than=(1920, 1080), room=lambda size: False)["picture"])


class BothYtdlps(object):
    """The one without a login, as the saver's tests have it, and the one with"""

    def __new__(cls, options):
        return FakeYtdlp(options) if "cookiefile" in options else SavesUsual(options)


class SavesUsual(savers.FakeYoutubeDL):
    source = None

    def process_ie_result(self, info, download=True):
        shutil.copyfile(self.source, self.options["outtmpl"]["default"].replace("%(ext)s", "mkv"))
        return info


@unittest.skipUnless(TOOLS, "needs ffmpeg")
class SaveTest(PremiumCase):
    def save(self):
        """One save, up to the file in the library (mvtag's part has its own tests)"""
        self.library = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.library)
        SavesUsual.source = self.at("usual.mkv")
        SavesUsual.info = {"id": "dlrQFzLneY4", "title": "BAND - Song", "channel": "BAND", "duration": SECONDS, "requested_formats": [
            {"format_id": "248", "vcodec": "vp9", "acodec": "none", "height": 180},
            {"format_id": "140", "vcodec": "none", "acodec": "mp4a.40.2", "abr": 129}]}
        engine = Engine()
        engine.module = BothYtdlps
        maker = saver.Saver(engine, self.data, log=self.logged.append)
        maker._tag = lambda library, name, *a, **k: {"file": name, "title": "", "artists": [], "status": "", "sure": False, "note": ""}
        result = maker.save("dlrQFzLneY4", self.library)
        probe = saver.ffprobe(TOOLS[1], os.path.join(self.library, result["file"]))
        return result, [s["codec_name"] for s in probe["streams"]], os.path.join(self.library, result["file"])

    def test_better(self):
        """The better sound, in step with the usual one's picture; with the better picture, that one"""
        self.login()
        result, codecs, path = self.save()
        self.assertEqual((result["better_sound"], result["better_picture"], result["login"]), (True, False, None), self.logged)
        self.assertEqual(codecs, ["h264", "opus"])
        s = sound.Sounds(*TOOLS)
        self.assertGreater(s.about(path)["rate"], 200)
        self.assertLess(abs(s.compare(self.at("usual.mkv"), path, SECONDS)[1] - s.about(path)["start"]), 0.03)
        FakeYtdlp.formats = USUAL + BETTER + [video("356", "vp9", 3000, 320, 180)]
        self.now[0] += 60
        result, codecs, path = self.save()
        self.assertEqual((result["better_sound"], result["better_picture"]), (True, True), self.logged)
        self.assertEqual(codecs, ["vp9", "opus"])
        self.assertLess(abs(s.compare(self.at("usual.mkv"), path, SECONDS)[1] - s.about(path)["start"]), 0.03)

    def test_the_usual(self):
        """Without a login nobody's asked; with a trouble, a wrong sound or a failed download, the usual one is saved"""
        result, codecs, _ = self.save()
        self.assertEqual((codecs, result["better_sound"], result["login"], FakeYtdlp.asked), (["h264", "aac"], False, None, []))
        login = self.login()
        FakeYtdlp.fail = "Sign in to confirm you're not a bot"
        result, codecs, _ = self.save()
        self.assertEqual((codecs, result["better_sound"], result["login"]), (["h264", "aac"], False, "check"))
        result, codecs, _ = self.save()
        self.assertEqual((result["login"], len(FakeYtdlp.asked)), ("check", 1))
        login.retry()
        FakeYtdlp.fail = None
        for files in ({"774": self.at("wrong.webm")}, {}):
            FakeYtdlp.files = files
            result, codecs, _ = self.save()
            self.assertEqual((codecs, result["better_sound"], result["login"]), (["h264", "aac"], False, None))




@unittest.skipUnless(TOOLS, "needs ffmpeg")
class CollectionTest(PremiumCase):
    def setUp(self):
        PremiumCase.setUp(self)
        self.folder, self.said = tempfile.mkdtemp(), []
        self.addCleanup(shutil.rmtree, self.folder)
        FakeYouTube.videos = {i: {"file": self.at(f), "codec": "opus", "abr": 130, "duration": SECONDS}
                              for i, f in (("right_right", "774.webm"), ("another_one", "wrong.webm"))}
        FakeYouTube.found, FakeYouTube.asked, FakeYouTube.fail = ["another_one", "right_right"], [], None
        FakeYouTube.broken = {}
        there = mock.patch.object(sound.YouTube, "there", lambda _: True)  # nobody asks the real one here
        there.start()
        self.addCleanup(there.stop)

    def video(self, name, video_id=None, codec=("copy",)):
        path = os.path.join(self.folder, name + ".mkv")
        ff("-i", self.at("usual.mkv"), "-c:v", "copy", "-c:a", *codec, *(["-metadata", "comment=https://youtu.be/" + video_id]
                                                                        if video_id else []), path)
        return path

    def better(self):
        class Search(Engine):
            module = FakeYouTube
        return sound.Better(self.folder, self.data, sound.Sounds(*TOOLS), sound.YouTube(Search(), TOOLS[0]), self.said.append,
                            pause=0, login=premium.Premium(Engine(), self.data, log=self.said.append, clock=lambda: self.now[0],
                                                           sleep=self.sleep))

    def go(self):
        better = self.better()
        return better.apply(better.report(better.look(), True), 0, better.improve_with_premium, "premium")

    def test_collection(self):
        """All with YouTube's usual sound; one question each, minutes apart; what it is on YouTube is found without the
        login, also when the address in the file is another song's"""
        self.login()
        self.video("A - Known", "right_right")
        self.video("B - Searched")
        self.video("C - Wrong address", "another_one")
        self.video("D - From a DVD", codec=("aac", "-b:a", "224k"))
        real, files = FakeYtdlp.process_ie_result, {"right_right": self.at("774.webm"), "another_one": self.at("wrong.webm")}

        def by_song(this, info, download=False):
            FakeYtdlp.files = {"774": files[info["id"]]}
            return real(this, info, download)
        FakeYtdlp.process_ie_result = by_song
        try:
            self.assertEqual(self.go(), (3, 0), self.said)
        finally:
            FakeYtdlp.process_ie_result = real
        self.assertEqual([u[-11:] for u in FakeYtdlp.asked], ["right_right", "right_right", "another_one", "right_right"])
        self.assertAlmostEqual(sum(self.slept), 3 * premium.BETWEEN, delta=2)
        s = sound.Sounds(*TOOLS)
        for name in ("A - Known", "B - Searched", "C - Wrong address"):
            self.assertGreater(s.about(os.path.join(self.folder, name + ".mkv"))["rate"], 200)
        self.assertIn("4 videos in", self.said[0])
        self.assertEqual(self.go(), (0, 0))
        # Back, and it stays so
        self.assertEqual(self.better().undo(), 3, self.said)
        self.assertEqual(self.go(), (0, 0), self.said)

    def test_undone_before(self):
        """What was put back after an earlier try with the other usual sound may still get the better one"""
        self.login()
        self.video("A - Known", "right_right")
        better = self.better()
        better.look()
        better.note("A - Known.mkv", back=True, kept="its sound is fine")
        self.assertEqual(self.go(), (1, 0), self.said)

    def test_a_check_stops_it(self):
        """It doesn't go on asking; the ones after it are for another time. A song without better sound is remembered"""
        self.login()
        for name in "ABC":
            self.video(name + " - Song", "right_right")
        FakeYtdlp.formats = USUAL
        better = self.better()
        self.assertEqual(better.apply(["A - Song.mkv"], 0, better.improve_with_premium, "premium"), (0, 1))
        self.assertIn("no better sound", self.said[-1])
        FakeYtdlp.fail = "Sign in to confirm you're not a bot"
        with self.assertRaisesRegex(sound.Stop, "youtube_login.py"):
            self.go()
        self.assertEqual(len(FakeYtdlp.asked), 2)

    def test_the_connection_goes_away(self):
        """However long that is, the account is asked once more when it's back, not every minute; the login stays as it is"""
        login = self.login()
        self.video("A - Known", "right_right")
        FakeYtdlp.fail = ("ERROR: [youtube] right_right: Unable to download API page: HTTPSConnection(host='music.youtube.com', "
                          "port=443): Failed to resolve 'music.youtube.com' ([Errno -2] Name or service not known)")
        looks = []

        def there(_):
            looks.append(1)
            if len(looks) >= 300:
                FakeYtdlp.fail = None
            return len(looks) >= 300
        with mock.patch.object(sound.YouTube, "there", there), mock.patch.object(sound, "LOOK_AGAIN", 0):
            self.assertEqual(self.go(), (1, 0), self.said)
        self.assertEqual(len(FakeYtdlp.asked), 2)
        self.assertEqual((login.state()["today"], login.state()["trouble"]), (2, None))
        self.assertIn("A - Known.mkv: AAC", self.said[-1])

    def test_age_restricted(self):
        """Without the login YouTube doesn't show them: one that may be it is looked at with it, once, and that's its better
        sound then. Another song costs one question"""
        login = self.login()
        self.video("A - Song")
        FakeYouTube.found = ["right_right"]
        FakeYouTube.broken = {"v=right_right": "ERROR: [youtube] right_right: Sign in to confirm your age. This video may be "
                                               "inappropriate for some users.",
                              "v=another_one": "ERROR: [youtube] another_one: Sign in to confirm your age. This video may be "
                                               "inappropriate for some users."}
        self.assertEqual(self.go(), (1, 0), self.said)
        self.assertEqual([u[-11:] for u in FakeYtdlp.asked], ["right_right"])
        self.assertIn("right_right", self.said[-1])
        self.assertEqual(self.better().link("A - Song.mkv", {}), "right_right")
        # Another song first
        real, files = FakeYtdlp.process_ie_result, {"right_right": self.at("774.webm"), "another_one": self.at("wrong.webm")}

        def by_song(this, info, download=False):
            FakeYtdlp.files = {"774": files[info["id"]]}
            return real(this, info, download)
        self.video("B - Song")
        FakeYouTube.found, FakeYtdlp.asked[:] = ["another_one", "right_right"], []
        with mock.patch.object(FakeYtdlp, "process_ie_result", by_song):
            self.assertEqual(self.go(), (1, 0), self.said)
            self.assertEqual([u[-11:] for u in FakeYtdlp.asked], ["another_one", "right_right"])
            # The address in the file is another song's: nobody asks about that one twice
            self.video("C - Song", "another_one")
            FakeYtdlp.asked.clear()
            self.assertEqual(self.go(), (1, 0), self.said)
            self.assertEqual([u[-11:] for u in FakeYtdlp.asked], ["another_one", "right_right"])
        # An account that may not see them, either: the login is fine otherwise, and it isn't the last word
        self.video("D - Song")
        FakeYtdlp.fail = "ERROR: [youtube] right_right: Sign in to confirm your age. This video may be inappropriate for some users."
        self.assertEqual(self.go(), (0, 1), self.said)
        self.assertIn("is your age confirmed there?; next time again", self.said[-1])
        self.assertIsNone(login.state()["trouble"])

    def test_incomplete(self):
        """yt-dlp couldn't solve YouTube's puzzle: what isn't on its list then isn't missing on YouTube. It's tried again, and
        neither the song nor the account gets a mark for it"""
        login = self.login()
        self.video("A - Known", "right_right")
        FakeYtdlp.formats = USUAL
        FakeYtdlp.says = ["[youtube] right_right: n challenge solving failed: Some (or all) formats may be missing. Ensure you have "
                          "a supported JavaScript runtime"]
        self.assertEqual(self.go(), (0, 1), self.said)
        self.assertIn("once more at the end", " ".join(self.said))
        self.assertIn("YouTube's answer was incomplete, yt-dlp couldn't solve its puzzle; next time again", self.said[-1])
        self.assertNotIn("premium", self.better().notes["A - Known.mkv"])
        self.assertFalse(login._load().get("without"))
        # Some of it was missing, but not what it's about
        FakeYtdlp.formats = USUAL + BETTER
        self.assertEqual(self.go(), (1, 0), self.said)

    def test_incomplete_for_days(self):
        """A newer yt-dlp solves it again, some day: the account isn't asked for all the others in vain until then"""
        self.login()
        names = [n + " - Song" for n in "ABCDE"]
        for name in names:
            self.video(name, "right_right")
        FakeYtdlp.formats, FakeYtdlp.says = USUAL, ["No supported JavaScript runtime could be found. Only deno is enabled by default"]
        slept = []

        def sleep(seconds):
            slept.append(seconds)
            if seconds == sound.LONG_BREAK:
                FakeYtdlp.formats, FakeYtdlp.says = USUAL + BETTER, []
        with mock.patch.object(sound.time, "sleep", sleep):
            self.assertEqual(self.go(), (5, 0), self.said)
        self.assertEqual(slept.count(sound.LONG_BREAK), 1)
        self.assertEqual(len([s for s in self.said if "takes a newer yt-dlp" in s]), 1, self.said)
        self.assertEqual(len(FakeYtdlp.asked), 3 * 2 + 5)

    def test_enough_for_today(self):
        """After a hundred it waits for tomorrow, and says so"""
        login = self.login()
        login._save(used=[int(self.now[0]) - 3600 + i for i in range(premium.PER_DAY)])
        self.video("A - Known", "right_right")
        self.assertEqual(self.go(), (1, 0), self.said)
        self.assertGreater(sum(self.slept), 22 * 3600)
        self.assertIn("100 today, that's enough", " ".join(self.said))


class SignInTest(unittest.TestCase):
    """tools/youtube_login.py"""

    def setUp(self):
        spec = importlib.util.spec_from_file_location("youtube_login", os.path.join(HERE, "..", "tools", "youtube_login.py"))
        self.tool = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.tool)
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp)
        self.home = os.path.join(self.tmp, "box")
        os.makedirs(os.path.join(self.home, ".kodi", "userdata"))

    def programs(self, signs_in=True, version=17):
        """A Firefox that leaves cookies in its profile, and an ssh that runs the command here"""
        folder = os.path.join(self.tmp, "bin")
        os.makedirs(folder, exist_ok=True)
        rows = [(".youtube.com", "/", 1, 1900000000000 if version >= 16 else 1900000000, n, SECRET)
                for n in (["LOGIN_INFO", "SAPISID"] if signs_in else ["PREF"])] + [(".google.com", "/", 1, 1, "SID", "OTHER")]
        with open(os.path.join(folder, "firefox"), "w") as f:
            f.write("#!%s\nimport sqlite3, sys\np = sys.argv[sys.argv.index('--profile') + 1]\nc = sqlite3.connect(p + '/cookies.sqlite')\n"
                    "c.execute('PRAGMA user_version=%d')\nc.execute('create table moz_cookies(host, path, isSecure, expiry, name, value)')\n"
                    "c.executemany('insert into moz_cookies values(?,?,?,?,?,?)', %r)\nc.commit()\n"
                    "open(%r, 'w').write(p)\n" % (sys.executable, version, rows, os.path.join(self.tmp, "profile")))
        with open(os.path.join(folder, "ssh"), "w") as f:
            f.write("#!/bin/sh\necho \"$1\" > '%s/host'\nHOME='%s' exec sh -c \"$2\"\n" % (self.tmp, self.home))
        for name in ("firefox", "ssh"):
            os.chmod(os.path.join(folder, name), 0o755)
        return dict(os.environ, PATH=folder + os.pathsep + os.environ["PATH"])

    def run_tool(self, env, *args):
        return subprocess.run([sys.executable, self.tool.__file__] + list(args), env=env, cwd=self.tmp, capture_output=True, text=True)

    def test_to_the_box(self):
        """YouTube's cookies only, for the owner's eyes only, never shown, and nothing stays behind here"""
        for version in (15, 17):
            r = self.run_tool(self.programs(version=version), "root@mediaserver2")
            self.assertEqual(r.returncode, 0, r.stderr)
            path = os.path.join(self.home, ".kodi/userdata/addon_data/script.module.ytcast.ytdlp", premium.COOKIES)
            with open(path) as f:
                text = f.read()
            self.assertEqual(premium.youtubes_own(text), (text, True))
            self.assertEqual(text.count("\t1900000000\t"), 2)
            self.assertNotIn("OTHER", text)
            self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600)
            self.assertNotIn(SECRET, r.stdout + r.stderr)
            with open(os.path.join(self.tmp, "profile")) as f:
                self.assertFalse(os.path.exists(f.read()))

    def test_not_signed_in(self):
        """Closed too early, or a box without Kodi: said, and nothing half done"""
        r = self.run_tool(self.programs(signs_in=False), "root@mediaserver2")
        self.assertEqual(r.returncode, 1)
        self.assertIn("run this again", r.stderr)
        shutil.rmtree(os.path.join(self.home, ".kodi"))
        r = self.run_tool(self.programs(), "root@mediaserver2")
        self.assertEqual(r.returncode, 1)
        self.assertIn("no Kodi folder", r.stderr)
        self.assertFalse(os.path.exists(os.path.join(self.home, ".kodi")))

    def test_by_hand(self):
        r = self.run_tool(self.programs())
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(stat.S_IMODE(os.stat(os.path.join(self.tmp, premium.COOKIES)).st_mode), 0o600)


if __name__ == "__main__":
    unittest.main()
