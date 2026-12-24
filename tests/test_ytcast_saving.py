# Copyright 2026 Eugeniusz-Gienek
# Licensed under the MIT License, see LICENSE.txt
"""The receiver's saving thread: on this box (a saver stands in) and with an mvget server (a fake one)"""

import base64
import io
import json
import os
import sys
import threading
import time
import unittest
import urllib.error

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "service.ytcast", "resources", "lib"))
from ytcast import saving  # noqa: E402

JOB = {"video_id": "dlrQFzLneY4", "title": "TARJA - Dark Christmas", "how": "box", "library": "/lib",
       "quality": 2160, "hevc": True, "av1": False,
       "mvget": {"url": "aigpt:8765", "user": "windy", "password": "secret"}}


def wait_for(check, timeout=10):
    end = time.time() + timeout
    while time.time() < end:
        if check():
            return True
        time.sleep(0.02)
    return check()


class Response(object):
    def __init__(self, data):
        self.data = json.dumps(data).encode()

    def read(self):
        return self.data

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class FakeMvget(object):
    """mvget's API as far as the receiver uses it"""

    def __init__(self, steps, password="secret"):
        self.steps = list(steps)
        self.password = password
        self.requests = []

    def open(self, request, timeout):
        self.requests.append(request)
        auth = base64.b64decode(request.get_header("Authorization")[6:]).decode()
        if auth != "windy:" + self.password:
            raise urllib.error.HTTPError(request.full_url, 401, "Unauthorized", {}, io.BytesIO(b""))
        if request.full_url.endswith("/api/add"):
            return Response({"queued": ["20261224-1900-ab12"]})
        if request.full_url.endswith("/api/remove"):
            return Response({"ok": True})
        job = dict(self.steps.pop(0) if len(self.steps) > 1 else self.steps[0], id="20261224-1900-ab12")
        return Response({"jobs": [{"id": "other", "status": "done"}, job]})


