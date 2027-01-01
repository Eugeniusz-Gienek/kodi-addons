# Copyright 2026 Eugeniusz-Gienek
# Licensed under the MIT License, see LICENSE.txt
"""What YouTube gives its Premium members, with one's own login: the better sound (about 256k instead of 128k), and
"1080p Premium", a 1080p picture with more bitrate, which some videos have that aren't there in anything larger

The login is a cookie file in this add-on's data folder, youtube-cookies.txt, put there by its owner (tools/
youtube_login.py in the repository does it in one go). It's as good as a password: only YouTube's cookies are kept in
it, only its owner may read it, and nothing of it gets into a log.

It's used for these alone. Looking videos up, searching and the usual picture go without it, so there's one question per
song, and one small download, or two. When YouTube wants to know who's there (a captcha), or the login has run out, it isn't used
any more until there's a new file: state() says so, for whoever can tell the user."""

import contextlib
import json
import os
import re
import tempfile
import time

from .saver import Cancelled

try:
    import fcntl
except ImportError:  # Windows
    fcntl = None

COOKIES, STATE = "youtube-cookies.txt", "youtube-login.json"
BETTER = 200  # kbit/s: what Premium's sound has at least
BETWEEN, PER_DAY = 180, 100  # many at once: seconds from one to the next, and how many in 24 hours
HAND_BETWEEN = 10  # one that somebody asked for: seconds since the one before
PICTURES = {"356", "616", "721"}  # 1080p Premium: VP9, VP9 in pieces, AV1
WITHOUT_ENOUGH = 8  # songs in a row without better sound, from an account that doesn't look like Premium
DAY = 24 * 3600

CHECK = re.compile(r"not a bot|captcha|unusual traffic|too many requests|HTTP Error 429|try again later|rate.?limit", re.I)
# yt-dlp couldn't solve YouTube's puzzle, so some formats, or all, weren't on its list
UNSOLVED = re.compile(r"(?:challenge|signature) solving failed|No supported JavaScript runtime", re.I)
GONE = re.compile(r"cookies are no longer valid|account has been|account is (?:suspended|disabled)", re.I)


class Trouble(Exception):
    """kind: "check" (YouTube wants to see that somebody's there), "expired" (the login isn't valid any more),
    "signedout" (there's no login in the file), "premium" (the account doesn't seem to have Premium)"""

    WORDS = {"check": "YouTube wants to check that you're not a robot",
             "expired": "the YouTube login has run out",
             "signedout": "there's no YouTube login in the cookie file",
             "premium": "this YouTube account doesn't get the better sound; it takes YouTube Premium"}

    def __init__(self, kind, detail=""):
        Exception.__init__(self, self.WORDS.get(kind, kind) + (" (%s)" % detail if detail else ""))
        self.kind = kind


class Incomplete(Exception):
    """Not everything this video has was on yt-dlp's list, so what's missing says nothing about it"""

    def __init__(self):
        Exception.__init__(self, "YouTube's answer was incomplete, yt-dlp couldn't solve its puzzle")


class Ears(object):
    """Listens to yt-dlp for what it only says in passing. Only warnings and errors get into the log"""

    def __init__(self, log):
        self.log, self.signed_in, self.premium, self.gone, self.unsolved = log, False, False, False, False

    def debug(self, message):
        self.signed_in = self.signed_in or "Found YouTube account cookies" in message
        self.premium = self.premium or "Detected YouTube Premium subscription" in message

    info = debug

    def warning(self, message):
        self.gone = self.gone or bool(GONE.search(message))
        self.unsolved = self.unsolved or bool(UNSOLVED.search(message))
        self.log("  yt-dlp (signed in): %s" % message.split("\n")[0][:200])

    error = warning


def youtubes_own(text):
    """(the cookies of YouTube alone, whether there's a login among them)"""
    lines, names = ["# Netscape HTTP Cookie File"], set()
    for line in text.splitlines():
        fields = (line[len("#HttpOnly_"):] if line.startswith("#HttpOnly_") else line).split("\t")
        if len(fields) != 7 or line.startswith("# "):
            continue
        if fields[0].lstrip(".") == "youtube.com" or fields[0].endswith(".youtube.com"):
            lines.append(line)
            names.add(fields[5])
    return "\n".join(lines) + "\n", "LOGIN_INFO" in names and bool({"SAPISID", "__Secure-1PAPISID", "__Secure-3PAPISID"} & names)


def write_private(path, text):
    """For its owner's eyes only, and never half written"""
    f, tmp = tempfile.mkstemp(prefix=".youtube-", dir=os.path.dirname(path))  # made with 0600
    with os.fdopen(f, "w", encoding="utf-8", newline="\n") as out:
        out.write(text)
    os.replace(tmp, path)


