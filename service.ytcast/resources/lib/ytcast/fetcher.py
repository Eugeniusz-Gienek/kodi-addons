# Copyright 2026 Eugeniusz-Gienek
# Licensed under the MIT License, see LICENSE.txt
"""yt-dlp lookups on a thread of their own, one at a time, so the casts don't wait on them: the video asked for
now, the next one in the queue ahead of time, and getting yt-dlp ready (fetching it and its JavaScript runtime,
or newer ones). Results go to post(kind, data), which hands them to Kodi's thread. Plain Python, no Kodi.
"""

import queue
import threading
import time

AHEAD_KEEP = 30 * 60  # a video looked up ahead of time plays from that lookup for this long (links last hours)


class Fetcher(object):
    """engine(): the yt-dlp engine (made when first needed). setup: while yt-dlp or its runtime is being fetched,
    how far (0..1, or -1 when the size isn't known); None otherwise."""

    def __init__(self, engine, post, log, clock=time.time):
        self.engine = engine
        self.post = post
        self.log = log
        self.clock = clock
        self.jobs = queue.Queue()
        self.ahead = {}  # (video_id, quality, av1) -> (when, result)
        self.made = None  # the engine those lookups ahead came from
        self.setup = None
        self.thread = threading.Thread(target=self._run, name="ytcast-ytdlp", daemon=True)
        self.thread.start()

    def prepare(self):
        self.jobs.put(("prepare", None))

    def look_up(self, attempt, video_id, quality, av1):
        self.jobs.put(("lookup", (attempt, video_id, quality, av1)))

    def look_ahead(self, video_id, quality, av1):
        self.jobs.put(("ahead", (video_id, quality, av1)))

    def stop(self):
        self.jobs.put(None)

    def _status(self, what, fraction):
        self.setup = None if what is None else (-1.0 if fraction is None else fraction)

    def _current(self):
        """The engine as it is now. One made anew (its add-on was updated) doesn't play what the old one looked up
        ahead: that may be just what the update changes"""
        engine = self.engine()
        if engine is not self.made:
            self.ahead.clear()
            self.made = engine
        return engine

    def _engine(self, update=False):
        """The engine, ready; update: also look for newer yt-dlp and runtime when it's time"""
        engine = self._current()
        if update or not engine.ready():
            try:
                engine.prepare(self._status)
            finally:
                self.setup = None
        return engine

    def _fresh(self, key):
        found = self.ahead.get(key)
        return found if found and self.clock() - found[0] < AHEAD_KEEP else None

    def _run(self):
        while True:
            job = self.jobs.get()
            if job is None:
                return
            kind, data = job
            try:
                getattr(self, "_" + kind)(data)
            except Exception as e:
                self.log("yt-dlp %s failed: %s" % (kind, e))

    def _prepare(self, _):
        try:
            engine = self._current()
            was_ready = engine.ready()
            engine = self._engine(update=True)
            self.post("engine", {"ready": True, "first": not was_ready, "runtime": engine.runtime()})
        except Exception as e:
            self.post("engine", {"ready": False, "kind": getattr(e, "kind", "download"), "error": str(e)})

    def _lookup(self, data):
        attempt, video_id, quality, av1 = data
        key = (video_id, quality, av1)
        try:
            self._current()
            found = self._fresh(key)
            self.ahead.pop(key, None)
            result = found[1] if found else self._engine().lookup(video_id, quality, av1)
            self.post("looked_up", {"attempt": attempt, "video_id": video_id, "result": result,
                                    "ahead": bool(found)})
        except Exception as e:
            self.post("looked_up", {"attempt": attempt, "video_id": video_id, "error": str(e),
                                    "kind": getattr(e, "kind", "lookup")})

    def _ahead(self, key):
        try:
            self._current()
            for old in [k for k in self.ahead if not self._fresh(k)]:
                del self.ahead[old]
            if self._fresh(key):
                return
            self.ahead[key] = (self.clock(), self._engine().lookup(*key))
            self.log("looked %s up ahead of time" % key[0])
        except Exception as e:
            self.log("looking %s up ahead of time failed: %s" % (key[0], e))
