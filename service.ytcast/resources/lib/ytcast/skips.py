# Copyright 2026 Eugeniusz-Gienek
# Licensed under the MIT License, see LICENSE.txt
"""What isn't music in the music videos (talk before it, credits after it), for Kodi to leave out by itself.

Kodi does that with an edit list: a small text file next to the video, with its name and .edl at the end. Kinopilot
knows what to leave out (set by hand there, or from SponsorBlock) and hands it over; this writes the files. Kodi reads
them whenever a video starts, so it works with any remote and without this add-on or the phone. Lines of action 0 are
cuts: the video begins and ends with the music, and its time is the time without what's left out.

Every file begins with a comment of its own (Kodi passes over lines with ##) that says how old it is and where it's from.
So with several phones the newer one wins, and what isn't from here is never touched."""

import json
import os
import queue
import re
import threading
import time
import zlib

MARK = "## Kinopilot "
VIDEOS = (".mkv", ".mp4", ".webm", ".avi", ".mpg", ".mpeg", ".m4v", ".mov", ".ts", ".m2ts", ".mts", ".wmv", ".flv",
          ".ogv", ".vob", ".divx", ".3gp", ".asf", ".m2v")
# Kodi looks for edit lists on its own disks and in the local network only
NOT_HERE = ("plugin", "http", "https", "upnp", "pvr", "stack", "bluray", "dvd", "rtmp", "rtsp", "zip", "rar", "iso9660",
            "udf", "videodb", "musicdb", "special", "addons", "resource")
NEAR_BEGIN, NEAR_END = 1000, 2500  # ms: that near to the beginning or the end is the beginning or the end
BEYOND = 2000  # ms: the last cut ends there after the video's end; ending before it, Kodi stands still for seconds
LEAST_LEFT = 10000  # ms of music that have to be left
MOST = 100  # cuts in one video
BY_HAND = 2


def parse(text):
    """"0-14200 232000-260000" as [(0, 14200), (232000, 260000)], sorted and apart from each other; None if it isn't"""
    cuts = []
    for part in (text or "").split():
        m = re.match(r"^(\d{1,9})-(\d{1,9})$", part)
        if not m or int(m.group(1)) >= int(m.group(2)):
            return None
        cuts.append((int(m.group(1)), int(m.group(2))))
    cuts.sort()
    apart = []
    for a, b in cuts:
        if apart and a <= apart[-1][1]:
            apart[-1] = (apart[-1][0], max(b, apart[-1][1]))
        else:
            apart.append((a, b))
    return apart if len(apart) <= MOST else None


def words(cuts):
    return " ".join("%d-%d" % c for c in cuts)


def clean(asked):
    """One video as a phone tells it, or None when something about it can't be right"""
    try:
        r = {"length": int(asked.get("length") or 0), "found": asked.get("found") or "", "own": asked.get("own"),
             "video": asked.get("video") or None, "by": int(asked.get("by") or 0), "hand": int(asked.get("hand") or 0),
             "at": int(asked.get("at") or 0)}
    except (TypeError, ValueError):
        return None
    if r["video"] is not None and not re.match(r"^[A-Za-z0-9_-]{11}$", str(r["video"])):
        return None
    for key in ("found", "own"):
        if r[key] is None:
            continue
        cuts = parse(str(r[key]))
        if cuts is None:
            return None
        r[key] = words(cuts)
    return r


def effective(r):
    """What's left out: as set by hand, otherwise as found"""
    return r["own"] if r["own"] is not None else r["found"]


def knows(r):
    return r["own"] is not None or bool(r["found"]) or bool(r["video"]) or r["hand"] > 0


def newer(new, old):
    """Whether what the phone says replaces what's here. What somebody does by hand counts for more than what was found,
    whenever that was; and having found nothing is no reason to forget what somebody else has found"""
    if not knows(new):
        return False
    if not knows(old):
        return True
    if new["hand"] != old["hand"]:
        return new["hand"] > old["hand"]
    if new["video"] != old["video"]:
        if not new["found"] and old["found"]:
            return False
        if new["found"] and not old["found"]:
            return True
    return new["at"] > old["at"]


def same(a, b):
    return all(a[k] == b[k] for k in ("own", "found", "video"))