class Premium(object):
    def __init__(self, engine, data_dir, log=None, clock=time.time, sleep=time.sleep):
        self.engine, self.dir, self.log = engine, data_dir, log or (lambda message: None)
        self.clock, self.sleep = clock, sleep
        self.cookies, self.state_file = os.path.join(data_dir, COOKIES), os.path.join(data_dir, STATE)

    # --- how it is

    def _load(self):
        try:
            with open(self.state_file, encoding="utf-8") as f:
                state = json.load(f)
            return state if isinstance(state, dict) else {}
        except (OSError, ValueError):
            return {}

    def _save(self, **more):
        state = dict(self._load(), **more)
        write_private(self.state_file, json.dumps({k: v for k, v in state.items() if v is not None}))
        return state

    def _stamp(self):
        """Another file: another login"""
        st = os.stat(self.cookies)
        return [st.st_mtime_ns, st.st_size]

    def there(self):
        return os.path.isfile(self.cookies)

    def state(self):
        """{"there", "trouble": None or a Trouble's kind, "since", "last" (when it last worked), "today"}"""
        state, there = self._load(), self.there()
        trouble = state.get("trouble") if there and state.get("trouble_stamp") == self._stamp() else None
        return {"there": there, "trouble": trouble, "since": state.get("since") if trouble else None,
                "last": state.get("last"), "today": len(self._today(state))}

    def usable(self):
        state = self.state()
        return state["there"] and not state["trouble"]

    def retry(self):
        """Once more with the same login"""
        self._save(trouble=None, trouble_stamp=None, since=None, without=0)

    def forget(self):
        """The login away from this machine"""
        for path in (self.cookies, self.state_file):
            with contextlib.suppress(OSError):
                os.remove(path)

    def _trouble(self, kind, detail=""):
        self._save(trouble=kind, trouble_stamp=self._stamp(), since=int(self.clock()))
        self.log("  the YouTube login isn't used any more for now: %s" % Trouble(kind, detail))
        return Trouble(kind, detail)

    # --- not too often

    def _today(self, state):
        now = self.clock()
        return [t for t in state.get("used") or [] if now - DAY < t <= now + 60]

    def wait_needed(self, many=False):
        """Seconds until it may be used again; many: for one of a lot, which can wait"""
        used, now = self._today(self._load()), self.clock()
        if not used:
            return 0
        wait = max(used) + (BETWEEN if many else HAND_BETWEEN) - now
        if many and len(used) >= PER_DAY:
            wait = max(wait, sorted(used)[-PER_DAY] + DAY - now)
        return max(0, wait)

    # --- what it has

    @contextlib.contextmanager
    def _alone(self):
        """The receiver and a long run over the collection may both want it: one after the other"""
        if fcntl is None:
            yield
            return
        with open(os.path.join(self.dir, ".youtube-login.lock"), "a") as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            yield

    def sound(self, video_id, folder):
        """The file with the better sound of this video, or None when it has none; see fetch"""
        return self.fetch(video_id, folder)["sound"]

    def fetch(self, video_id, folder, better_than=None, av1=False, room=None, cancelled=None, progress=None):
        """{"sound", "picture"}: the files with the better ones, None for what it doesn't have. The picture only with
        better_than, the (width, height) there is without the login: a larger one beats 1080p Premium. room(bytes):
        whether there's enough for it. progress("audio" or "video", fraction). Raises Trouble, Incomplete, or what yt-dlp
        raises when it's only about this video. Who asks for many calls wait_needed first"""
        with self._alone():
            if not self.usable():
                raise Trouble(self.state()["trouble"] or "signedout")
            wait = self.wait_needed()
            if wait:
                self.sleep(wait)
            with open(self.cookies, encoding="utf-8", errors="replace") as f:
                text = f.read()
            own, signed_in = youtubes_own(text)
            if not signed_in:
                raise self._trouble("signedout")
            if own != text or os.stat(self.cookies).st_mode & 0o077 and os.name != "nt":
                write_private(self.cookies, own)  # nothing else than needed, and nobody else
            self._save(used=self._today(self._load()) + [int(self.clock())])
            f, copy = tempfile.mkstemp(prefix=".youtube-", dir=self.dir)
            try:
                with os.fdopen(f, "w", encoding="utf-8", newline="\n") as out:
                    out.write(own)
                return self._fetch(video_id, folder, copy, better_than, av1, room, cancelled, progress)
            finally:
                with contextlib.suppress(OSError):
                    os.remove(copy)

    def _fetch(self, video_id, folder, cookies, better_than, av1, room, cancelled, progress):
        ears, stop = Ears(self.log), Cancelled
        best, got = {"sound": None, "picture": None}, {"sound": None, "picture": None}

        def hook(d):
            if cancelled and cancelled():
                raise stop("cancelled")
            if progress and d.get("status") == "downloading":
                total = d.get("total_bytes") or d.get("total_bytes_estimate")
                part = "audio" if (d.get("info_dict") or {}).get("vcodec") in (None, "none") else "video"
                progress(part, min(1.0, float(d.get("downloaded_bytes") or 0) / total) if total else None)

        options = self.engine.options(
            cookiefile=cookies, logger=ears, verbose=True, format="ba/bv", retries=3, fragment_retries=5, overwrites=True,
            outtmpl={"default": os.path.join(folder, "premium-%(format_id)s.%(ext)s")}, progress_hooks=[hook],
            # What yt-dlp takes for no Premium account gets its formats nevertheless; the download shows if they're there
            extractor_args={"youtube": {"formats": ["missing_pot"]}})
        try:
            with self.engine.using_ytdlp() as module:
                stop = getattr(getattr(module, "utils", None), "DownloadCancelled", Cancelled)
                with module.YoutubeDL(options) as ydl:
                    # From YouTube Music: only there it's offered
                    info = ydl.extract_info("https://music.youtube.com/watch?v=" + video_id, download=False, process=False)
                    formats = info.get("formats") or []
                    best["sound"] = self._best_sound(formats)
                    picture = self._best_picture(formats, better_than, av1) if better_than else None
                    if picture and (room is None or room(self._size(picture, info.get("duration")))):
                        best["picture"] = picture
                    for what in ("sound", "picture"):
                        if not best[what]:
                            continue
                        try:
                            ydl.process_ie_result(dict(info, formats=[dict(best[what])]), download=True)
                            got[what] = self._file(folder, best[what])
                        except Exception as e:  # without the picture, there's still the sound
                            if what == "sound" or CHECK.search(str(e)) or cancelled and cancelled():
                                raise
                            self.log("  the better picture didn't come: %s" % str(e).split("\n")[0][:200])
        except Exception as e:
            if cancelled and cancelled():
                raise Cancelled()
            message = str(e).replace("ERROR: ", "").split("\n")[0][:200]
            if CHECK.search(message):
                raise self._trouble("check")
            if ears.gone or GONE.search(message):
                raise self._trouble("expired")
            raise
        if ears.gone or not ears.signed_in:
            raise self._trouble("expired")
        with open(cookies, encoding="utf-8", errors="replace") as f:
            own, signed_in = youtubes_own(f.read())
        if signed_in:
            write_private(self.cookies, own)  # YouTube renews them now and then
        for what, chosen in best.items():
            if chosen and got[what]:
                self.log("  %s: %s %dk, from YouTube Premium (format %s)" % (
                    "sound" if what == "sound" else "video", chosen.get("acodec" if what == "sound" else "vcodec"),
                    round(self._rate(chosen)), chosen.get("format_id")))
        if any(got.values()):
            self._save(last=int(self.clock()), without=0)
        elif not any(best.values()):
            if ears.unsolved:
                raise Incomplete()
            without = 0 if ears.premium else int(self._load().get("without") or 0) + 1
            self._save(without=without)
            if without >= WITHOUT_ENOUGH:
                raise self._trouble("premium")
        else:
            raise RuntimeError("nothing came")
        return got

    @staticmethod
    def _file(folder, chosen):
        start = "premium-%s." % chosen.get("format_id")
        name = next((n for n in sorted(os.listdir(folder)) if n.startswith(start) and not n.endswith((".part", ".ytdl"))), None)
        return os.path.join(folder, name) if name else None

    @staticmethod
    def _size(f, duration):
        return f.get("filesize") or f.get("filesize_approx") or (f.get("tbr") or 0) * (duration or 0) * 125

    @staticmethod
    def _rate(f):
        return f.get("abr") or f.get("tbr") or 0

    def _best_sound(self, formats):
        """In stereo, in the original language, not the one with evened out loudness"""
        fitting = [f for f in formats if f.get("vcodec") in (None, "none") and f.get("acodec") not in (None, "none")
                   and f.get("url") and (f.get("audio_channels") or 2) <= 2 and "drc" not in str(f.get("format_id"))
                   and self._rate(f) >= BETTER]
        return max(fitting, key=lambda f: (f.get("language_preference") or -1, str(f.get("acodec")).startswith("opus"),
                                           self._rate(f)), default=None)

    def _best_picture(self, formats, better_than, av1):
        """1080p Premium, where there's nothing larger without the login. AV1 only for boxes that play it"""
        width, height = better_than
        fitting = [f for f in formats if f.get("vcodec") not in (None, "none") and f.get("acodec") in (None, "none") and f.get("url")
                   and (str(f.get("format_id")) in PICTURES or "premium" in str(f.get("format_note")).lower())
                   and (f.get("width") or 0) >= width and (f.get("height") or 0) >= height
                   and (av1 or not str(f["vcodec"]).startswith("av01"))]
        return max(fitting, key=lambda f: (not str(f["vcodec"]).startswith("av01"), f.get("protocol") == "https", self._rate(f)),
                   default=None)
