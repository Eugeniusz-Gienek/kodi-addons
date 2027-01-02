# Copyright 2026 Eugeniusz-Gienek
# Licensed under the MIT License, see LICENSE.txt
"""Finding the videos of a collection on YouTube: real ffmpeg, and a YouTube (a fake) with several videos to search"""

import array
import contextlib
import io
import json
import math
import os
import random
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import types
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "script.module.ytcast.ytdlp", "lib"))
from ytcast_ytdlp import saver, sound  # noqa: E402

TOOLS = saver.find_tools()
RATE, SECONDS = 48000, 40


def song(seed, voice=True, seconds=SECONDS):
    """Something like music: chords, a voice and cymbals that reach up to 20 kHz; another seed is another song, without
    the voice it's the karaoke version"""
    chance = random.Random(seed)
    notes = [[chance.choice((55, 65.4, 73.4, 82.4, 98, 110)) * chance.choice((1, 1.5, 2)) for _ in range(3)]
             for _ in range(seconds * 2)]
    sung = [chance.uniform(180, 420) for _ in range(seconds * 3)]
    out = array.array("h")
    noise = random.Random(1)
    p = [0.0] * 4
    for i in range(seconds * RATE):
        chord = notes[i * 2 // RATE]
        t = (i % (RATE // 2)) / (RATE / 2.0)
        v = 0.0
        for k in range(3):
            p[k] += chord[k] / RATE
            v += math.sin(2 * math.pi * p[k]) * (1 - t) * 0.16
        if voice:
            p[3] += sung[i * 3 // RATE] / RATE
            v += (math.sin(2 * math.pi * p[3]) + 0.4 * math.sin(6 * math.pi * p[3])) * 0.2
        hit = (i % (RATE // 4)) / (RATE / 4.0)
        v += noise.uniform(-1, 1) * 0.25 * math.exp(-hit * 6)
        out.append(int(max(-1, min(1, v)) * 30000))
    return out


def ff(*args, **kw):
    subprocess.run([TOOLS[0], "-v", "error", "-y"] + list(args), check=True, **kw)


class FakeYouTube(object):
    """What sound.py uses of yt-dlp. videos: {id: dict(file=, codec=, abr=, duration=, about=)}; fail: what everything
    raises, broken: {part of what's asked for: what that raises}; unsolved: it couldn't see everything"""
    videos, found, asked, fail, broken, unsolved = {}, [], [], None, {}, False

    def __init__(self, options):
        self.options = options

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def extract_info(self, what, download=False):
        FakeYouTube.asked.append(what)
        if self.fail:
            raise RuntimeError(self.fail)
        for part, message in self.broken.items():
            if part in what:
                raise RuntimeError(message)
        if what.startswith("ytsearch"):
            return {"entries": [dict({"id": i, "duration": self.videos[i]["duration"]}, **self.videos[i].get("about", {}))
                                for i in self.found]}
        if self.unsolved and "logger" in self.options:
            self.options["logger"].warning("[youtube] x: n challenge solving failed: Some (or all) formats may be missing.")
        video = self.videos.get(what.split("=")[1])
        if not video:
            raise RuntimeError("ERROR: Video unavailable")
        return {"id": what.split("=")[1], "acodec": video["codec"], "abr": video["abr"]}

    def process_ie_result(self, info, download=False):
        path = self.options["outtmpl"]["default"].replace("%(ext)s", "webm")
        shutil.copyfile(self.videos[info["id"]]["file"], path)
        return info


class FakeEngine(object):
    @contextlib.contextmanager
    def using_ytdlp(self):
        yield types.SimpleNamespace(YoutubeDL=FakeYouTube)

    def options(self, **more):
        return more

    def refresh(self):
        pass


class FakeKodi(object):
    """Kodi's library: {file: unique ids}"""

    def __init__(self, files):
        self.files, self.told = files, []

    def call(self, method, params=None, timeout=60):
        if method == "VideoLibrary.GetMusicVideos":
            return {"musicvideos": [dict({"musicvideoid": i, "file": f}, **({"uniqueid": ids} if ids else {}))
                                    for i, (f, ids) in enumerate(self.files.items())]}
        assert method == "VideoLibrary.SetMusicVideoDetails", method
        self.told.append(params)
        self.files[list(self.files)[params["musicvideoid"]]] = params["uniqueid"]
        return "OK"


@unittest.skipUnless(TOOLS, "needs ffmpeg")
class SoundTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.made = tempfile.mkdtemp()
        whole = song(1)
        # Cut here, not by ffmpeg's aselect: that one leaves it whole in 8.0.1
        recut = whole[:18 * RATE] + whole[int(18.6 * RATE):]
        for name, samples in (("song", whole), ("other", song(2)), ("karaoke", song(1, voice=False)), ("recut", recut)):
            with open(os.path.join(cls.made, name + ".pcm"), "wb") as f:
                samples.tofile(f)

        def opus(out, pcm, *filters, rate="128k"):
            ff("-f", "s16le", "-ar", str(RATE), "-ac", "1", "-i", cls.at(pcm + ".pcm"), *filters, "-ac", "2", "-c:a",
               "libopus", "-b:a", rate, cls.at(out + ".webm"))

        opus("right", "song")
        opus("thin", "song", rate="50k")
        opus("another", "other")
        opus("karaoke", "karaoke")
        opus("later", "song", "-af", "adelay=500:all=1")
        opus("sooner", "song", "-ss", "0.4")
        opus("recut", "recut")
        # A word bleeped, between the places where the recordings are compared
        opus("bleeped", "song", "-af", "volume=0.1:enable='between(t,17,17.4)',aeval='val(0)+0.25*sin(2*PI*1000*t)*between(t,17,17.4)'")
        opus("muted", "song", "-af", "volume=0:enable='between(t,26,26.3)'")
        ff("-f", "s16le", "-ar", str(RATE), "-ac", "1", "-i", cls.at("song.pcm"), "-ac", "2", "-ar", "44100", "-c:a", "aac",
           "-b:a", "64k", cls.at("old.m4a"))
        ff("-f", "lavfi", "-i", "testsrc2=size=320x180:rate=25:duration=%d" % SECONDS, "-c:v", "libx264", "-preset",
           "ultrafast", cls.at("picture.mkv"))
        with open(cls.at("words.srt"), "w") as f:
            f.write("1\n00:00:01,000 --> 00:00:05,000\nLa la la\n")
        with open(cls.at("cover.txt"), "w") as f:
            f.write("an attachment")

    @classmethod
    def at(cls, name):
        return os.path.join(cls.made, name)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.made, ignore_errors=True)

    def setUp(self):
        self.folder, self.data = tempfile.mkdtemp(), tempfile.mkdtemp()
        self.said = []
        FakeYouTube.videos, FakeYouTube.found, FakeYouTube.asked, FakeYouTube.fail = {}, [], [], None
        FakeYouTube.broken, FakeYouTube.unsolved = {}, False
        # Nobody asks the real one here
        there = mock.patch.object(sound.YouTube, "there", lambda _: True)
        there.start()
        self.addCleanup(there.stop)
        for name, video_id in (("right", "right_right"), ("another", "another_one"), ("karaoke", "karaoke_one"),
                               ("later", "later_later"), ("sooner", "sooner_soon"), ("recut", "recut_recut"),
                               ("thin", "thin_thin_t"), ("bleeped", "bleep_bleep"), ("muted", "muted_muted")):
            FakeYouTube.videos[video_id] = {"file": self.at(name + ".webm"), "codec": "opus", "abr": 128,
                                            "duration": SECONDS}
        FakeYouTube.videos["only_old_on"] = {"file": self.at("old.m4a"), "codec": "mp4a.40.2", "abr": 64,
                                             "duration": SECONDS}

    def tearDown(self):
        shutil.rmtree(self.folder)
        shutil.rmtree(self.data)

    def video(self, name, audio=("-i", "old.m4a"), codec=("copy",), tags=(), more=()):
        path = os.path.join(self.folder, name + ".mkv")
        os.makedirs(os.path.dirname(path), exist_ok=True)
        ff("-i", self.at("picture.mkv"), *[self.at(a) if a in ("old.m4a", "right.webm") else a for a in audio], "-i",
           self.at("words.srt"), "-attach", self.at("cover.txt"), "-metadata:s:t", "mimetype=text/plain", "-map", "0:v",
           "-map", "1:a", "-map", "2:s", "-c:v", "copy", "-c:s", "srt", "-c:a", *codec, "-metadata", "title=Song",
           "-metadata:s:a:0", "language=eng", *tags, path)
        os.utime(path, (1700000000, 1700000000))
        return path

    def better(self, **more):
        return sound.Better(self.folder, self.data, sound.Sounds(*TOOLS), sound.YouTube(FakeEngine(), TOOLS[0]),
                            self.said.append, pause=0, **more)

    def go(self, better=None, limit=0):
        better = better or self.better()
        return better.apply(better.report(better.look()), limit)

    def streams(self, path):
        info = saver.ffprobe(TOOLS[1], path)
        return [s["codec_type"][0] + ":" + (s.get("codec_name") or "") for s in info["streams"]], info["format"]["tags"]

    def test_found_by_its_sound(self):
        """Another song and the karaoke version come first: only the right one's sound is taken, the picture,
        subtitles, attachment, tags and date stay, and undo brings everything back"""
        path = self.video("BAND - Song")
        with open(path[:-4] + ".nfo", "w", encoding="utf-8") as f:
            f.write("<musicvideo><title>Song</title><artist>Band</artist></musicvideo>")
        s = sound.Sounds(*TOOLS)
        picture = s.picture(path)
        old = open(path, "rb").read()
        FakeYouTube.found = ["another_one", "karaoke_one", "right_right"]
        self.assertEqual(self.go(), (1, 0), self.said)
        self.assertEqual(FakeYouTube.asked[0], "ytsearch15:Band Song")
        streams, tags = self.streams(path)
        self.assertEqual(streams, ["v:h264", "a:opus", "s:subrip", "a:"])
        self.assertEqual((tags["title"], tags["PURL"]), ("Song", "https://www.youtube.com/watch?v=right_right"))
        self.assertEqual(s.about(path)["language"], "eng")
        self.assertEqual(s.picture(path), picture)
        self.assertEqual(os.stat(path).st_mtime, 1700000000)
        self.assertGreater(s.about(path)["rate"], 90)
        self.assertEqual(sorted(os.listdir(self.folder)), [".originals", "BAND - Song.mkv", "BAND - Song.nfo"])
        # Once more: nothing to do
        FakeYouTube.asked.clear()
        self.assertEqual(self.go(), (0, 0))
        self.assertEqual(FakeYouTube.asked, [])
        # And back
        self.assertEqual(self.better().undo(), 1, self.said)
        self.assertEqual(self.streams(path)[0], ["v:h264", "a:aac", "s:subrip", "a:"])
        self.assertAlmostEqual(os.path.getsize(path), len(old), delta=3000)
        self.assertEqual(self.go(), (0, 0))  # as wanted: it isn't replaced again by itself
        self.assertEqual(FakeYouTube.asked, [])

    def test_a_cover(self):
        """A cover by a small band: the original and six more famous covers come first in the search, all of the same
        length. It's still found, and none of the others is taken for it"""
        path = self.video("SMALL BÄND - Song (FAMOUS Cover)")
        with open(path[:-4] + ".nfo", "w", encoding="utf-8") as f:
            f.write("<musicvideo><title>Song (FAMOUS Cover)</title><artist>Small Bänd</artist></musicvideo>")
        others = {"original_or": ("Famous", "Famous - Song (Official Video)", "another_one")}
        for i in range(6):
            others["cover_no_%d_" % i] = ("Covers %d" % i, "Famous - Song (cover by Somebody %d)" % i, "karaoke_one")
        for video_id, (channel, title, like) in others.items():
            FakeYouTube.videos[video_id] = dict(FakeYouTube.videos[like], about={"channel": channel, "title": title})
        FakeYouTube.videos["right_right"]["about"] = {"channel": "Small Band Official", "title": "Song - FAMOUS cover"}
        FakeYouTube.found = list(others) + ["right_right"]
        self.assertEqual(self.go(), (1, 0), self.said)
        self.assertIn("right_right", self.said[-1])
        self.assertEqual(FakeYouTube.asked[0], "ytsearch15:Small Bänd Song FAMOUS Cover")
        # Without the right one, the others stay out
        os.remove(path)
        self.video("SMALL BÄND - Song (FAMOUS Cover) again")
        FakeYouTube.found = list(others)
        self.assertEqual(self.go(), (0, 1), self.said)
        self.assertIn("not the same recording", self.said[-1])

    def test_links(self):
        """The videos found end up in the .nfo and in Kodi's library: replaced, proven but not better, known from the
        tags, and with find_link those with good sound, whose files aren't touched"""
        def with_nfo(name, **kw):
            path = self.video(name, **kw)
            with open(path[:-4] + ".nfo", "w", encoding="utf-8") as f:
                f.write("<musicvideo>\n  <title>Song</title>\n  <artist>%s</artist>\n</musicvideo>\n" % name.split(" - ")[0])
            return path
        paths = {"right_right": with_nfo("A - Song"), "thin_thin_t": with_nfo("B - Song"),
                 "tagged_one_": with_nfo("C - Song", codec=("ac3", "-b:a", "192k"),
                                         tags=("-metadata", "purl=https://www.youtube.com/watch?v=tagged_one_"))}
        dvd = with_nfo("D - Song", codec=("ac3", "-b:a", "256k"))
        same = open(dvd, "rb").read()
        better = self.better()
        kodi = FakeKodi({"/elsewhere/%s/%s" % (os.path.basename(self.folder), os.path.basename(p)): None
                         for p in list(paths.values()) + [dvd]})
        for name, video_id in (("A - Song.mkv", "right_right"), ("B - Song.mkv", "thin_thin_t")):
            FakeYouTube.found = [video_id]
            self.better().look()
            better = self.better()
            better.apply([name])
        better.share_links(better.look(), kodi)
        self.assertEqual({p["uniqueid"]["youtube"] for p in kodi.told}, set(paths))
        for video_id, path in paths.items():
            self.assertEqual(sound.nfo_id(path), video_id)
        self.assertIsNone(sound.nfo_id(dvd))
        self.assertIn("3 known, 3 of them newly in the .nfo, 3 newly in Kodi's library.", self.said[-1])
        # The one from the DVD
        FakeYouTube.found = ["another_one", "right_right"]
        self.assertEqual(better.apply(["D - Song.mkv"], what=better.find_link, mark="nolink"), (1, 0), self.said)
        kodi.told.clear()
        better.share_links(better.look(), kodi)
        self.assertEqual([p["uniqueid"] for p in kodi.told], [{"youtube": "right_right"}])
        self.assertEqual(open(dvd, "rb").read(), same)
        # Again: nothing new; and without Kodi it says how to go on
        better.share_links(better.look(), kodi)
        self.assertIn("4 known, 0 of them newly in the .nfo, 0 newly", self.said[-1])
        better.share_links(better.look(), None)
        self.assertIn("run the same command again", self.said[-1])

    def test_in_step(self):
        """YouTube's version starts a bit later or sooner than the file: the new sound is moved to fit"""
        s = sound.Sounds(*TOOLS)
        for video_id, name in (("later_later", "later"), ("sooner_soon", "sooner")):
            path = self.video("BAND - " + name, tags=("-metadata", "comment=https://youtu.be/" + video_id))
            shutil.copyfile(path, path + ".before")
            self.assertEqual(self.go(), (1, 0), self.said)
            alike, shift = s.compare(path + ".before", path, SECONDS)
            self.assertGreater(alike, 0.95)
            shift += s.about(path + ".before")["start"] - s.about(path)["start"]
            self.assertLess(abs(shift), 0.012)
            # The sound taken out and put back, the picture stays where it is, also where it isn't the first thing in there
            self.assertEqual(s.picture(path), s.picture(path + ".before"))
            self.assertEqual(self.better(match=name).undo(), 1, self.said)
            self.assertEqual(s.picture(path), s.picture(path + ".before"))
        self.assertNotIn("ytsearch", " ".join(FakeYouTube.asked))  # its address is in the file

    def test_thin_opus(self):
        """A WebM with YouTube's smallest Opus, as some apps save it, gets the best one and stays a WebM"""
        path = os.path.join(self.folder, "BAND - Song.webm")
        ff("-f", "lavfi", "-i", "testsrc2=size=320x180:rate=25:duration=%d" % SECONDS, "-i", self.at("thin.webm"), "-map", "0:v",
           "-map", "1:a", "-c:v", "libvpx-vp9", "-b:v", "200k", "-deadline", "realtime", "-cpu-used", "8", "-c:a", "copy", path)
        FakeYouTube.found = ["right_right"]
        self.assertEqual(self.go(), (1, 0), self.said)
        self.assertGreater(sound.Sounds(*TOOLS).about(path)["rate"], 90)
        self.assertIn("webm", saver.ffprobe(TOOLS[1], path)["format"]["format_name"])

    def test_left_alone(self):
        """Another song, the karaoke version, a different cut, or no more sound than it has"""
        path = self.video("BAND - Song")
        before = open(path, "rb").read()
        for video_id, why in (("another_one", "not the same recording"), ("karaoke_one", "not the same recording"),
                              ("recut_recut", "not in step"), ("thin_thin_t", "YouTube has no more than Opus"),
                              ("only_old_on", "YouTube has no more than AAC")):
            FakeYouTube.found = [video_id]
            better = self.better()
            better.notes.clear()
            self.assertEqual(self.go(better), (0, 1), self.said)
            self.assertIn(why, self.said[-1])
            self.assertEqual(open(path, "rb").read(), before)
        self.assertEqual(os.listdir(self.folder), ["BAND - Song.mkv"])
        FakeYouTube.asked.clear()
        self.assertEqual(self.go(), (0, 0))  # settled
        self.assertEqual(FakeYouTube.asked, [])

    def test_good_ones(self):
        """From a DVD and the like: nobody asks YouTube about them"""
        self.video("DVD - AC3", codec=("ac3", "-b:a", "192k"))
        self.video("DVD - AAC", codec=("aac", "-b:a", "192k"))
        self.video("YouTube - AAC", audio=("-f", "lavfi", "-i", "anoisesrc=d=%d:c=pink:a=0.5" % SECONDS),
                   codec=("aac", "-b:a", "128k", "-ac", "2"))
        self.video("DVD - surround", codec=("ac3", "-ac", "6", "-b:a", "384k"))
        self.video("DVD - FLAC", codec=("flac",))
        self.video("Saved - Opus", audio=("-i", "right.webm"))
        self.video("Mine/OWN - Song")
        FakeYouTube.found = ["right_right"]
        self.assertEqual(self.go(), (0, 0), self.said)
        self.assertEqual(FakeYouTube.asked, [])
        self.assertIn("6 videos in", self.said[0])
        self.assertIn("     1  AC-3 6 channels", self.said)
        self.assertEqual(self.go(self.better(subfolders=True)), (1, 0), self.said)

    def test_youtube_wants_a_break(self):
        """It stops, and goes on later with the same video"""
        self.video("BAND - Song")
        FakeYouTube.found, FakeYouTube.fail = ["right_right"], "ERROR: [youtube] x: Sign in to confirm you're not a bot"
        with self.assertRaises(sound.Stop):
            self.go()
        # Nor does it go through all of them when YouTube answers, but refuses
        FakeYouTube.fail = "ERROR: query: Unable to download API page: HTTP Error 403: Forbidden"
        self.said.clear()
        with self.assertRaisesRegex(sound.Stop, "refused 3 videos in a row"):
            self.search_for(["BAND - Another %d.mkv" % i for i in range(5)])
        self.assertEqual(len([s for s in self.said if "next time again" in s]), 3)
        FakeYouTube.fail = None
        self.assertEqual(self.go(), (1, 0), self.said)

    def outage(self, looks, since=""):
        """There's no connection from the video with this in its name on, and it's back at that look"""
        FakeYouTube.broken = {since: 'ERROR: query "Band Song" page 1: Unable to download API page: [Errno -2] Name or service '
                                     "not known (caused by TransportError('[Errno -2] Name or service not known'))"}
        left = [looks]

        def there(_):
            left[0] -= 1
            if left[0] <= 0:
                FakeYouTube.broken = {}
            return left[0] <= 0
        return mock.patch.object(sound.YouTube, "there", there)

    def search_for(self, names, **more):
        """A run over these that only searches, without ffmpeg"""
        better = self.better()
        return better.apply(names, what=lambda name: "found %s" % better.youtube.search(name, SECONDS)[0], **more)

    def test_the_connection_goes_away(self):
        """A run takes days: without a connection it waits, however long that is, and goes on with the same video"""
        FakeYouTube.found = ["right_right"]
        names = ["BAND - Song %d.mkv" % i for i in range(5)]
        with self.outage(looks=40, since=names[1]), mock.patch.multiple(sound, LOOK_AGAIN=0, STILL_GONE=1e9):
            self.assertEqual(self.search_for(names), (5, 0), self.said)
        self.assertEqual([s.split("]")[0] for s in self.said], ["[1/5", "  No connection to YouTube. It looks every minute and "
                         "goes on by itself once it's back. If other devices are online, this machine's network or its DNS server "
                         "needs a look.", "  YouTube is there again after 1 min, it goes on.", "[2/5", "[3/5", "[4/5", "[5/5"])
        self.assertEqual(FakeYouTube.asked.count("ytsearch15:" + names[1]), 2)
        # While it's waiting, it says so now and then
        self.said.clear()
        with self.outage(looks=4), mock.patch.multiple(sound, LOOK_AGAIN=0, STILL_GONE=0):
            self.assertEqual(self.search_for(names), (5, 0), self.said)
        self.assertEqual(len([s for s in self.said if "Still no connection" in s]), 2, self.said)

    def test_gone_while_it_was_found(self):
        """The connection goes between two candidates: the next one isn't the wrong recording for good because of that"""
        self.video("BAND - Song", tags=("-metadata", "comment=https://youtu.be/right_right"))
        FakeYouTube.found = ["another_one"]
        FakeYouTube.broken = {"v=right_right": "ERROR: [youtube] right_right: Unable to download webpage: The read operation timed out"}

        def there(_):
            FakeYouTube.broken = {}
            return True  # it was only gone for a moment
        with mock.patch.object(sound.YouTube, "there", there):
            self.assertEqual(self.go(), (1, 0), self.said)
        self.assertNotIn("ytsearch15:Band Song", FakeYouTube.asked)

    def test_one_that_doesnt_come_through(self):
        """YouTube is there, but one video times out: the others go on, it comes once more at the end, and isn't noted as
        one that nothing better was found for"""
        FakeYouTube.found = ["right_right"]
        FakeYouTube.broken = {"B - Song": "ERROR: [youtube] sooner_soon: The read operation timed out"}
        self.assertEqual(self.search_for(["A - Song.mkv", "B - Song.mkv", "C - Song.mkv"]), (2, 1), self.said)
        self.assertEqual([s.split("]")[0] for s in self.said], ["[1/3", "[2/3", "[3/4", "[4/4"])
        self.assertIn("once more at the end", self.said[1])
        self.assertIn("B - Song.mkv: YouTube: [youtube] sooner_soon: The read operation timed out; next time again", self.said[3])
        self.assertEqual(self.better().notes, {})

    def test_three_that_dont_come_through(self):
        """Then it's YouTube rather than the videos: a break, and after all the others they get another chance"""
        FakeYouTube.found = ["right_right"]
        FakeYouTube.fail = "ERROR: query: Unable to download API page: HTTP Error 503: Service Unavailable"
        slept = []

        def sleep(seconds):
            slept.append(seconds)
            if seconds == sound.BREAK:
                FakeYouTube.fail = None
        with mock.patch.object(sound.time, "sleep", sleep):
            self.assertEqual(self.search_for(["BAND - Song %d.mkv" % i for i in range(4)]), (4, 0), self.said)
        self.assertEqual(slept.count(sound.BREAK), 1)
        self.assertEqual(len([s for s in self.said if "3 in a row didn't come through" in s]), 1)

    def test_incomplete(self):
        """Not much better, but yt-dlp couldn't see everything there is: not the last word about this video"""
        self.video("BAND - Song", tags=("-metadata", "comment=https://youtu.be/thin_thin_t"))
        FakeYouTube.unsolved = True
        self.assertEqual(self.go(), (0, 1), self.said)
        self.assertIn("incomplete", self.said[-1])
        self.assertNotIn("kept", self.better().notes["BAND - Song.mkv"])
        FakeYouTube.videos["thin_thin_t"]["file"] = self.at("right.webm")  # what there is was enough
        self.assertEqual(self.go(), (1, 0), self.said)
        # And without any format at all
        self.video("BAND - Other", tags=("-metadata", "comment=https://youtu.be/nothing_at_"))
        self.assertEqual(self.go(), (0, 1), self.said)
        self.assertIn("incomplete", self.said[-1])

    def test_other_words(self):
        """A version for the radio is the same recording in all five places, but a word is bleeped or missing. It isn't taken,
        and the one with every word is, when that's there, too"""
        path = self.video("BAND - Song", tags=("-metadata", "comment=https://youtu.be/bleep_bleep"))
        s = sound.Sounds(*TOOLS)
        for name, at in (("bleeped", 17), ("muted", 26)):
            self.assertGreater(s.compare(path, self.at(name + ".webm"), SECONDS)[0], 0.95)
            self.assertAlmostEqual(s.differs(path, self.at(name + ".webm"), SECONDS, 0), at, delta=0.3)
        for name in ("right", "thin", "later", "sooner"):  # the same, however much sound, and wherever it starts
            self.assertIsNone(s.differs(path, self.at(name + ".webm"), SECONDS, s.compare(path, self.at(name + ".webm"), SECONDS)[1]), name)
        before = open(path, "rb").read()
        FakeYouTube.found = ["bleep_bleep", "muted_muted"]
        self.assertEqual(self.go(), (0, 1), self.said)
        self.assertIn("different at 0:26 (a bleeped or changed word?)", self.said[-1])
        self.assertEqual(open(path, "rb").read(), before)
        better = self.better()
        better.notes.clear()
        FakeYouTube.found.append("right_right")
        self.assertEqual(self.go(better), (1, 0), self.said)
        self.assertIn("right_right", self.said[-1])
        # As a link, it's as good as any
        better.notes.clear()
        FakeYouTube.found = ["muted_muted"]
        os.remove(path)
        self.video("BAND - Song")
        self.assertEqual(better.apply(["BAND - Song.mkv"], what=better.find_link, mark="nolink"), (1, 0), self.said)

    def test_check(self):
        """Those replaced before that was looked at: found, also while another one is at work, and put back only when wanted"""
        for name, video_id in (("A", "right_right"), ("B", "bleep_bleep"), ("C", "muted_muted")):
            self.video(name + " - Song", tags=("-metadata", "comment=https://youtu.be/" + video_id))
        self.video("D - Never")
        with mock.patch.object(sound.Sounds, "differs", lambda *_: None):
            self.assertEqual(self.go(), (3, 1), self.said)

        def main(*args):
            out = io.StringIO()
            with contextlib.redirect_stdout(out), mock.patch.object(sound.os, "nice", lambda n: n):
                self.assertEqual(sound.main([self.folder, "--data", self.data] + list(args)), 0)
            return out.getvalue()
        with open(os.path.join(self.data, "sound.pid"), "w") as f:
            f.write(str(self.busy()))
        said = main("--check")
        self.assertIn("B - Song.mkv: not the same recording everywhere, it's different at 0:17", said)
        self.assertIn("C - Song.mkv: not the same recording everywhere, it's different at 0:26", said)
        self.assertIn("3 with another sound, 2 of them not the same as before.", said)
        self.assertIn("--stop", said)
        self.assertEqual(self.streams(os.path.join(self.folder, "B - Song.mkv"))[0][1], "a:opus")
        main("--stop")
        self.assertIn("2 put back", main("--check", "--apply"))
        self.assertEqual([self.streams(os.path.join(self.folder, n + " - Song.mkv"))[0][1] for n in "ABC"], ["a:opus", "a:aac", "a:aac"])
        self.assertIn("1 with another sound, all the same as before.", main("--check"))

    def test_cut_videos(self):
        """Somebody cut the end off: the new sound ends there, too. Those done before that was looked at are found and put right"""
        whole = self.video("WHOLE - Song", tags=("-metadata", "comment=https://youtu.be/right_right"))
        end = os.path.join(self.folder, "END - Song.mkv")
        ff("-i", whole, "-map", "0:v", "-map", "0:a", "-t", "32", "-c", "copy", end)
        s = sound.Sounds(*TOOLS)
        ends = lambda path: s.ends(s.probe(path))
        pictures = {p: s.picture(p) for p in (whole, end)}
        was = {p: ends(p) for p in pictures}
        self.assertAlmostEqual(was[end]["file"], 32, delta=0.2)
        better = self.better()
        self.assertEqual(self.go(better), (2, 0), self.said)
        for path, picture in pictures.items():
            self.assertEqual(s.about(path)["codec"], "opus")
            self.assertEqual(s.picture(path), picture)
            self.assertAlmostEqual(ends(path)["audio"], was[path]["file"], delta=0.1)
        self.assertEqual((better.check(), better.longer()), ([], {}), self.said)

        def main(*args):
            out = io.StringIO()
            with contextlib.redirect_stdout(out), mock.patch.object(sound.os, "nice", lambda n: n):
                self.assertEqual(sound.main([self.folder, "--data", self.data] + list(args)), 0)
            return out.getvalue()
        # As it was done before: found, and put right, or its old sound put back
        for fix in (True, False):
            self.assertEqual(self.better(match="END").undo(), 1, self.said)
            self.assertAlmostEqual(ends(end)["file"], 32, delta=0.2)
            again = self.better(match="END")
            again.notes.pop("END - Song.mkv")
            with mock.patch.object(sound, "LONGER", 1000):
                self.assertEqual(self.go(again), (1, 0), self.said)
            self.assertAlmostEqual(ends(end)["file"], SECONDS, delta=0.2)
            if fix:
                self.assertEqual(self.better(match="END").check(), [], self.said)
                said = main("--ends")
                self.assertIn("END - Song.mkv: its sound goes on for 8.0 seconds after the end", said)
                self.assertIn("2 with another sound, 1 of them longer than the video.", said)
                self.assertIn("Nothing was changed. The same command with --apply ends their sound with the video", said)
                self.assertAlmostEqual(ends(end)["file"], SECONDS, delta=0.2)
                self.assertIn("1 end with the video now.", main("--ends", "--apply"))
                self.assertAlmostEqual(ends(end)["file"], 32, delta=0.2)
                self.assertEqual((s.picture(end), s.about(end)["codec"]), (pictures[end], "opus"))
                self.assertIn("all of them end with the video.", main("--ends"))

    def test_quiet_beginning(self):
        """A beginning far quieter than the song, with a hiss that each copy has its own way, doesn't speak against it. In a loud
        place it does, and another version isn't taken because of it, either"""
        def made(out, pcm, seed, *codec, quiet=(0, 6)):
            there = "between(t,%d,%d)" % quiet
            ff("-f", "s16le", "-ar", str(RATE), "-ac", "1", "-i", self.at(pcm + ".pcm"), "-filter_complex",
               "[0:a]volume='if(%s,0.02,0.6)':eval=frame[a];anoisesrc=r=%d:a=0.03:seed=%d:d=%d,volume='%s':eval=frame[n];"
               "[a][n]amix=2:duration=first:normalize=0" % (there, RATE, seed, SECONDS, there), "-ac", "2", *codec, self.at(out))
            return self.at(out)
        aac, opus = ("-ar", "44100", "-c:a", "aac", "-b:a", "128k"), ("-c:a", "libopus", "-b:a", "192k")
        s = sound.Sounds(*TOOLS)
        old = made("soft.mka", "song", 1, *aac)
        level = [sound.loudness(s.pcm(old, t, 4, 1000)) for t in (1.2, 10)]
        self.assertTrue(30 < level[0] < level[1] / sound.QUIET, level)
        new = made("soft.webm", "song", 2, *opus)
        self.assertLess(max(sound.fits(s.pcm(old, 1.2, 4, 6000), s.pcm(new, 1.1, 4.2, 6000))), sound.ALIKE)
        alike, later = s.same(old, new, SECONDS)
        self.assertGreater(alike, 0.99)
        self.assertAlmostEqual(later, 0, delta=0.03)
        with self.assertRaisesRegex(sound.Problem, "not the same recording"):
            s.compare(old, made("soft-karaoke.webm", "karaoke", 2, *opus), SECONDS)
        with self.assertRaisesRegex(sound.Problem, "the same recording|not the same"):
            s.compare(old, made("hiss.webm", "song", 2, *opus, quiet=(18, 26)), SECONDS)

    def test_between_the_samples(self):
        """The same bright sound, a fraction of a millisecond apart, as Matroska's rounding leaves it: that's no difference"""
        whole = [self.at("whole.wav"), self.at("moved.wav")]
        noise = ("anoisesrc=r=48000:a=0.5:seed=3:d=30,bandpass=f=2000:w=1200,volume=3[h];anoisesrc=r=48000:a=0.5:seed=4:d=30,"
                 "lowpass=f=150,lowpass=f=150,volume=0.3[l];[h][l]amix=2:normalize=0")
        for path, cut in zip(whole, (0, 4)):  # 4 samples of 48 kHz are half of one of 6 kHz
            ff("-f", "lavfi", "-i", noise + ",atrim=start_sample=%d,asetpts=PTS-STARTPTS" % cut, "-ac", "2", path)
        s = sound.Sounds(*TOOLS)
        self.assertLess(max(sound.fits(s.pcm(whole[0], 10, 4, 6000), s.pcm(whole[1], 9.9, 4.2, 6000))), sound.ALIKE)
        self.assertGreater(s.compare(whole[0], whole[1], 29.9)[0], 0.99)

    def test_remade_by_somebody(self):
        """Somebody's own 60 fps version of the clip fits exactly, but its sound is a copy of a copy: not taken. One in the
        artist's own channel is"""
        self.video("BAND - Song")
        FakeYouTube.videos["remade_remd"] = dict(FakeYouTube.videos["right_right"], about={"channel": "Somebody", "title": "60fps | BAND - Song"})
        FakeYouTube.found = ["remade_remd"]
        self.assertEqual(self.go(), (0, 1), self.said)
        self.assertIn("not found on YouTube", self.said[-1])
        FakeYouTube.videos["remade_remd"]["about"] = {"channel": "Band", "title": "BAND - Song (4K 60 FPS)"}
        again = self.better()
        again.notes.clear()
        self.assertEqual(self.go(again), (1, 0), self.said)

    def test_one_that_cant_be_opened(self):
        """Another recording is found, but one that may be the right one couldn't be looked at: that's not the last word. One
        that YouTube doesn't have any more is"""
        self.video("BAND - Song")
        FakeYouTube.found = ["right_right", "another_one"]
        FakeYouTube.broken = {"v=right_right": "ERROR: unable to download video data: HTTP Error 403: Forbidden"}
        self.assertEqual(self.go(), (0, 1), self.said)
        self.assertIn("HTTP Error 403: Forbidden; next time again", self.said[-1])
        FakeYouTube.broken = {"v=right_right": "ERROR: [youtube] x: Sign in to confirm your age. This video may be inappropriate for some "
                                               "users. Use --cookies-from-browser"}
        self.assertEqual(self.go(), (0, 1), self.said)
        self.assertIn("age-restricted; --premium can look at it with your login; next time again", self.said[-1])
        FakeYouTube.broken = {}
        self.assertEqual(self.go(), (1, 0), self.said)
        self.video("BAND - Other")
        FakeYouTube.found = ["right_right", "another_one"]
        FakeYouTube.broken = {"v=right_right": "ERROR: [youtube] x: Video unavailable. This video has been removed by the uploader"}
        self.assertEqual(self.go(), (0, 1), self.said)
        self.assertIn("stays as it is, not the same recording", self.said[-1])

    def test_odd_pictures(self):
        """Cut somewhere, so it doesn't begin with a keyframe: every frame stays. A picture that isn't the same is noticed"""
        path = self.video("BAND - Song", tags=("-metadata", "comment=https://youtu.be/right_right"))
        for first in (1, 5):
            cut = os.path.join(self.folder, "CUT - Song %d.mkv" % first)
            ff("-i", path, "-map", "0:v", "-map", "0:a", "-c", "copy", "-copyinkf", "-bsf:v", "noise=drop='lt(n\\,%d)'" % first, cut)
        s = sound.Sounds(*TOOLS)
        before = {n: s.picture(os.path.join(self.folder, n)) for n in os.listdir(self.folder)}
        self.assertEqual({len(p) for p in before.values()}, {SECONDS * 25, SECONDS * 25 - 1, SECONDS * 25 - 5})
        self.assertEqual(self.go(), (3, 0), self.said)
        for name, picture in before.items():
            after = s.picture(os.path.join(self.folder, name))
            self.assertEqual([p.split(",")[1] for p in after], [p.split(",")[1] for p in picture], name)
        self.assertIsNone(s.picture_changed(path, path))
        self.assertEqual(s.picture_changed(path, cut), "%d frames instead of %d" % (SECONDS * 25 - 5, SECONDS * 25))
        with mock.patch.object(s, "picture", lambda p: {"a": ["0.000000,900", "0.040000,50"], "b": ["0.001000,900", "0.040000,51"],
                                                        "c": ["0.000000,900", "0.060000,50"], "d": ["0.000000,900", "0.041000,50"]}[p]):
            self.assertEqual(s.picture_changed("a", "b"), "frame 2: 0.040000,51 instead of 0.040000,50")
            self.assertEqual(s.picture_changed("a", "c"), "frame 2: 0.060000,50 instead of 0.040000,50")
            self.assertIsNone(s.picture_changed("a", "d"))

    def test_tangled_pictures(self):
        """H.264 with its frames in a more tangled order than its header says: ffmpeg shows some of them later when it copies
        them. They stay where they are, also when the old sound comes back"""
        for name, order, seconds in (("a", "bframes=1:b-pyramid=none:keyint=25:b-adapt=0", 2),
                                     ("b", "bframes=7:b-pyramid=normal:keyint=100:b-adapt=0:ref=5", SECONDS - 2)):
            ff("-f", "lavfi", "-i", "testsrc2=s=320x180:r=25:d=%d,noise=alls=20:allf=t" % seconds, "-c:v", "libx264", "-x264-params",
               order, os.path.join(self.data, name + ".mkv"))
        with open(os.path.join(self.data, "list"), "w") as f:
            f.write("file a.mkv\nfile b.mkv\n")
        path = os.path.join(self.folder, "BAND - Song.mkv")
        ff("-f", "concat", "-i", os.path.join(self.data, "list"), "-i", self.at("old.m4a"), "-map", "0:v", "-map", "1:a", "-c", "copy",
           "-bsf:v", "setts=pts=PTS:dts=DTS-1/TB", "-metadata", "comment=https://youtu.be/right_right", path)
        s = sound.Sounds(*TOOLS)
        before, out = s.picture(path), os.path.join(self.data, "out.mkv")
        s.replace(path, self.at("right.webm"), out, 0, s.about(path))
        self.assertRegex(s.picture_changed(path, out), r"^frame \d+: [\d.]+,(\d+) instead of [\d.]+,\1$")
        self.assertEqual(self.go(), (1, 0), self.said)
        self.assertEqual(s.picture(path), before)
        self.assertEqual(self.better().undo(), 1, self.said)
        self.assertEqual(s.picture(path), before)
        # With an ffmpeg that can't help it, it's left alone, and says where
        whole = open(path, "rb").read()
        better, real = self.better(), sound.Sounds.replace

        def replace(this, *args, early=False, **more):
            if early:
                raise sound.Problem("ffmpeg: Unknown bitstream filter setts")
            return real(this, *args, **more)
        better.notes.clear()
        with mock.patch.object(sound.Sounds, "replace", replace):
            self.assertEqual(self.go(better), (0, 1), self.said)
        self.assertRegex(self.said[-1], r"the picture would have changed \(frame \d+: ")
        self.assertEqual(open(path, "rb").read(), whole)

    def test_there(self):
        """Any answer will do, except that it has a problem itself"""
        codes = []

        class Answer(BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(codes[0])
                self.end_headers()

            def log_message(self, *args):
                pass
        server = HTTPServer(("127.0.0.1", 0), Answer)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        mock.patch.stopall()
        youtube = sound.YouTube(FakeEngine(), TOOLS[0])
        try:
            with mock.patch.object(sound, "HELLO", "http://127.0.0.1:%d/generate_204" % server.server_port):
                for code, there in ((204, True), (404, True), (503, False)):
                    codes[:] = [code]
                    self.assertEqual(youtube.there(), there, code)
                server.shutdown()
                server.server_close()
                self.assertFalse(youtube.there())
            with mock.patch.object(sound, "HELLO", "http://nowhere.invalid/"):
                self.assertFalse(youtube.there())
        finally:
            server.server_close()

    def test_main_only_looks(self):
        """Without --apply nothing changes, and it says how to go on"""
        path = self.video("BAND - Song")
        before = open(path, "rb").read()
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(sound.main([self.folder, "--data", self.data, "--list"]), 0)
        self.assertIn("1 have very little sound", out.getvalue())
        self.assertIn("BAND - Song.mkv", out.getvalue())
        self.assertIn("--apply --links", out.getvalue())
        self.assertEqual(open(path, "rb").read(), before)
        self.assertNotIn("sound.pid", os.listdir(self.data))
        notes = [n for n in os.listdir(self.data) if n.endswith(".json") and n.startswith("sound-")]
        with open(os.path.join(self.data, notes[0])) as f:
            self.assertEqual(json.load(f)["BAND - Song.mkv"]["about"]["codec"], "aac")


    def test_main_applies(self):
        """The whole way: three at first, then the rest, then back; a second one meanwhile isn't started"""
        for i in range(3):
            self.video("BAND - Song %d \u0416" % i, tags=("-metadata", "comment=https://youtu.be/right_right"))

        class Ready(FakeEngine):
            def __init__(self, *_, **__):
                pass

            def ready(self):
                return True

        def main(*args):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                code = sound.main([self.folder, "--data", self.data] + list(args))
            return code, out.getvalue()

        real = (sound.Engine, sound.PAUSE, sound.os.nice, sound.find_kodi, signal.getsignal(signal.SIGTERM),
                signal.getsignal(signal.SIGHUP))
        kodi = FakeKodi({os.path.join(self.folder, n): None for n in os.listdir(self.folder)})
        sound.Engine, sound.PAUSE, sound.os.nice, sound.find_kodi = Ready, 0, lambda n: n, lambda folder: kodi
        try:
            code, said = main("--apply", "--limit", "1")
            self.assertEqual(code, 0)
            self.assertIn("1 have more sound now, 0 stayed", said)
            with open(os.path.join(self.data, "sound.pid"), "w") as f:
                f.write(str(self.busy()))
            self.assertIn("running already", main("--apply")[1])
            self.assertIn("Stopped", main("--stop")[1])
            self.assertIn("2 have more sound now, 0 stayed", main("--apply")[1])
            self.assertIn("3 put back", main("--undo")[1])
            self.assertIn("3 of them were looked at before", main("--apply")[1])
            self.assertEqual(list(kodi.files.values()), [{"youtube": "right_right"}] * 3)
            # With --links, one with good sound gets its link, too
            self.video("DVD - Song", codec=("ac3", "-b:a", "192k"))
            kodi.files[os.path.join(self.folder, "DVD - Song.mkv")] = None
            FakeYouTube.found = ["right_right"]
            self.assertIn("--links looks for the others (1)", main()[1])
            self.assertIn("1 more links found, 0 not", main("--apply", "--links")[1])
            self.assertEqual(kodi.files[os.path.join(self.folder, "DVD - Song.mkv")], {"youtube": "right_right"})
        finally:
            sound.Engine, sound.PAUSE, sound.os.nice, sound.find_kodi = real[:4]
            signal.signal(signal.SIGTERM, real[4])
            signal.signal(signal.SIGHUP, real[5])

    def test_its_folder_goes_away(self):
        """Started in the add-on's folder, as the README says, and then there's an update: it works somewhere else, where
        Deno starts, too. A folder given as seen from there is still found, and the next command finds itself where it was"""
        self.video("BAND - Song", tags=("-metadata", "comment=https://youtu.be/right_right"))
        addon, seen = os.path.join(self.data, "addon", "lib"), []
        os.makedirs(addon)

        class Updated(FakeEngine):
            def __init__(self, *_, **__):
                pass

            def ready(self):
                shutil.rmtree(addon)
                return True

            @contextlib.contextmanager
            def using_ytdlp(self):
                seen.append(subprocess.run([sys.executable, "-c", "import os; print(os.getcwd())"], capture_output=True,
                                           text=True).stdout.strip())
                yield types.SimpleNamespace(YoutubeDL=FakeYouTube)
        before = signal.getsignal(signal.SIGTERM), signal.getsignal(signal.SIGHUP), os.getcwd()
        out = io.StringIO()
        try:
            os.chdir(addon)
            with contextlib.redirect_stdout(out), mock.patch.object(sound, "Engine", Updated), \
                    mock.patch.object(sound.os, "nice", lambda n: n), mock.patch.object(sound, "find_kodi", lambda folder: None):
                self.assertEqual(sound.main([os.path.relpath(self.folder), "--data", "../..", "--apply"]), 0, out.getvalue())
                os.chdir(self.folder)
                self.assertEqual(sound.main([".", "--data", self.data]), 0)
                self.assertTrue(os.path.samefile(os.getcwd(), self.folder))
        finally:
            os.chdir(before[2])
            signal.signal(signal.SIGTERM, before[0])
            signal.signal(signal.SIGHUP, before[1])
        self.assertIn("1 have more sound now, 0 stayed", out.getvalue())
        self.assertTrue(seen)
        self.assertEqual({os.path.realpath(s) for s in seen}, {os.path.realpath(self.data)})

    def test_again_for_some(self):
        """--again with --match: the others keep what was found out about them"""
        for name in ("A - Song", "B - Song"):
            self.video(name)
        better = self.better()
        better.look()
        for name in ("A - Song.mkv", "B - Song.mkv"):
            better.note(name, premium="YouTube Premium has no better sound for it", kept="not found on YouTube")
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(sound.main([self.folder, "--data", self.data, "--again", "--match", "a - "]), 0)
        notes = self.better().notes
        self.assertEqual([{"premium", "kept"} & set(notes[n]) for n in ("A - Song.mkv", "B - Song.mkv")], [set(), {"premium", "kept"}])

    def test_stopped_while_it_waits(self):
        """--stop ends it also while there's no connection"""
        self.video("BAND - Song", tags=("-metadata", "comment=https://youtu.be/right_right"))

        class Ready(FakeEngine):
            def __init__(self, *_, **__):
                pass

            def ready(self):
                return True
        before = signal.getsignal(signal.SIGTERM), signal.getsignal(signal.SIGHUP)
        out = io.StringIO()
        timer = threading.Timer(3, lambda: os.kill(os.getpid(), signal.SIGTERM))
        try:
            with self.outage(looks=10 ** 9), contextlib.redirect_stdout(out), mock.patch.object(sound, "Engine", Ready), \
                    mock.patch.object(sound.os, "nice", lambda n: n), mock.patch.object(sound, "find_kodi", lambda folder: None):
                timer.start()
                began = time.monotonic()
                self.assertEqual(sound.main([self.folder, "--data", self.data, "--apply"]), 0)
                self.assertLess(time.monotonic() - began, 30)
        finally:
            timer.cancel()
            signal.signal(signal.SIGTERM, before[0])
            signal.signal(signal.SIGHUP, before[1])
        self.assertIn("No connection to YouTube", out.getvalue())
        self.assertIn("Stopped. The same command goes on from here.", out.getvalue())
        self.assertNotIn("sound.pid", os.listdir(self.data))

    def busy(self):
        """Something that looks like one at work"""
        p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)", "ytcast_ytdlp"])
        self.addCleanup(p.wait)
        self.addCleanup(p.kill)
        for _ in range(200):  # its command line is there a moment after it
            with open("/proc/%d/cmdline" % p.pid, "rb") as f:
                if b"ytcast_ytdlp" in f.read():
                    break
            time.sleep(0.05)
        return p.pid


if __name__ == "__main__":
    unittest.main()
