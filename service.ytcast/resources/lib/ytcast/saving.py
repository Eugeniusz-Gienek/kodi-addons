# Copyright 2026 Eugeniusz-Gienek
# Licensed under the MIT License, see LICENSE.txt
"""Saving casts into the library, one at a time, on a thread of its own (a save takes minutes): on this box with the
yt-dlp add-on's saver, or by handing the link to an mvget server, which does it there. The saves wait in a queue that
can be looked at (snapshot), reordered (move) and taken back (cancel). What happens goes to post("saving", data),
which hands it to Kodi's thread:

  {"state": "progress", "job", "step", "fraction"}   step: looking, video, audio, convert, repack, tagging, library,
                                                      sent, or mvget's own words (with "mvget": True)
  {"state": "done", "job", "result"}                 result: file, title, artists, sure, note, kept, in_library
  {"state": "failed", "job", "kind", "error"}        kind: python, ffmpeg, folder, space, lookup, download,
                                                      convert, tagging, mvget, other
  {"state": "cancelled", "job"}
  {"state": "queue", "job"}                          the waiting ones changed (one added, moved or taken off)

Plain Python, no Kodi.
"""

import base64
import json
import threading
import time
import urllib.error
import urllib.request

SURE = {"musicbrainz", "acoustid", "override"}
PROGRESS_EVERY = 1.0  # seconds between progress reports of the same step
DONE_KEPT = 10  # finished saves the snapshot still lists


class MvgetError(Exception):
    kind = "mvget"


class Cancelled(Exception):
    pass


def _cancelled(e):
    return isinstance(e, Cancelled) or type(e).__name__ == "Cancelled"