class SavingTest(unittest.TestCase):
    def setUp(self):
        self.posts = []
        self.logged = []
        self.made = []

    def tearDown(self):
        for s in self.made:
            s.stop(2)
            self.assertFalse(s.thread and s.thread.is_alive())

    def make(self, saver=None, opener=None):
        s = saving.Saving(lambda kind, data: self.posts.append((kind, data)), self.logged.append,
                          lambda: saver, opener=opener, poll=0.01)
        self.made.append(s)
        return s

    def states(self):
        return [d["state"] for _, d in self.posts]

    def test_on_this_box(self):
        """The saver's steps go out (the same step at most once a second), then the result"""
        class Saver(object):
            def save(self, video_id, library, max_height, hevc, av1, status, cancelled):
                self.args = (video_id, library, max_height, hevc, av1)
                for i in range(50):
                    status("video", i / 50.0)
                status("tagging")
                return {"file": "TARJA - Dark Christmas.mkv", "sure": True}
        saver = Saver()
        s = self.make(saver)
        self.assertEqual(s.save(dict(JOB)), 0)
        self.assertTrue(wait_for(lambda: "done" in self.states()))
        self.assertEqual(saver.args, ("dlrQFzLneY4", "/lib", 2160, True, False))
        steps = [d["step"] for _, d in self.posts if d["state"] == "progress"]
        self.assertEqual(steps, ["video", "tagging"])  # 50 of the same in a moment: one report
        self.assertEqual(self.posts[-1][1]["result"]["file"], "TARJA - Dark Christmas.mkv")
        self.assertFalse(s.busy())

    def test_one_at_a_time(self):
        gate = threading.Event()

        class Saver(object):
            def save(self, video_id, *args, **kwargs):
                gate.wait(5)
                return {"file": video_id + ".mkv"}
        s = self.make(Saver())
        self.assertEqual(s.save(dict(JOB)), 0)
        self.assertTrue(wait_for(s.busy))
        self.assertEqual(s.save(dict(JOB, video_id="aaaaaaaaaaa")), 1)  # one before it
        gate.set()
        self.assertTrue(wait_for(lambda: self.states().count("done") == 2))
        self.assertEqual([d["result"]["file"] for _, d in self.posts if d["state"] == "done"],
                         ["dlrQFzLneY4.mkv", "aaaaaaaaaaa.mkv"])

    def test_queue(self):
        """What runs and what waits can be seen, reordered and taken back; finished ones stay listed for a while"""
        gate = threading.Event()
        started = []

        class Saver(object):
            def save(self, video_id, library, max_height, hevc, av1, status, cancelled):
                started.append(video_id)
                status("video", 0.25)
                while not gate.is_set():
                    if cancelled():
                        raise saving.Cancelled()
                    time.sleep(0.01)
                return {"file": video_id + ".mkv", "sure": True}
        s = self.make(Saver())
        for n, video in enumerate(["first", "second", "third", "fourth"]):
            s.save(dict(JOB, id=n + 1, video_id=video, title=video.title()))
        self.assertTrue(wait_for(lambda: started == ["first"]))
        self.assertTrue(wait_for(lambda: s.snapshot()["jobs"][0].get("step") == "video"))
        snap = s.snapshot()
        self.assertEqual([(j["id"], j["state"]) for j in snap["jobs"]],
                         [(1, "saving"), (2, "waiting"), (3, "waiting"), (4, "waiting")])
        self.assertEqual((snap["jobs"][0]["step"], snap["jobs"][0]["fraction"]), ("video", 0.25))
        self.assertEqual(s.find("third")["id"], 3)
        self.assertIsNone(s.find("fifth"))
        self.assertTrue(s.move(4, 0))  # the fourth goes next
        self.assertFalse(s.move(1, 0))  # the running one can't move
        self.assertEqual(s.cancel_job(2), "waiting")
        self.assertIsNone(s.cancel_job(99))
        self.assertEqual([j["id"] for j in s.snapshot()["jobs"]], [1, 4, 3])
        self.assertEqual(s.cancel_job(1), "running")
        self.assertTrue(wait_for(lambda: started == ["first", "fourth"]))
        gate.set()
        self.assertTrue(wait_for(lambda: not s.busy()))
        self.assertEqual(started, ["first", "fourth", "third"])
        done = s.snapshot()["done"]
        self.assertEqual([(j["id"], j["state"]) for j in done],
                         [(3, "done"), (4, "done"), (1, "cancelled"), (2, "cancelled")])
        self.assertEqual(done[0]["result"]["file"], "third.mkv")
        self.assertIn("at", done[0])
        self.assertNotIn("mvget", done[0])  # no password for remotes
        self.assertIn("queue", self.states())

    def test_mvget_cancelled_before_it_starts(self):
        """Taken back while mvget hasn't started it: taken off mvget's queue too"""
        mvget = FakeMvget([{"status": "queued", "step": "waiting"}])
        s = self.make(opener=mvget.open)
        s.save(dict(JOB, id=7, how="mvget"))
        self.assertTrue(wait_for(lambda: len(mvget.requests) >= 2))
        self.assertEqual(s.cancel_job(7), "running")
        self.assertTrue(wait_for(lambda: "cancelled" in self.states()))
        self.assertEqual(mvget.requests[-1].full_url, "http://aigpt:8765/api/remove")
        self.assertEqual(json.loads(mvget.requests[-1].data), {"id": "20261224-1900-ab12"})

    def test_failed_and_stopped(self):
        class Saver(object):
            def save(self, video_id, library, max_height, hevc, av1, status, cancelled):
                if video_id == "bad":
                    error = Exception("not enough room")
                    error.kind = "space"
                    raise error
                while not cancelled():
                    time.sleep(0.01)
                raise type("Cancelled", (Exception,), {})()
        s = self.make(Saver())
        s.save(dict(JOB, video_id="bad"))
        self.assertTrue(wait_for(lambda: "failed" in self.states()))
        self.assertEqual((self.posts[-1][1]["kind"], self.posts[-1][1]["error"]), ("space", "not enough room"))
        s.save(dict(JOB))
        self.assertTrue(wait_for(lambda: s.current is not None))  # running, not only waiting
        started = time.time()
        s.stop(3)
        self.assertLess(time.time() - started, 1)
        self.assertEqual(self.states()[-1], "cancelled")
        self.assertFalse(s.thread.is_alive())

    def test_with_mvget(self):
        """The link goes to mvget (its user and password, X-Mvget), its steps show, and its result comes back"""
        mvget = FakeMvget([{"status": "queued", "step": "waiting"},
                           {"status": "running", "step": "downloading video", "progress": 40},
                           {"status": "running", "step": "tagging (mvtag)", "progress": None},
                           {"status": "done", "result": {"after": "TARJA - Dark Christmas.mkv", "status": "musicbrainz",
                                                         "artists": ["Tarja"], "title": "Dark Christmas"}}])
        s = self.make(opener=mvget.open)
        s.save(dict(JOB, how="mvget"))
        self.assertTrue(wait_for(lambda: "done" in self.states()))
        add = mvget.requests[0]
        self.assertEqual(add.full_url, "http://aigpt:8765/api/add")
        self.assertEqual(add.get_header("X-mvget"), "1")
        self.assertEqual(json.loads(add.data), {"url": "https://www.youtube.com/watch?v=dlrQFzLneY4"})
        self.assertEqual(mvget.requests[1].full_url, "http://aigpt:8765/api/jobs")
        progress = [(d["step"], d["fraction"], d["mvget"]) for _, d in self.posts if d["state"] == "progress"]
        self.assertEqual(progress, [("sent", None, False), ("downloading video", 0.4, True),
                                    ("tagging (mvtag)", None, True)])
        result = self.posts[-1][1]["result"]
        self.assertEqual((result["file"], result["sure"], result["artists"]),
                         ("TARJA - Dark Christmas.mkv", True, ["Tarja"]))

    def test_mvget_says_no(self):
        s = self.make(opener=FakeMvget([{"status": "failed", "error": "yt-dlp failed: private video"}]).open)
        s.save(dict(JOB, how="mvget"))
        self.assertTrue(wait_for(lambda: "failed" in self.states()))
        self.assertEqual((self.posts[-1][1]["kind"], self.posts[-1][1]["error"]),
                         ("mvget", "yt-dlp failed: private video"))
        self.posts.clear()
        s.save(dict(JOB, how="mvget", mvget=dict(JOB["mvget"], password="wrong")))
        self.assertTrue(wait_for(lambda: "failed" in self.states()))
        self.assertIn("password", self.posts[-1][1]["error"])

        def unreachable(request, timeout):
            raise urllib.error.URLError("Connection refused")
        self.posts.clear()
        self.make(opener=unreachable).save(dict(JOB, how="mvget"))
        self.assertTrue(wait_for(lambda: "failed" in self.states()))
        self.assertIn("can't reach http://aigpt:8765", self.posts[-1][1]["error"])


if __name__ == "__main__":
    unittest.main()
