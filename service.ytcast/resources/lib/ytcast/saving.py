# Copyright 2026 Eugeniusz-Gienek
# Licensed under the MIT License, see LICENSE.txt
"""Saving casts into the library, one at a time, on a thread of its own (a save takes minutes): on this box with the
yt-dlp add-on's saver, or by handing the link to an mvget server, which does it there. What happens goes to
post("saving", data), which hands it to Kodi's thread:

  {"state": "progress", "job", "step", "fraction"}   step: looking, video, audio, convert, repack, tagging, sent,
                                                      or mvget's own words (with "mvget": True)
  {"state": "done", "job", "result"}                 result: file, title, artists, sure, note, kept
  {"state": "failed", "job", "kind", "error"}        kind: python, ffmpeg, folder, space, lookup, download,
                                                      convert, tagging, mvget, other
  {"state": "cancelled", "job"}

Plain Python, no Kodi.
"""

import base64
import json
import queue
import threading
import time
import urllib.error
import urllib.request

SURE = {"musicbrainz", "acoustid", "override"}
PROGRESS_EVERY = 1.0  # seconds between progress reports of the same step


class MvgetError(Exception):
    kind = "mvget"


class Cancelled(Exception):
    pass


def _cancelled(e):
    return isinstance(e, Cancelled) or type(e).__name__ == "Cancelled"


class Saving(object):
    """make_saver(): the yt-dlp add-on's Saver (raises when it can't be had). job: {"video_id", "title", "how"
    ("box" or "mvget"), "library", "quality", "hevc", "av1", "mvget": {"url", "user", "password"}}"""

    def __init__(self, post, log, make_saver, opener=None, poll=5, clock=time.time):
        self.post = post
        self.log = log
        self.make_saver = make_saver
        self.urlopen = opener or (lambda request, timeout: urllib.request.urlopen(request, timeout=timeout))
        self.poll = poll
        self.clock = clock
        self.jobs = queue.Queue()
        self.current = None
        self.cancel = threading.Event()
        self.thread = None
        self.reported = (None, 0.0)

    def save(self, job):
        """Queues job; returns how many go before it (0: it starts now)"""
        ahead = self.jobs.qsize() + (1 if self.current else 0)
        if self.thread is None or not self.thread.is_alive():
            self.cancel.clear()
            self.thread = threading.Thread(target=self._run, name="ytcast-save", daemon=True)
            self.thread.start()
        self.jobs.put(job)
        return ahead

    def busy(self):
        return bool(self.current) or not self.jobs.empty()

    def stop(self, timeout=None):
        """Cancels what's running and what waits; waits timeout seconds for it to end (None: doesn't wait)"""
        self.cancel.set()
        while True:
            try:
                self.jobs.get_nowait()
            except queue.Empty:
                break
        self.jobs.put(None)
        if timeout and self.thread:
            self.thread.join(timeout)

    def _run(self):
        while True:
            job = self.jobs.get()
            if job is None:
                return
            self.current = job
            self.reported = (None, 0.0)
            try:
                if job.get("how") == "mvget":
                    result = self._mvget(job)
                else:
                    result = self._box(job)
                self.post("saving", {"state": "done", "job": job, "result": result})
                self.log("saved %s as %s" % (job["video_id"], result.get("file")))
            except Exception as e:
                if _cancelled(e) or self.cancel.is_set():
                    self.log("saving %s stopped" % job["video_id"])
                    self.post("saving", {"state": "cancelled", "job": job})
                else:
                    kind = getattr(e, "kind", "other")
                    self.log("saving %s failed (%s): %s" % (job["video_id"], kind, e))
                    self.post("saving", {"state": "failed", "job": job, "kind": kind, "error": str(e)})
            finally:
                self.current = None

    def _progress(self, job, step, fraction=None, mvget=False):
        now = self.clock()
        last_step, last_time = self.reported
        if step == last_step and now - last_time < PROGRESS_EVERY:
            return
        self.reported = (step, now)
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
        while True:
            if self.cancel.wait(self.poll):
                raise Cancelled()  # mvget goes on with it; only the watching stops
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