class Saving(object):
    """make_saver(): the yt-dlp add-on's Saver (raises when it can't be had). job: {"id", "video_id", "title", "how"
    ("box" or "mvget"), "library", "quality", "hevc", "av1", "mvget": {"url", "user", "password"}}"""

    def __init__(self, post, log, make_saver, opener=None, poll=5, clock=time.time):
        self.post = post
        self.log = log
        self.make_saver = make_saver
        self.urlopen = opener or (lambda request, timeout: urllib.request.urlopen(request, timeout=timeout))
        self.poll = poll
        self.clock = clock
        self.lock = threading.Condition()
        self.waiting = []
        self.current = None
        self.finished = []  # newest first
        self.cancel = threading.Event()  # the running save is given up
        self.stopping = False
        self.thread = None
        self.reported = (None, 0.0)

    def save(self, job):
        """Queues job; returns how many go before it (0: it starts now)"""
        with self.lock:
            ahead = len(self.waiting) + (1 if self.current else 0)
            job.setdefault("id", id(job))
            job["state"] = "waiting"
            self.waiting.append(job)
            self.stopping = False
            if self.thread is None or not self.thread.is_alive():
                self.thread = threading.Thread(target=self._run, name="ytcast-save", daemon=True)
                self.thread.start()
            self.lock.notify_all()
        if ahead:
            self.post("saving", {"state": "queue", "job": job})
        return ahead

    def busy(self):
        with self.lock:
            return bool(self.current) or bool(self.waiting)

    def find(self, video_id):
        """The save of that video that's running or waiting, or None"""
        with self.lock:
            for job in ([self.current] if self.current else []) + self.waiting:
                if job["video_id"] == video_id:
                    return job
        return None

    def cancel_job(self, job_id):
        """Takes a waiting save off the queue, or gives up the running one (mvget: one it hasn't started is taken
        off there too). Returns "waiting", "running" or None (no such save)."""
        with self.lock:
            if self.current is not None and self.current["id"] == job_id:
                self.current["cancelled"] = True
                self.cancel.set()
                return "running"
            job = next((j for j in self.waiting if j["id"] == job_id), None)
            if job is None:
                return None
            self.waiting.remove(job)
            self._finish(job, "cancelled")
        self.log("saving %s taken off the queue" % job["video_id"])
        self.post("saving", {"state": "cancelled", "job": job})
        return "waiting"

    def move(self, job_id, position):
        """Puts a waiting save at that place among the waiting ones (0: next); False if it isn't waiting"""
        with self.lock:
            job = next((j for j in self.waiting if j["id"] == job_id), None)
            if job is None:
                return False
            self.waiting.remove(job)
            self.waiting.insert(max(0, min(int(position), len(self.waiting))), job)
        self.post("saving", {"state": "queue", "job": job})
        return True

    def snapshot(self):
        """{"jobs": the running save first, then the waiting ones, "done": the last finished ones, newest first},
        copies of the jobs with what remotes may see"""
        with self.lock:
            jobs = ([self.current] if self.current else []) + list(self.waiting)
            return {"jobs": [self._shown(j) for j in jobs], "done": [self._shown(j) for j in self.finished]}

    @staticmethod
    def _shown(job):
        keys = ("id", "video_id", "title", "how", "state", "step", "fraction", "result", "kind", "error",
                "message", "at")
        return {k: job[k] for k in keys if k in job}

    def stop(self, timeout=None):
        """Gives up what's running and what waits; waits timeout seconds for it to end (None: doesn't wait)"""
        with self.lock:
            self.stopping = True
            self.waiting = []
            if self.current is not None:
                self.current["cancelled"] = True
            self.cancel.set()
            self.lock.notify_all()
        if timeout and self.thread:
            self.thread.join(timeout)

    def _finish(self, job, state, **more):
        """With the lock: job is over"""
        job.update(more, state=state, at=int(self.clock()))
        self.finished.insert(0, job)
        del self.finished[DONE_KEPT:]

    def _run(self):
        while True:
            with self.lock:
                while not self.waiting and not self.stopping:
                    self.lock.wait()
                if self.stopping:
                    return
                job = self.waiting.pop(0)
                job["state"] = "saving"
                self.current = job
                self.cancel.clear()
            self.reported = (None, 0.0)
            news = None
            try:
                if job.get("how") == "mvget":
                    result = self._mvget(job)
                else:
                    result = self._box(job)
                self.log("saved %s as %s" % (job["video_id"], result.get("file")))
                news = {"state": "done", "job": job, "result": result}
                with self.lock:
                    self._finish(job, "done", result=result)
            except Exception as e:
                if _cancelled(e) or job.get("cancelled"):
                    self.log("saving %s stopped" % job["video_id"])
                    news = {"state": "cancelled", "job": job}
                    with self.lock:
                        self._finish(job, "cancelled")
                else:
                    kind = getattr(e, "kind", "other")
                    self.log("saving %s failed (%s): %s" % (job["video_id"], kind, e))
                    news = {"state": "failed", "job": job, "kind": kind, "error": str(e)}
                    with self.lock:
                        self._finish(job, "failed", kind=kind, error=str(e))
            finally:
                with self.lock:
                    self.current = None
            if news:
                self.post("saving", news)

    def _progress(self, job, step, fraction=None, mvget=False):
        now = self.clock()
        last_step, last_time = self.reported
        if step == last_step and now - last_time < PROGRESS_EVERY:
            return
        self.reported = (step, now)
        job["step"], job["fraction"] = step, fraction
        self.post("saving", {"state": "progress", "job": job, "step": step, "fraction": fraction, "mvget": mvget})

    # --- on this box

    def _box(self, job):
        saver = self.make_saver()
        self.log("saving %s into %s (up to %sp%s)" % (job["video_id"], job["library"], job["quality"],
                                                    ", HEVC above 1080p" if job.get("hevc") else ""))
        return saver.save(job["video_id"], job["library"], max_height=job["quality"], hevc=job.get("hevc", True),
                          av1=job.get("av1", False),
                          status=lambda step, fraction=None: self._progress(job, step, fraction),
                          cancelled=self.cancel.is_set)

    # --- with mvget

    def _mvget(self, job):
        """mvget's API: POST /api/add, then GET /api/jobs until it's done (Basic auth, X-Mvget: 1)"""
        m = job.get("mvget") or {}
        base = (m.get("url") or "").strip().rstrip("/")
        if not base:
            raise MvgetError("no mvget address in the settings")
        if not base.startswith(("http://", "https://")):
            base = "http://" + base
        auth = base64.b64encode(("%s:%s" % (m.get("user") or "", m.get("password") or "")).encode()).decode()
        headers = {"Authorization": "Basic " + auth, "X-Mvget": "1", "Content-Type": "application/json"}
        link = "https://www.youtube.com/watch?v=" + job["video_id"]
        queued = (self._http(base + "/api/add", headers, {"url": link}).get("queued") or [None])[0]
        if not queued:
            raise MvgetError("mvget didn't queue it")
        self.log("sent %s to mvget at %s (job %s)" % (job["video_id"], base, queued))
        self._progress(job, "sent")
        found = None
        while True:
            if self.cancel.wait(self.poll):
                if found is None or found.get("status") == "queued":  # not started there: taken off there too
                    try:
                        self._http(base + "/api/remove", headers, {"id": queued})
                    except MvgetError as e:
                        self.log("mvget kept job %s: %s" % (queued, e))
                raise Cancelled()  # one mvget has started goes on there; only the watching stops
            found = next((j for j in self._http(base + "/api/jobs", headers).get("jobs") or []
                          if j.get("id") == queued), None)
            if found is None:
                raise MvgetError("mvget lost the job")
            if found.get("status") == "done":
                r = found.get("result") or {}
                return {"file": r.get("after") or "", "title": r.get("title") or "", "artists": r.get("artists") or [],
                        "status": r.get("status") or "", "sure": r.get("status") in SURE, "note": r.get("note") or "",
                        "kept": None, "mvget": True}
            if found.get("status") == "failed":
                raise MvgetError(found.get("error") or "failed")
            if found.get("status") == "running":
                p = found.get("progress")
                self._progress(job, found.get("step") or "", None if p is None else p / 100.0, mvget=True)

    def _http(self, url, headers, body=None):
        data = json.dumps(body).encode() if body is not None else None
        request = urllib.request.Request(url, data=data, headers=headers, method="POST" if data else "GET")
        try:
            with self.urlopen(request, 30) as response:
                return json.loads(response.read() or b"{}")
        except urllib.error.HTTPError as e:
            if e.code == 401:
                raise MvgetError("mvget says the user name or password is wrong")
            try:
                detail = json.loads(e.read()).get("error")
            except (ValueError, OSError, AttributeError):
                detail = None
            raise MvgetError(detail or "HTTP %d" % e.code)
        except (urllib.error.URLError, OSError, ValueError) as e:
            raise MvgetError("can't reach %s (%s)" % (url.split("/api/")[0], getattr(e, "reason", None) or e))