def body(r):
    """The lines for Kodi, "" when nothing is left out (or nothing would be left)"""
    cuts, length = parse(effective(r)) or [], r["length"]
    lines, left = [], length
    for i, (a, b) in enumerate(cuts):
        if i == 0 and a <= NEAR_BEGIN:
            a = 0
        left -= min(b, length) - a if length else 0
        if i == len(cuts) - 1 and length and b >= length - NEAR_END:
            b = length + BEYOND
        lines.append("%.3f\t%.3f\t0\n" % (a / 1000.0, b / 1000.0))
    return "".join(lines) if not length or left >= LEAST_LEFT else ""


def head(r, file, lines):
    about = {"at": r["at"], "hand": r["hand"], "by": r["by"], "length": r["length"],
             "sum": zlib.crc32(lines.encode("utf-8")) & 0xffffffff}
    if len(name_of(file).encode("utf-8")) < 600:  # Kodi takes 1024 at most for one line
        about["for"] = name_of(file)
    if r["video"]:
        about["video"] = r["video"]
    if r["own"] is not None:
        about["own"] = True
    return MARK + json.dumps(about, sort_keys=True, separators=(",", ":"), ensure_ascii=False) + "\n"


def name_of(file):
    return re.split(r"[/\\]", file)[-1]


def edl_of(file):
    return os.path.splitext(file)[0] + ".edl"


def from_lines(text, length):
    """Kodi's lines as cuts again, None when there's something in them that isn't ours"""
    cuts = []
    for line in text.splitlines():
        if not line.strip() or line.startswith("##"):
            continue
        m = re.match(r"^\s*(\d+(?:\.\d+)?)\s+(\d+(?:\.\d+)?)\s+0\s*$", line)
        if not m:
            return None
        a, b = (int(round(float(x) * 1000)) for x in m.groups())
        cuts.append("%d-%d" % (a, min(b, length) if length and b > length else b))
    return words(parse(" ".join(cuts)) or [])


