# Copyright 2026 Eugeniusz-Gienek
# Licensed under the MIT License, see LICENSE.txt
"""What isn't music in the music videos, as edit lists for Kodi: who wins, and whose files stay as they are"""

import json
import os
import shutil
import sys
import tempfile
import time
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "service.ytcast", "resources", "lib"))
from ytcast import skips  # noqa: E402
from ytcast.store import Store  # noqa: E402


class Vfs(object):
    """Kodi's xbmcvfs on this disk"""

    def __init__(self):
        self.read_only = ()

    class Stat(object):
        def __init__(self, path):
            self.path = path

        def st_mtime(self):
            return os.stat(self.path).st_mtime

    def exists(self, path):
        return os.path.exists(path)

    def delete(self, path):
        if path.startswith(self.read_only or "\0"):
            return False
        os.remove(path)
        return True

    def File(self, path, mode="r"):
        vfs = self

        class F(object):
            def read(self):
                with open(path, encoding="utf-8", newline="") as f:
                    return f.read()

            def write(self, text):
                if path.startswith(vfs.read_only or "\0"):
                    return False
                with open(path, "w", encoding="utf-8", newline="") as f:
                    f.write(text)
                return True

            def close(self):
                pass
        return F()


class SkipsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.videos = os.path.join(self.tmp, "Wideo", "")
        os.mkdir(self.videos)
        self.vfs, self.said = Vfs(), {}
        self.again()

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def again(self):
        self.skips = skips.Skips(Store(os.path.join(self.tmp, "skips.json")), self.vfs, self.said.__setitem__,
                                 lambda *a, **k: None)

    def video(self, name):
        path = self.videos + name
        open(path, "w").close()
        return path

    def edl(self, file):
        path = os.path.splitext(file)[0] + ".edl"
        if not os.path.exists(path):
            return None
        with open(path, encoding="utf-8") as f:
            return f.read()

    def lines(self, file):
        text = self.edl(file)
        return None if text is None else text.partition("\n")[2]

    def sync(self, *clips, **more):
        return self.skips.sync(dict(more, clips=[dict({"length": 200000}, **c) for c in clips]))

    def test_begins_and_ends_with_the_music(self):
        a = self.video("NIGHTWISH - Żółw & „Nemo”.mkv")
        r = self.sync({"file": a, "found": "300-14200 90000-95500 190000-199100", "video": "dlrQFzLneY4", "at": 5})
        self.assertEqual((1, 0, [], [], []), (r["written"], r["same"], r["here"], r["theirs"], r["failed"]))
        # From the very beginning, and to beyond the end: otherwise Kodi stands still there for some seconds
        self.assertEqual("0.000\t14.200\t0\n90.000\t95.500\t0\n190.000\t202.000\t0\n", self.lines(a))
        first = self.edl(a).split("\n")[0]
        self.assertTrue(first.startswith("## "), "Kodi passes over it")
        self.assertLess(len(first.encode("utf-8")), 1000)
        self.skips.tell()
        self.assertEqual({"files": 1}, self.said["ytcast.skips"])
        self.assertEqual(1, self.sync({"file": a, "found": "300-14200 90000-95500 190000-199100",
                                       "video": "dlrQFzLneY4", "at": 9})["same"])

    def test_the_newer_one_wins(self):
        a = self.video("a.mkv")
        self.sync({"file": a, "found": "0-10000", "video": "A" * 11, "at": 5})
        # A tablet that has asked earlier gets to know the newer one, and changes nothing
        r = self.sync({"file": a, "found": "0-8000", "video": "A" * 11, "at": 3})
        self.assertEqual(["0-10000"], [c["found"] for c in r["here"]])
        self.assertEqual(a, r["here"][0]["file"])
        self.assertEqual("0.000\t10.000\t0\n", self.lines(a))
        self.sync({"file": a, "found": "0-12000", "video": "A" * 11, "at": 7})
        self.assertEqual("0.000\t12.000\t0\n", self.lines(a))

    def test_by_hand_counts_for_more(self):
        a = self.video("a.mkv")
        self.sync({"file": a, "own": "0-9000", "found": "0-10000", "video": "A" * 11, "at": 5, "hand": 5})
        r = self.sync({"file": a, "found": "0-12000", "video": "A" * 11, "at": 99})
        self.assertEqual("0-9000", r["here"][0]["own"])
        self.assertEqual("0.000\t9.000\t0\n", self.lines(a))
        # Somebody wants all of it
        r = self.sync({"file": a, "own": "", "found": "0-10000", "video": "A" * 11, "at": 5, "hand": 100})
        self.assertEqual(1, r["removed"])
        self.assertIsNone(self.edl(a))
        r = self.sync({"file": a, "found": "0-12000", "video": "A" * 11, "at": 200})
        self.assertEqual("", r["here"][0]["own"])
        self.assertIsNone(self.edl(a))
        # And then no more
        self.sync({"file": a, "own": None, "found": "0-10000", "video": "A" * 11, "at": 5, "hand": 300})
        self.assertEqual("0.000\t10.000\t0\n", self.lines(a))

    def test_knowing_nothing_isnt_newer(self):
        a = self.video("a.mkv")
        self.sync({"file": a, "found": "0-10000", "video": "A" * 11, "at": 5})
        r = self.sync({"file": a, "found": "", "at": 50})
        self.assertEqual("0-10000", r["here"][0]["found"])
        r = self.sync({"file": a})
        self.assertEqual("0-10000", r["here"][0]["found"])
        r = self.sync({"file": a, "found": "", "video": "B" * 11, "at": 50})
        self.assertEqual("0-10000", r["here"][0]["found"])
        # For the same video, SponsorBlock has nothing any more
        r = self.sync({"file": a, "found": "", "video": "A" * 11, "at": 50})
        self.assertEqual(1, r["removed"])

    def test_others_edit_lists_stay(self):
        a = self.video("a.mkv")
        with open(self.videos + "a.edl", "w") as f:
            f.write("10 20 3\n")
        r = self.sync({"file": a, "found": "0-10000", "video": "A" * 11, "at": 5})
        self.assertEqual([a], r["theirs"])
        self.assertEqual("10 20 3\n", self.edl(a))
        self.sync(all=True)
        self.skips.clear()
        self.assertEqual("10 20 3\n", self.edl(a))
        # Nothing to say about it, then it's of no interest
        b = self.video("b.mkv")
        with open(self.videos + "b.edl", "w") as f:
            f.write("10 20 3\n")
        self.assertEqual([], self.sync({"file": b, "found": "", "video": "A" * 11, "at": 5})["theirs"])

    def test_the_file_itself_knows(self):
        """Kodi was set up anew, or another Kodi shares the folder"""
        a = self.video("a.mkv")
        self.sync({"file": a, "own": "0-9000", "at": 50, "hand": 50, "by": 2, "video": "A" * 11})
        os.remove(os.path.join(self.tmp, "skips.json"))
        self.again()
        r = self.sync({"file": a, "found": "0-12000", "video": "A" * 11, "at": 99})
        self.assertEqual(("0-9000", 50, "A" * 11, 2, 200000),
                         tuple(r["here"][0][k] for k in ("own", "hand", "video", "by", "length")))

    def test_changed_by_hand(self):
        a = self.video("a.mkv")
        self.sync({"file": a, "found": "0-10000 190000-200000", "video": "A" * 11, "at": 5})
        with open(self.videos + "a.edl", "a") as f:
            f.write("50.5 60 0\n")
        r = self.sync({"file": a, "found": "0-10000 190000-200000", "video": "A" * 11, "at": 5})
        self.assertEqual("0-10000 50500-60000 190000-200000", r["here"][0]["own"])
        self.assertGreater(r["here"][0]["hand"], (time.time() - 60) * 1000)

    def test_two_videos_of_one_name(self):
        a, b = self.video("a.mkv"), self.video("a.mp4")
        self.sync({"file": a, "found": "0-10000", "video": "A" * 11, "at": 5})
        self.assertEqual([b], self.sync({"file": b, "found": "0-20000", "video": "B" * 11, "at": 9})["theirs"])
        os.remove(a)
        self.assertEqual(1, self.sync({"file": b, "found": "0-20000", "video": "B" * 11, "at": 9})["written"])

    def test_cant_be_written(self):
        a = self.video("a.mkv")
        self.vfs.read_only = self.videos
        r = self.sync({"file": a, "found": "0-10000", "video": "A" * 11, "at": 5})
        self.assertEqual(([a], 0), (r["failed"], r["written"]))
        self.assertEqual({"files": 0}, self.said["ytcast.skips"])

    def test_what_isnt_right(self):
        a, t = self.video("a.mkv"), self.video("notes.txt")
        for bad in ({"found": "1-2x"}, {"found": "20-10"}, {"length": "x"}, {"video": "../../x"}, {"own": ["0-1"]}):
            self.sync(dict({"file": a, "found": "0-10000", "at": 5}, **bad))
        self.sync({"file": t, "found": "0-10000", "at": 5}, {"file": "plugin://x/a.mkv", "found": "0-10000", "at": 5},
                  {"file": self.videos + "gone.mkv", "found": "0-10000", "at": 5})
        self.skips.sync({"clips": ["x", None, {}]})
        self.assertEqual(["a.mkv", "notes.txt"], sorted(os.listdir(self.videos)))
        # Nothing of it would be left
        self.sync({"file": a, "found": "0-195000", "at": 5})
        self.assertIsNone(self.edl(a))

    def test_tidy_and_clear(self):
        a, b, c = self.video("a.mkv"), self.video("b.mkv"), self.video("c.mkv")
        self.sync(*[{"file": f, "found": "0-10000", "video": "A" * 11, "at": 5} for f in (a, b, c)])
        os.remove(a)
        r = self.sync({"file": b}, all=True)
        self.assertEqual(1, r["removed"])
        self.assertIsNone(self.edl(a))
        self.again()  # it's kept
        self.assertEqual({"removed": 2, "failed": []}, self.skips.clear())
        self.assertEqual(["b.mkv", "c.mkv"], sorted(os.listdir(self.videos)))
        self.assertEqual({"files": 0}, self.said["ytcast.skips"])

    def test_answers(self):
        a = self.video("a.mkv")
        self.skips.start()
        self.assertEqual({"files": 0}, self.said["ytcast.skips"])
        self.skips.ask("skips", {"ask": "k1", "clips": [{"file": a, "length": 200000, "found": "0-10000", "at": 5}]})
        end = time.time() + 5
        while "ytcast.skips.answer" not in self.said and time.time() < end:
            time.sleep(0.02)
        self.assertEqual(("k1", 1), tuple(self.said["ytcast.skips.answer"][k] for k in ("ask", "written")))
        json.dumps(self.said)
        self.skips.stop()
        self.skips.thread.join(5)
        self.assertFalse(self.skips.thread.is_alive())


if __name__ == "__main__":
    unittest.main()