class Skips(object):
    """In a thread of its own: a disk or a server that sleeps may take a while"""

    def __init__(self, store, vfs, say, log, clock=time.time):
        """store: what's known, by video; vfs: Kodi's xbmcvfs; say(name, value) tells remote apps"""
        self.store, self.vfs, self.say, self.log, self.clock = store, vfs, say, log, clock
        self.clips = dict(store.get("clips") or {})
        self.queue = queue.Queue()
        self.thread = None

    def start(self):
        self.tell()
        self.thread = threading.Thread(target=self.run, daemon=True)
        self.thread.start()

    def stop(self):
        self.queue.put(None)

    def ask(self, command, asked):
        self.queue.put((command, asked))

    def run(self):
        while True:
            job = self.queue.get()
            if job is None:
                return
            command, asked = job
            try:
                answer = self.clear() if command == "skips_clear" else self.sync(asked)
            except Exception as e:  # whatever it is, the casts go on and the phone gets to know
                self.log("edit lists: %s: %s" % (type(e).__name__, e))
                answer = {"error": str(e)}
            if asked.get("ask"):
                self.say("ytcast.skips.answer", dict(answer, ask=str(asked["ask"])))

    def tell(self):
        """ytcast.skips: how many videos have an edit list from here. Being there, it says that this can do it"""
        self.say("ytcast.skips", {"files": sum(1 for r in self.clips.values() if r.get("there"))})

    def keep(self):
        self.store.set("clips", {k: dict(v) for k, v in self.clips.items()})
        self.tell()

    # ---- The files

    def read(self, file):
        """(text, None) or (None, why not). Without one: ("", None)"""
        path = edl_of(file)
        if not self.vfs.exists(path):
            return "", None
        f = self.vfs.File(path)
        try:
            return f.read(), None
        except Exception as e:
            return None, str(e)
        finally:
            f.close()

    def there(self, file, text):
        """What the edit list says itself, None when it isn't from here"""
        if not text.startswith(MARK):
            return None
        first, _, lines = text.partition("\n")
        try:
            about = json.loads(first[len(MARK):])
            r = {k: int(about.get(k) or 0) for k in ("at", "hand", "by", "length")}
        except (ValueError, TypeError, AttributeError):
            return None
        other = about.get("for")
        if other and other != name_of(file) and self.vfs.exists(file[:len(file) - len(name_of(file))] + other):
            return None  # it belongs to the other video with that name
        cuts = from_lines(lines, r["length"])
        if cuts is None:
            return None
        r["video"] = about.get("video")
        r["own"] = cuts if about.get("own") else None
        r["found"] = "" if about.get("own") else cuts
        if zlib.crc32(lines.encode("utf-8")) & 0xffffffff != about.get("sum"):
            # Somebody has changed it by hand, here. That counts, too
            try:
                when = int(self.vfs.Stat(edl_of(file)).st_mtime()) * 1000
            except Exception:
                when = int(self.clock() * 1000)
            r.update(own=cuts, found="", hand=when, at=when)
        return r

    def write(self, file, r):
        """None when it's done, otherwise why not"""
        path, lines = edl_of(file), body(r)
        try:
            if not lines:
                if self.vfs.exists(path) and not self.vfs.delete(path):
                    return "delete"
                return None
            text = head(r, file, lines) + lines
            f = self.vfs.File(path, "w")
            try:
                f.write(text)
            finally:
                f.close()
            return None if self.read(file)[0] == text else "write"
        except Exception as e:
            self.log("can't write an edit list: %s" % e)
            return "write"

    # ---- What the phones ask for

    def sync(self, asked):
        """asked: "clips" [{"file", "own", "found", "video", "by", "hand", "at", "length"}], and "all" with the last ones
        of a whole library. Answers with how many edit lists were "written", "removed" or the "same"; with the videos that
        are newer "here", whose edit list is somebody else's ("theirs") or couldn't be written ("failed")"""
        answer = {"written": 0, "removed": 0, "same": 0, "here": [], "theirs": [], "failed": []}
        for one in asked.get("clips") or []:
            file = one.get("file") if isinstance(one, dict) else None
            new = clean(one) if file else None
            if new is not None:
                self.one(str(file), new, answer)
        if asked.get("all"):
            self.tidy(answer)
        self.keep()
        self.log("edit lists: %d written, %d removed, %d as they were, %d newer here, %d not ours, %d failed" % (
            answer["written"], answer["removed"], answer["same"], len(answer["here"]), len(answer["theirs"]),
            len(answer["failed"])), debug=len(asked.get("clips") or []) < 2)
        return answer

    def one(self, file, new, answer):
        scheme = file.split("://")[0].lower() if "://" in file else ""
        if scheme in NOT_HERE or os.path.splitext(file)[1].lower() not in VIDEOS:
            return
        text, problem = self.read(file)
        found = self.there(file, text) if text else None
        old = self.clips.get(file)
        # The file says it, too, and maybe better: another Kodi may have written it, or somebody by hand
        if found and (old is None or newer(found, old)) and not (old and effective(old) == effective(found)):
            if old and found["own"] is not None:
                found["found"] = old["found"]
            old = found
        old = old or found
        r = new
        if old is not None and not newer(new, old):
            r = {k: old.get(k) for k in ("own", "found", "video", "by", "hand", "at", "length")}
            if knows(r) and not same(r, new):
                answer["here"].append(dict(r, file=file))
        if not knows(r):
            return
        lines = body(r)
        if problem or (text and found is None):
            if not lines and not problem:
                return
            answer["failed" if problem else "theirs"].append(file)
            self.clips[file] = dict(r, there=False)
            return
        if text and text.partition("\n")[2] == lines and (found["own"] is None) == (r["own"] is None):
            answer["same"] += 1
            self.clips[file] = dict(r, there=True)
            return
        if not text and not lines:
            self.clips[file] = dict(r, there=False)
            return
        if not self.vfs.exists(file):  # not one of Kodi's videos (any more)
            return
        problem = self.write(file, r)
        if problem:
            answer["failed"].append(file)
        else:
            answer["written" if lines else "removed"] += 1
        self.clips[file] = dict(r, there=bool(lines) and not problem)

    def tidy(self, answer):
        """Edit lists whose video is gone. Not when its whole folder is: that one may only be unplugged"""
        for file in list(self.clips):
            folder = file[:len(file) - len(name_of(file))]
            if self.vfs.exists(file) or not self.vfs.exists(folder):
                continue
            text, _ = self.read(file)
            if text and self.there(file, text) is not None and self.vfs.delete(edl_of(file)):
                answer["removed"] += 1
            del self.clips[file]

    def clear(self):
        """All edit lists from here, gone again"""
        removed, failed = 0, []
        for file, r in list(self.clips.items()):
            text, problem = self.read(file)
            if problem or (text and self.there(file, text) is not None and not self.vfs.delete(edl_of(file))):
                failed.append(file)
                continue
            removed += 1 if text and self.there_was(text) else 0
            del self.clips[file]
        self.keep()
        self.log("edit lists: %d removed, %d couldn't be" % (removed, len(failed)))
        return {"removed": removed, "failed": failed}

    @staticmethod
    def there_was(text):
        return text.startswith(MARK)
