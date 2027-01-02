# Copyright 2026 Eugeniusz-Gienek
# Licensed under the MIT License, see LICENSE.txt
"""The videos of a collection on YouTube: their links, and more sound for those that have very little

  python3 -m ytcast_ytdlp.sound FOLDER                      only looks
  python3 -m ytcast_ytdlp.sound FOLDER --apply --links      finds the videos on YouTube and stores their links
  python3 -m ytcast_ytdlp.sound FOLDER --apply              gives those with very little sound YouTube's best one
  python3 -m ytcast_ytdlp.sound FOLDER --apply --premium    gives all with YouTube's usual sound the better one of
                                                            YouTube Premium, with your login (see premium.py)
  python3 -m ytcast_ytdlp.sound FOLDER --check              listens through those: is a word bleeped or changed now?
  python3 -m ytcast_ytdlp.sound FOLDER --ends               does their sound go on after the end of the video?
  python3 -m ytcast_ytdlp.sound FOLDER --undo               the old sound back

(in the folder "lib" of this add-on; on LibreELEC /storage/.kodi/addons/script.module.ytcast.ytdlp/lib)

The video on YouTube comes from the file's own tags (videos saved by YouTube Cast Receiver have its address), or from a
search by artist and title. Names prove nothing, so the two sounds are compared in several places: only the same
recording, in step from beginning to end, counts, and no word may be bleeped, muted or changed in it. The links go into the .nfo and Kodi's library, as the clip's unique id
of the type "youtube".

Very little sound is stereo AAC or Opus below 90k, which some apps save. YouTube's has to have a good deal more to be
taken; the picture isn't touched, and the old sound stays in .originals/sound inside the folder. Its AAC of about 128k
isn't replaced by its Opus of about as much: that has more highs, but long pure tones can sound worse in it.

With --premium the account is asked for one song every few minutes and at most a hundred a day, and only for the sound;
searching goes without it, except for age-restricted videos. When YouTube wants to check who's there, it stops and says so. Without a connection it waits,
and goes on by itself once that's back. It goes on when the terminal is closed, and started again, where it stopped."""

import argparse
import array
import contextlib
import hashlib
import http.client
import json
import math
import operator
import os
import platform
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unicodedata
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET

from . import premium, saver
from .engine import Engine, EngineError

ADDON = "script.module.ytcast.ytdlp"
OLD_SOUNDS = os.path.join(".originals", "sound")
LITTLE = 90  # kbit/s: below that, better sound is looked for
MORE = 1.4  # times as much it has to be
USUAL = {"aac": 140, "opus": 200}  # kbit/s: YouTube's usual sound is below that, and Premium's is better
PLACES = (0.03, 0.25, 0.5, 0.75, 0.96)  # where the sounds are compared, of the whole
AT_MOST = 1.0  # seconds one may start before the other
ALIKE, ALIKE_MOSTLY = 0.88, 0.95  # how alike they have to be: in every place, and in the middle of them
IN_STEP = 0.030  # seconds nobody notices
# The whole song, in slices: how far two of them in a row may be from alike (0: the same), and how many times the song's
# usual distance. AAC and Opus of the same recording stay within 0.02; a muted, bleeped or other word is at 0.1 to 1, also
# when the voice is well below the guitars. Only where voices are (Hz): the lows hide them, and cymbals and distortion seem
# different when two copies lie between each other's samples
SLICE, ELSE_AT, ELSE_TIMES, VOICES = 0.2, 0.08, 6, (200, 2800)
QUIET = 10  # times quieter than the song usually is: such a place, like a soft beginning, says little
LONGER = 0.5  # seconds a new sound may go on after the video's end; more than that is cut off
SAME_TIME = 0.0021  # seconds a picture may move by: Matroska's rounding
PAUSE = 6  # seconds between videos, so YouTube doesn't mind
VIDEO_ID = re.compile(r"(?:youtube\.com/(?:watch\?(?:.*&)?v=|shorts/|embed/|live/)|youtu\.be/)([\w-]{11})")
ID_IN_NFO = re.compile(r'<uniqueid\b[^>]*\btype="youtube"[^>]*>\s*([\w-]{11})\s*</uniqueid>')
ID_IN_NAME = re.compile(r"\[([\w-]{11})\]$")
# Somebody's own version with more frames, perhaps of the very clip in the collection: its sound is a copy of a copy, and YouTube
# converted it once more, so it only looks like a better one
REMADE = re.compile(r"\b\d{2,3}\s?fps\b|interpolat", re.I)
PAGES = r"Unable to (?:connect|download (?:API|web)\s?page)"
OFFLINE = re.compile(r"urlopen error|timed out|name resolution|name or service not known|no address associated|no route to host|"
                     r"connection (?:refused|reset|aborted)|unreachable|remote end closed|TransportError|HTTP Error 5\d\d|" + PAGES,
                     re.I)
REFUSED = re.compile(r"HTTP Error 4\d\d", re.I)  # it answers, but not with what was asked for
AGE = re.compile(r"confirm your age|age.restricted|inappropriate for some users", re.I)
# What YouTube says about a video that it won't give later, either
GONE = re.compile(r"unavailable|not available|private|removed|terminated|blocked|copyright|members.only|premieres in|"
                  r"live event", re.I)
ASK_FOR_AGE = 2  # age-restricted videos looked at with the login to find one that fits
HELLO = "https://www.youtube.com/generate_204"  # an empty answer, to see whether YouTube can be reached
LOOK_AGAIN = 60  # seconds between looks whether the connection is back
STILL_GONE = 3600  # seconds after which it says once more that it's waiting
ENOUGH = 3  # videos in a row that YouTube didn't give, though it answers
BREAK = 1800  # seconds it takes then
LONG_BREAK = 6 * 3600  # and when that's because yt-dlp can't solve YouTube's puzzle: a newer one can, usually within days
BUSY = re.compile(r"not a bot|try again later|too many requests|HTTP Error 429|rate.?limit", re.I)


class Problem(Exception):
    """Why this video keeps its sound"""


class Stop(Exception):
    """Why it makes no sense to go on now"""


class NoConnection(Exception):
    """It didn't come through: nothing about this video, which is tried again"""


class Restricted(Problem):
    """It's age-restricted: YouTube shows it only to somebody who's signed in"""


class Incomplete(NoConnection):
    """YouTube's answer wasn't all there is (see premium.Incomplete): nothing about this video, either"""


class Ear(object):
    """yt-dlp's log, listened to for what makes an answer incomplete"""

    def __init__(self, logger):
        self.logger, self.unsolved = logger, False

    def warning(self, message):
        self.unsolved = self.unsolved or bool(premium.UNSOLVED.search(message))
        if self.logger:
            self.logger.warning(message)

    def error(self, message):
        if self.logger:
            self.logger.error(message)

    def debug(self, message):
        pass

    info = debug


def what_youtube_said(e):
    """What yt-dlp raised, as the Problem or NoConnection it is"""
    if isinstance(e, premium.Incomplete):
        return Incomplete("YouTube: %s" % e)
    message = str(e).replace("ERROR: ", "").split("\n")[0]
    if AGE.search(message):
        return Restricted("YouTube: %s" % message[:200])
    gone = OFFLINE.search(message) and not REFUSED.search(message)
    return (NoConnection if gone else Problem)("YouTube: %s" % message[:200])


# ------------------------------------------------------------- the sound --

class Sounds(object):
    """What ffmpeg says about the sound of files"""

    def __init__(self, ffmpeg, ffprobe):
        self.ffmpeg, self.ffprobe = ffmpeg, ffprobe

    def probe(self, path):
        return saver.ffprobe(self.ffprobe, path)

    def about(self, path):
        """{codec, channels, rate (kbit/s), duration, start (s), tags, language, title, tracks}"""
        info = self.probe(path)
        tracks = [s for s in info.get("streams", []) if s.get("codec_type") == "audio"]
        about = {"tracks": len(tracks), "duration": saver._f((info.get("format") or {}).get("duration")) or 0,
                 "start": saver._f((info.get("format") or {}).get("start_time")) or 0,
                 "tags": {k.lower(): v for k, v in ((info.get("format") or {}).get("tags") or {}).items()},
                 "pictures": sum(1 for s in info.get("streams", []) if s.get("codec_type") == "video")}
        if tracks:
            own = {k.lower(): v for k, v in (tracks[0].get("tags") or {}).items()}
            about.update(codec=tracks[0].get("codec_name") or "?", channels=tracks[0].get("channels") or 0,
                         language=own.get("language") or "", title=own.get("title") or "",
                         rate=self._rate(path, about["duration"]))
        return about

    def _rate(self, path, duration):
        """Matroska doesn't say, so the packets of a minute in the middle are counted"""
        start = max(0.0, duration / 2 - 30)
        r = subprocess.run([self.ffprobe, "-v", "error", "-select_streams", "a:0", "-read_intervals",
                            "%.1f%%+60" % start, "-show_entries", "packet=size,pts_time", "-of", "csv=p=0", path],
                           capture_output=True, text=True, errors="replace", timeout=300)
        sizes, times = 0, []
        for line in r.stdout.splitlines():
            parts = [p for p in line.split(",") if p]
            try:
                at, size = float(parts[0]), int(parts[1])
            except (IndexError, ValueError):
                continue
            times.append(at)
            sizes += size
        length = max(times) - min(times) if len(times) > 1 else 0
        return sizes * 8 / 1000.0 / length if length else 0

    def pcm(self, path, start, seconds, rate, only=None):
        """The samples from start on, in mono; silence where there's no sound yet, so they count from start. only:
        (from, to), the tones in between"""
        band = ",highpass=f=%d,lowpass=f=%d,lowpass=f=%d" % (only[0], only[1], only[1]) if only else ""
        # -ss goes to a keyframe of the picture, also for 0, and in a video that was cut somewhere the first one is later
        r = subprocess.run([self.ffmpeg, "-hide_banner", "-nostdin", "-v", "error"] + (["-ss", "%.3f" % start] if start > 0 else []) +
                           ["-t", "%.3f" % seconds, "-i", path, "-filter_complex",
                            "[0:a:0]aresample=%d:async=1:first_pts=0%s[o]" % (rate, band),
                            "-map", "[o]", "-ac", "1", "-ar", str(rate),
                            "-f", "s16le", "-"], capture_output=True, timeout=300)
        if r.returncode != 0:
            raise Problem("ffmpeg can't read the sound: %s" % r.stderr.decode("utf-8", "replace").strip()[-200:])
        samples = array.array("h")
        samples.frombytes(r.stdout[:len(r.stdout) // 2 * 2])
        return samples

    @staticmethod
    def ends(info):
        """When it's over, on the file's own clock, by what ffprobe says: {"file": seconds, "video": seconds, "audio": seconds},
        those that are known. Matroska counts from 0, also when nothing is there until later"""
        about = info.get("format") or {}
        end = saver._f(about.get("duration"))
        if end and "matroska" not in (about.get("format_name") or ""):
            end += saver._f(about.get("start_time")) or 0
        ends = {"file": end} if end else {}
        for stream in info.get("streams", []):
            tags = {k.upper(): v for k, v in (stream.get("tags") or {}).items()}
            said = re.match(r"(\d+):(\d+):(\d+(?:\.\d+)?)$", (tags.get("DURATION") or "").strip())
            if said:
                ends.setdefault(stream.get("codec_type"), int(said[1]) * 3600 + int(said[2]) * 60 + float(said[3]))
        return ends

    def compare(self, one, other, duration):
        """Whether other is the same recording as one, from beginning to end.
        Returns (how alike, by how many seconds other has to come later), or raises Problem"""
        starts, curves, loud = [], [], []
        for place in PLACES:
            start = min(max(place * duration, AT_MOST + 0.1), duration - AT_MOST - 4.2)
            if start < AT_MOST:
                raise Problem("too short to compare")
            a = self.pcm(one, start, 4, 1000)
            if len(a) < 3500 or loudness(a) < 30:
                continue  # a quiet place says nothing
            curves.append(fits(a, self.pcm(other, start - AT_MOST, 4 + 2 * AT_MOST, 1000)))
            starts.append(start)
            loud.append(loudness(a))
        if len(starts) < 3:
            raise Problem("too quiet to compare")
        # The one place that fits all of them best: music repeats itself, so a single one may fit a beat later as well
        together = [sum(c) for c in zip(*curves)]
        at = max(range(len(together)), key=together.__getitem__) if together else 0
        found, skipped, quiet = [], 0, sorted(loud)[len(loud) // 2] / QUIET
        for start, level in zip(starts, loud):
            # Found by the lows; how alike they are is judged with the voices, too
            a = self.pcm(one, start, 4, 6000)
            b = self.pcm(other, start - AT_MOST, 4 + 2 * AT_MOST, 6000)
            around, first = int(IN_STEP * 6000), at * 6
            low = max(0, first - around)
            curve = fits(a, b, low, first + around)
            alike, place = max(curve) if curve else 0, 0
            if curve:
                place = low + curve.index(alike)
                # Matroska rounds to whole milliseconds, so the two may lie between each other's samples, which makes the same
                # sound look different: once more, finer, right there
                a = self.pcm(one, start, 4, 12000, (20, VOICES[1]))
                b = self.pcm(other, start - AT_MOST, 4 + 2 * AT_MOST, 12000, (20, VOICES[1]))
                alike = max(alike, peak(fits(a, b, max(0, place * 2 - 3), place * 2 + 3))[0])
            if alike < ALIKE:
                if level < quiet and len(starts) - skipped > 3:
                    skipped += 1
                    continue
                cut = all(max(c or [0]) > 0.8 for c in curves)
                raise Problem("the same recording, but not in step (cut differently)" if cut else "not the same recording")
            found.append((alike, AT_MOST - place / 6000.0))
        alike = sorted(a for a, _ in found)[len(found) // 2]
        if alike < ALIKE_MOSTLY:
            raise Problem("not the same recording")
        return alike, sorted(s for _, s in found)[len(found) // 2]

    def differs(self, one, other, duration, later):
        """Where other isn't the same as one (seconds), or None: a version with a word bleeped, muted or sung differently is
        the same recording nearly everywhere. later: what compare found"""
        rate = 12000
        a, b = (self.pcm(p, 0, duration + 5, rate, VOICES) for p in (one, other))
        size, step, lag = int(SLICE * rate), int(SLICE * rate) // 2, -int(round(later * rate))
        square = lambda x: sum(map(operator.mul, x, x))

        def far(at, x, own, lags):
            """(how far from alike the slice is at best, at which of these lags)"""
            alike = []
            for k in lags:
                together = 0
                if 0 <= at + k and at + k + size <= len(b):
                    y = b[at + k:at + k + size]
                    together = own * square(y)
                alike.append(sum(map(operator.mul, x, y)) / math.sqrt(together) if together > 0 else 0.0)
            best, i = peak(alike)
            return 1 - best, lags[i]

        slices, far_looks = [], 200  # so that two that don't fit at all don't take forever
        for at in range(0, len(a) - size + 1, step):
            if at + lag < 0 or at + lag + size > len(b):
                continue  # only one of them has something there
            x = a[at:at + size]
            own = square(x)
            distance = 0.0
            if own > 0:
                distance, fits_at = far(at, x, own, range(lag - 2, lag + 3))
                if distance > ELSE_AT / 2 and far_looks:  # perhaps it's only a little out of step there
                    far_looks -= 1
                    around = int(IN_STEP * rate)
                    distance, fits_at = min((distance, fits_at), far(at, x, own, range(lag - around, lag + around + 1)))
                if distance < ELSE_AT / 2:
                    lag = fits_at  # two copies may drift apart slowly
            slices.append((at / float(rate), math.sqrt(own / size), distance))
        if not slices:
            return None
        middle = lambda values: sorted(values)[len(values) // 2]
        loud = middle([l for _, l, _ in slices]) / QUIET
        heard = [d for _, l, d in slices if l > loud]
        allowed = max(ELSE_AT, ELSE_TIMES * middle(heard)) if heard else 1
        for (at, l1, d1), (_, l2, d2) in zip(slices, slices[1:]):
            if min(l1, l2) > loud and min(d1, d2) > allowed:
                return at + SLICE / 2  # where both of them are
        return None

    def same(self, one, other, duration):
        """compare, and the whole song, too"""
        alike, later = self.compare(one, other, duration)
        at = self.differs(one, other, duration, later)
        if at is not None:
            raise Problem("not the same recording everywhere, it's different at %d:%02d (a bleeped or changed word?)" % divmod(int(round(at)), 60))
        return alike, later

    def picture(self, path):
        """The time and size of every packet of the picture, subtitles and attachments aside"""
        r = subprocess.run([self.ffprobe, "-v", "error", "-select_streams", "v:0", "-show_entries",
                            "packet=pts_time,size", "-of", "csv=p=0", path], capture_output=True, timeout=600)
        if r.returncode != 0 or not r.stdout:
            raise Problem("ffprobe can't read the picture")
        return r.stdout.decode("ascii", "replace").split()

    def picture_changed(self, before, after):
        """Where the picture of these two files isn't the same, or None. Matroska's times are whole milliseconds, and
        ffmpeg moves one by that when two are the same: nobody sees that, and it's still the same picture"""
        a, b = self.picture(before), self.picture(after)
        if len(a) != len(b):
            return "%d frames instead of %d" % (len(b), len(a))
        for i, (x, y) in enumerate(zip(a, b)):
            if x != y:
                (x_time, x_size), (y_time, y_size) = x.split(",")[:2], y.split(",")[:2]
                x_time, y_time = saver._f(x_time), saver._f(y_time)
                if x_size != y_size or None in (x_time, y_time) or abs(x_time - y_time) > SAME_TIME:
                    return "frame %d: %s instead of %s" % (i + 1, y, x)
        return None

    def run(self, args):
        r = subprocess.run([self.ffmpeg, "-hide_banner", "-nostdin", "-y", "-v", "error"] + args,
                           capture_output=True, text=True, errors="replace")
        if r.returncode != 0:
            raise Problem("ffmpeg: %s" % r.stderr.strip()[-300:])

    def replace(self, video, sound, out, later, about, tags=None, early=False, until=None):
        """video with this sound instead of its own, everything else as it is. later: seconds the sound is moved by. early:
        see Better._make. until: when the sound has to end, otherwise with the video"""
        # A video whose end was cut off is shorter than YouTube's: its sound would go on without a picture
        whole = self.probe(sound)
        until, end, limit = until or self.ends(self.probe(video)).get("file"), self.ends(whole).get("file"), []
        if until and end and end + later > until + LONGER:
            # ffmpeg counts this from where the file starts, and after it was moved
            limit = ["-t", "%.6f" % max(0.1, until - (saver._f((whole.get("format") or {}).get("start_time")) or 0))]
        # copyts: every packet keeps its time. Otherwise ffmpeg lets each file start at 0, and the picture moves when it
        # isn't the first thing in there. Sound from before the start is left out, for the same reason. copyinkf: also what
        # comes before the first keyframe, in videos that were cut somewhere
        args = ["-copyts", "-i", video, "-itsoffset", "%.6f" % later] + limit + ["-i", sound, "-map", "0:v", "-map", "1:a:0",
                "-copyinkf:v", "-map", "0:s?", "-map", "0:t?", "-c", "copy", "-copypriorss:a", "0", "-map_metadata", "0",
                "-map_chapters", "0"]
        for key in ("language", "title"):
            args += ["-metadata:s:a:0", "%s=%s" % (key, about.get(key) or "")]
        for key, value in (tags or {}).items():
            args += ["-metadata", "%s=%s" % (key, value)]
        if early:
            args += ["-bsf:v", "setts=pts=PTS:dts=DTS-1/TB"]
        self.run(args + ["-disposition:a:0", "default", "-max_muxing_queue_size", "4096", "-f",
                         "webm" if video.lower().endswith(".webm") else "matroska", out])


def loudness(samples):
    return math.sqrt(sum(map(operator.mul, samples, samples)) / float(len(samples)))


def fits(a, b, first=0, last=None):
    """How alike a and the part of b from there on are (0..1), for every place in b from first to last"""
    n, found = len(a), []
    own = float(sum(map(operator.mul, a, a)))
    last = len(b) - n if last is None else min(last, len(b) - n)
    if last < first:
        return found
    energy = sum(map(operator.mul, b[first:first + n], b[first:first + n]))
    for at in range(first, last + 1):
        together = own * energy
        found.append(max(0.0, sum(map(operator.mul, a, b[at:at + n])) / math.sqrt(together)) if together > 0 else 0.0)
        if at < last:
            energy += b[at + n] * b[at + n] - b[at] * b[at]
    return found


def peak(alike):
    """(the best of these, its index); it may be between two of them, as the best place may be between two samples"""
    if not alike:
        return 0, 0
    i = max(range(len(alike)), key=alike.__getitem__)
    best = alike[i]
    if 0 < i < len(alike) - 1:
        left, right = alike[i - 1], alike[i + 1]
        bend = 2 * best - left - right
        if bend > 0:
            best = min(1.0, best + (left - right) ** 2 / (8 * bend))
    return best, i


def poor(about):
    """Whether better sound is worth looking for"""
    return bool(about["tracks"] == 1 and 0 < about["channels"] <= 2 and about["codec"] in ("aac", "opus")
                and 0 < about["rate"] < LITTLE)


def usual(about):
    """Whether it's YouTube's usual sound, or less, as far as that can be seen"""
    return bool(about["tracks"] == 1 and 0 < about["channels"] <= 2 and 0 < about["rate"] < USUAL.get(about["codec"], 0))


def sound_name(codec, rate):
    names = {"aac": "AAC", "opus": "Opus", "ac3": "AC-3", "eac3": "E-AC-3", "dts": "DTS", "flac": "FLAC", "mp3": "MP3",
             "vorbis": "Vorbis"}
    return "%s %dk" % (names.get(codec, codec), round(rate)) if rate else names.get(codec, codec)


# --------------------------------------------------------------- YouTube --

def names_of(path, tags):
    """What to search for, the most telling first"""
    found = []
    stem = os.path.splitext(os.path.basename(path))[0]
    try:
        raw = open(os.path.splitext(path)[0] + ".nfo", encoding="utf-8", errors="replace").read()
        root = ET.fromstring(raw[raw.index("<"):])
        artist, title = root.findtext("artist") or "", root.findtext("title") or ""
        if title.strip():
            found.append("%s %s" % (artist.strip(), title.strip()))
        other = re.search(r'"alt_title": ("(?:[^"\\]|\\.)*")', raw)
        if other:
            found.append("%s %s" % (artist.strip(), json.loads(other.group(1))))
    except (OSError, ValueError, ET.ParseError):
        pass
    found.append(ID_IN_NAME.sub("", stem).strip())
    if tags.get("title"):
        found.append("%s %s" % (tags.get("artist") or "", tags["title"]))
    seen, wanted = set(), []
    for name in found:
        name = re.sub(r"\s+", " ", re.sub(r"[-_/|()\[\]]+", " ", name)).strip()
        if name and name.lower() not in seen:
            seen.add(name.lower())
            wanted.append(name)
    return wanted


def artists_of(path, tags):
    """Whose video it is, as far as the file and its .nfo say; for a cover that's who plays it, not who wrote it"""
    found = [tags.get("artist") or ""]
    try:
        raw = open(os.path.splitext(path)[0] + ".nfo", encoding="utf-8", errors="replace").read()
        found += [a.text or "" for a in ET.fromstring(raw[raw.index("<"):]).findall("artist")]
    except (OSError, ValueError, ET.ParseError):
        pass
    stem = os.path.splitext(os.path.basename(path))[0]
    if " - " in stem:
        found.append(stem.split(" - ")[0])
    return {plain(a) for a in found if len(plain(a)) > 1}


def plain(name):
    """Only its letters and digits, without accents: BAND, Band and Bänd are the same"""
    return "".join(c for c in unicodedata.normalize("NFKD", name).casefold() if c.isalnum())


def tagged_id(tags):
    """The video on YouTube a file's tags name, or None"""
    found = VIDEO_ID.search(" ".join(str(tags.get(k) or "") for k in ("purl", "comment", "url")))
    return found.group(1) if found else None


def nfo_id(path):
    """The one its .nfo names, or None"""
    try:
        with open(os.path.splitext(path)[0] + ".nfo", encoding="utf-8", errors="replace") as f:
            found = ID_IN_NFO.search(f.read())
        return found.group(1) if found else None
    except OSError:
        return None


def write_nfo_id(path, video_id):
    """Puts it into the .nfo, where mvtag writes it, too, and leaves the rest as it is. True when that changed it; a
    video without one doesn't get one"""
    nfo = os.path.splitext(path)[0] + ".nfo"
    line = '<uniqueid type="youtube" default="true">%s</uniqueid>' % video_id
    try:
        with open(nfo, encoding="utf-8", newline="") as f:
            text = f.read()
    except (OSError, UnicodeDecodeError):
        return False
    if "</musicvideo>" not in text or (ID_IN_NFO.search(text) or [None, None])[1] == video_id:
        return False
    if ID_IN_NFO.search(text):
        new = ID_IN_NFO.sub(line, text, count=1)
    else:
        if "<uniqueid" in text:
            line = line.replace(' default="true"', "")
        at = re.search(r"[ \t]*<!--\s*mvtag\s|[ \t]*</musicvideo>", text).start()
        new = text[:at] + "  " + line + ("\r\n" if "\r\n" in text else "\n") + text[at:]
    tmp = os.path.join(os.path.dirname(nfo), ".%s.ytcast-part" % os.path.basename(nfo))
    with open(tmp, "w", encoding="utf-8", newline="") as f:
        f.write(new)
    shutil.copymode(nfo, tmp)
    os.replace(tmp, nfo)
    return True


class YouTube(object):
    def __init__(self, engine, ffmpeg):
        self.engine, self.ffmpeg = engine, ffmpeg
        self.unsolved = False  # whether the last sound() may not be its best one

    def _ask(self, options, what, download=False, info=None):
        ear = Ear(None)
        try:
            with self.engine.using_ytdlp() as module:
                options = self.engine.options(retries=5, ffmpeg_location=os.path.dirname(self.ffmpeg), **options)
                ear.logger = options.get("logger")
                with module.YoutubeDL(dict(options, logger=ear)) as ydl:
                    if info is not None:
                        return ydl.process_ie_result(info, download=download)
                    return ydl.extract_info(what, download=download)
        except EngineError as e:
            raise Stop("yt-dlp isn't ready: %s" % e)
        except Exception as e:
            message = str(e).replace("ERROR: ", "").split("\n")[0]
            if BUSY.search(message):
                raise Stop("YouTube wants a break: %s" % message[:200])
            raise what_youtube_said(premium.Incomplete() if ear.unsolved and not OFFLINE.search(message) else e)
        finally:
            self.unsolved = self.unsolved or ear.unsolved

    def there(self):
        """Whether it can be reached; asked without yt-dlp and any login"""
        try:
            with urllib.request.urlopen(HELLO, timeout=15):
                return True
        except urllib.error.HTTPError as e:
            return e.code < 500  # whatever it says, it's there
        except (OSError, http.client.HTTPException):
            return False

    def search(self, name, duration, artists=()):
        """The ids of videos of this length: from the artist's own channel first, then those naming the artist, then
        the others, each as YouTube sorts them. So a cover isn't lost behind the original and more famous covers"""
        found = self._ask({"extract_flat": True, "skip_download": True}, "ytsearch15:" + name)
        fitting = [e for e in (found or {}).get("entries") or []
                   if e and e.get("id") and abs((e.get("duration") or 0) - duration) <= 2.5]

        def far(entry):
            channel = plain(entry.get("channel") or entry.get("uploader") or "")
            title = plain(entry.get("title") or "")
            return 0 if any(a in channel for a in artists) else 1 if any(a in title for a in artists) else 2

        return [e["id"] for e in sorted(fitting, key=far) if far(e) == 0 or not REMADE.search(e.get("title") or "")]

    def sound(self, video_id, folder):
        """The file with its best sound"""
        self.unsolved = False
        url = "https://www.youtube.com/watch?v=" + video_id
        options = {"format": "ba[format_id!*=drc][audio_channels<=?2]/ba[format_id!*=drc]/ba", "format_sort": ["br"], "outtmpl": {"default": os.path.join(folder, video_id + ".%(ext)s")},
                   "overwrites": True}
        info = self._ask(options, url)
        self._ask(options, url, download=True, info=info)
        for name in os.listdir(folder):
            if name.startswith(video_id + ".") and not name.endswith((".part", ".ytdl")):
                return os.path.join(folder, name)
        raise Problem("YouTube: nothing came")


# ------------------------------------------------------------ the folder --

class Better(object):
    def __init__(self, folder, data, sounds, youtube, say, subfolders=False, match="", skip="", pause=None, login=None):
        self.login = login
        self.folder, self.data, self.sounds, self.youtube, self.say = folder, data, sounds, youtube, say
        self.subfolders, self.match, self.skip = subfolders, match.lower(), skip.lower()
        self.pause = PAUSE if pause is None else pause
        self.notes_file = os.path.join(data, "sound-%s.json" % hashlib.sha256(folder.encode()).hexdigest()[:12])
        try:
            with open(self.notes_file, encoding="utf-8") as f:
                self.notes = json.load(f)
        except (OSError, ValueError):
            self.notes = {}

    def note(self, name, **what):
        self.notes[name] = dict(self.notes.get(name) or {}, **what)
        with open(self.notes_file + ".tmp", "w", encoding="utf-8") as f:
            json.dump(self.notes, f, indent=1)
        os.replace(self.notes_file + ".tmp", self.notes_file)

    def files(self):
        found = []
        for where, folders, names in os.walk(self.folder):
            folders[:] = sorted(d for d in folders if not d.startswith(".")) if self.subfolders else []
            for name in sorted(names):
                rel = os.path.relpath(os.path.join(where, name), self.folder)
                if os.path.splitext(name)[1].lower() in saver.VIDEO_EXTS and not name.startswith(".") \
                        and self.match in rel.lower() and not (self.skip and self.skip in rel.lower()):
                    found.append(rel)
        return found

    def look(self, progress=None):
        """{name: about}, from the notes where the file hasn't changed since"""
        about = {}
        names = self.files()
        for i, name in enumerate(names):
            if progress:
                progress(i + 1, len(names))
            st = os.stat(os.path.join(self.folder, name))
            stamp, known = [st.st_size, int(st.st_mtime)], self.notes.get(name) or {}
            if known.get("stamp") != stamp:
                try:
                    a = self.sounds.about(os.path.join(self.folder, name))
                except (saver.SaveError, subprocess.SubprocessError, ValueError) as e:
                    a = {"tracks": 0, "error": str(e)}
                known = dict({"stamp": stamp, "about": a}, **{k: known[k] for k in ("back", "id") + (("premium",) if known.get("back") else ()) if known.get(k)})
                self.notes[name] = known
                if i % 25 == 0:
                    self.note(name)
            about[name] = known["about"]
        if names:
            self.note(names[-1])
        return about

    def report(self, about, better=False):
        """What there is; returns the names worth a look on YouTube, settled ones left out. better: with Premium"""
        kinds, wanted, other = {}, [], []
        for name, a in about.items():
            if not a.get("tracks"):
                kind = "without sound, or unreadable"
            else:
                kind = "%s%s" % (sound_name(a["codec"], 0), "" if a["channels"] <= 2 else " %d channels" % a["channels"])
                if a["codec"] in ("aac", "opus") and a["channels"] <= 2:
                    limit = USUAL[a["codec"]]
                    kind += " below %dk" % LITTLE if a["rate"] < LITTLE else ", YouTube's usual" if a["rate"] < limit \
                        else " from %dk" % limit
            kinds[kind] = kinds.get(kind, 0) + 1
            if a.get("tracks") and (usual if better else poor)(a):
                (wanted if os.path.splitext(name)[1].lower() in (".mkv", ".webm") else other).append(name)
        self.say("%d videos in %s" % (len(about), self.folder))
        for kind, n in sorted(kinds.items(), key=lambda x: -x[1]):
            self.say("  %4d  %s" % (n, kind))
        settled = [n for n in wanted if ({"premium"} if better else {"kept", "back"}) & set(self.notes.get(n) or {})]
        wanted = [n for n in wanted if n not in settled]
        self.say("%d have %s%s." % (
            len(wanted) + len(settled), "YouTube's usual sound or less" if better else "very little sound", "; %d of them were looked at before and stay as they are (--again: once more)"
            % len(settled) if settled else ""))
        if other:
            self.say("%d more would, but aren't MKV files; mvtag --apply makes them so, then they can be done here."
                     % len(other))
        return wanted

    # --- one video

    def improve(self, name):
        """Returns what happened, or raises Problem (it stays as it is) or Stop"""
        path = os.path.join(self.folder, name)
        about = self.sounds.about(path)
        if not poor(about):
            raise Problem("its sound is fine")
        st = os.stat(path)
        if shutil.disk_usage(self.folder).free < st.st_size + (200 << 20):
            raise Stop("not enough room in %s for a copy of the video (%s)" % (self.folder, saver.human(st.st_size)))
        work = tempfile.mkdtemp(prefix="ytcast-sound-")
        try:
            video_id, sound, alike, shift = self._find(name, path, about, work)[:4]
            self.note(name, id=video_id)
            try:
                return self._put(name, path, about, video_id, sound, shift)
            except Problem:
                if self.youtube.unsolved:
                    raise what_youtube_said(premium.Incomplete())
                raise
        finally:
            shutil.rmtree(work, ignore_errors=True)

    def _put(self, name, path, about, video_id, sound, shift):
        """This sound into the video, everything checked before it takes the old file's place"""
        new = self.sounds.about(sound)
        if new["rate"] < MORE * about["rate"]:
            raise Problem("YouTube has no more than %s, either" % sound_name(new["codec"], new["rate"]))
        out = os.path.join(os.path.dirname(path), ".%s.ytcast-part" % os.path.basename(path))
        try:
            tags = {} if tagged_id(about["tags"]) else {"PURL": "https://www.youtube.com/watch?v=" + video_id}
            # The comparison counts from where each of the two files starts
            self._make(path, sound, out, shift + about["start"] - new["start"], about, tags)
            self._keep_old(name, path)
            shutil.copystat(path, out)
            os.replace(out, path)
        finally:
            if os.path.exists(out):
                os.remove(out)
        self.note(name, done=True, id=video_id, before=sound_name(about["codec"], about["rate"]),
                  after=sound_name(new["codec"], new["rate"]))
        return "%s -> %s (%s)" % (sound_name(about["codec"], about["rate"]), sound_name(new["codec"], new["rate"]), video_id)

    def improve_with_premium(self, name):
        """As improve, with YouTube Premium's sound: which video it is, is found without the login"""
        path = os.path.join(self.folder, name)
        about = self.sounds.about(path)
        if not usual(about):
            raise Problem("its sound is fine")
        if shutil.disk_usage(self.folder).free < os.stat(path).st_size + (200 << 20):
            raise Stop("not enough room in %s for a copy of the video" % self.folder)
        work = tempfile.mkdtemp(prefix="ytcast-sound-")
        try:
            video_id, proven, tried = self.link(name, about), False, []
            while True:
                if not video_id:
                    found = self._find(name, path, about, work, tried, login=True)
                    video_id, proven = found[0], True
                    self.note(name, id=video_id)
                    if found[4]:  # it came with the login already
                        return self._put(name, path, about, video_id, found[1], found[3])
                    os.remove(found[1])
                sound = self._with_login(video_id, work)
                if not sound:
                    raise Problem("YouTube Premium has no better sound for it")
                try:
                    return self._put(name, path, about, video_id, sound,
                                     self.sounds.same(path, sound, about["duration"])[1])
                except Problem as e:
                    if proven or not str(e).startswith(("not the same", "the same recording")):
                        raise
                    os.remove(sound)
                    tried.append(video_id)
                    video_id = None  # the address it came with may be another version's: looked for by name then
        finally:
            shutil.rmtree(work, ignore_errors=True)

    def _with_login(self, video_id, work):
        self.wait_turn()
        self.youtube.engine.refresh()  # that may have been a day
        try:
            return self.login.sound(video_id, work)
        except premium.Trouble as e:
            raise Stop("%s. A new login helps: tools/youtube_login.py, see the README" % e)
        except (Problem, Stop):
            raise
        except Exception as e:
            raise what_youtube_said(e)

    def wait_turn(self):
        """Not too often: the account is somebody's"""
        said = False
        while True:
            wait = self.login.wait_needed(many=True)
            if wait <= 0:
                return
            if wait > 2 * premium.BETWEEN and not said:
                self.say("  %d today, that's enough. It goes on at %s." % (
                    self.login.state()["today"], time.strftime("%H:%M", time.localtime(self.login.clock() + wait))))
                said = True
            self.login.sleep(min(wait, 60))

    def _find(self, name, path, about, work, but=(), login=False, whole=True):
        """The same video on YouTube: (id, its sound, how alike, how much later it has to come, whether that's the better
        sound already). but: ids that aren't it. login: may be used for those that are age-restricted. whole: every word has to
        be the same, too"""
        known = [i for i in (self.link(name, about),) if i]
        known += ID_IN_NAME.findall(os.path.splitext(os.path.basename(name))[0])
        tried, why, closed, asked = list(but), None, None, 0
        check = self.sounds.same if whole else self.sounds.compare

        def get(video_id):
            """(its sound, whether it came with the login)"""
            nonlocal asked
            try:
                return self.youtube.sound(video_id, work), False
            except Restricted:
                if not login:
                    raise Restricted("YouTube: one that may be it is age-restricted; --premium can look at it with your login")
                if asked >= ASK_FOR_AGE:
                    raise Restricted("YouTube: too many that may be it are age-restricted")
            asked += 1
            try:
                sound = self._with_login(video_id, work)
            except Restricted:
                raise Restricted("YouTube: one that may be it is age-restricted, also with your login; is your age confirmed there?")
            if not sound:
                raise Problem("YouTube Premium has no better sound for it")
            return sound, True

        def attempt(ids):
            nonlocal why, closed
            for video_id in ids:
                if video_id in tried or len(tried) - len(but) >= 5:
                    continue
                tried.append(video_id)
                sound = None
                try:
                    sound, better = get(video_id)
                    return (video_id, sound) + check(path, sound, about["duration"]) + (better,)
                except Problem as e:
                    if sound:
                        os.remove(sound)
                    if str(e).startswith("YouTube:") and not GONE.search(str(e)):
                        closed = e
                    if why is None or str(why).startswith(("not the same", "YouTube:")):
                        why = e
            return None

        found = attempt(known[:1])
        if not found:
            for words in names_of(path, about["tags"])[:2]:
                found = attempt(self.youtube.search(words, about["duration"], artists_of(path, about["tags"])))
                if found:
                    break
        if not found and closed:  # none of the others is it, but this one may be
            raise closed if isinstance(closed, Restricted) else NoConnection(str(closed))
        if not found:
            raise Problem(str(why) if why else "not found on YouTube")
        return found

    # --- the links

    def link(self, name, about):
        """The id of its video on YouTube, where it's known already"""
        return tagged_id(about.get("tags") or {}) or nfo_id(os.path.join(self.folder, name)) \
            or (self.notes.get(name) or {}).get("id")

    def find_link(self, name):
        """Only finds its video, the sound stays"""
        path = os.path.join(self.folder, name)
        about = self.sounds.about(path)
        if not about["tracks"]:
            raise Problem("it has no sound to compare")
        work = tempfile.mkdtemp(prefix="ytcast-sound-")
        try:
            video_id = self._find(name, path, about, work, whole=False)[0]
        finally:
            shutil.rmtree(work, ignore_errors=True)
        self.note(name, id=video_id)
        return "found: https://www.youtube.com/watch?v=" + video_id

    def share_links(self, about, kodi):
        """Every link that's known into the .nfo and into Kodi's library, where it isn't yet"""
        links = {n: self.link(n, a) for n, a in about.items()}
        links = {n: i for n, i in links.items() if i}
        if not links:
            return
        written = sum(write_nfo_id(os.path.join(self.folder, n), i) for n, i in links.items())
        said = "Links to YouTube: %d known, %d of them newly in the .nfo" % (len(links), written)
        if not kodi:
            self.say(said + ". Kodi doesn't answer on this machine; start it and run the same command again, then it gets "
                            "them, too.")
            return
        try:
            told, missing = tell_kodi(kodi, self.folder, links)
        except Exception as e:  # mvtag's KodiError; the links are safe in the .nfo
            self.say("%s. Kodi didn't take them (%s); the same command later tries again." % (said, e))
            return
        self.say("%s, %d newly in Kodi's library.%s" % (said, told, " %d aren't in the library yet; Kodi gets the link from "
                 "the .nfo when it adds them." % missing if missing else ""))

    def _make(self, path, sound, out, later, about, tags=None, until=None):
        """out, with this sound, and checked: the picture is the same, and the sound is in step with the old one"""
        self.sounds.replace(path, sound, out, later, about, tags, until=until)
        changed = self.sounds.picture_changed(path, out)
        if changed:
            # Some H.264 has its frames in a more tangled order than its header says. Then ffmpeg guesses too late a time for
            # decoding some of them, and shows them later, too, up to several frames. With that time a second earlier it
            # leaves them alone; Matroska doesn't keep it anyway
            try:
                self.sounds.replace(path, sound, out, later, about, tags, early=True, until=until)
                changed = self.sounds.picture_changed(path, out)
            except Problem:  # an ffmpeg that can't do that
                pass
        if changed:
            raise Problem("the picture would have changed (%s); left alone" % changed)
        after = self.sounds.about(out)
        if after["tracks"] != 1 or after["pictures"] != about["pictures"]:
            raise Problem("something would have got lost; left alone")
        shift = self.sounds.compare(path, out, about["duration"])[1] + about["start"] - after["start"]
        if abs(shift) > IN_STEP:
            raise Problem("the sound would have been %d ms off; left alone" % (shift * 1000))

    def _keep_old(self, name, path):
        old = os.path.join(self.folder, OLD_SOUNDS, os.path.splitext(name)[0] + ".mka")
        if os.path.exists(old):
            return  # the first one is the original
        os.makedirs(os.path.dirname(old), exist_ok=True)
        self.sounds.run(["-copyts", "-i", path, "-map", "0:a:0", "-c", "copy", "-f", "matroska", old + ".part"])
        os.replace(old + ".part", old)

    # --- all of them

    def wait_for_youtube(self):
        """Until the connection is back: the seconds that took, or None when it's there. A run takes days, and the
        connection may be gone for a while in them"""
        if self.youtube.there():
            return None
        since = told = time.monotonic()
        self.say("  No connection to YouTube. It looks every minute and goes on by itself once it's back. If other devices "
                 "are online, this machine's network or its DNS server needs a look.")
        while True:
            time.sleep(LOOK_AGAIN)
            now = time.monotonic()
            if self.youtube.there():
                self.say("  YouTube is there again after %s, it goes on." % clock(max(60, now - since)))
                return now - since
            if now - told >= STILL_GONE:
                self.say("  Still no connection to YouTube, for %s now. It keeps looking." % clock(now - since))
                told = now

    def apply(self, names, limit=0, what=None, mark="kept"):
        """what: improve, or find_link; mark: how those are noted that it needn't be tried with again"""
        what = what or self.improve
        names, later = list(names), set()  # later: those that come once more at the end
        done = kept = refused = lost = tries = i = 0
        started = time.time()
        while i < len(names) and not (limit and done >= limit):
            name = names[i]
            left = (time.time() - started) / i * (len(names) - i) if i > 4 and not limit and mark != "premium" else 0
            head = "[%d/%d%s] %s: " % (i + 1, len(names), ", about %s left" % clock(left) if left > 60 else "", name)
            self.youtube.engine.refresh()
            try:
                self.say(head + what(name))
                done += 1
                refused = lost = 0
            except (NoConnection, Problem) as e:
                asked = str(e).startswith("YouTube:")
                waited = self.wait_for_youtube() if asked else None
                if waited is not None or isinstance(e, NoConnection) and not tries:
                    # The same video once more, also when the connection was only gone for a moment
                    started += waited or 0
                    tries = 0 if waited is not None else 1
                    time.sleep(self.pause)
                    continue
                if isinstance(e, NoConnection):
                    refused, lost = 0, lost + 1
                    if name in later:
                        kept += 1
                        self.say(head + "%s; next time again" % e)
                    else:
                        later.add(name)
                        names.append(name)
                        self.say(head + "%s; once more at the end" % e)
                    if lost >= ENOUGH and i + 1 < len(names):
                        pause = LONG_BREAK if isinstance(e, Incomplete) else BREAK
                        self.say("  %d in a row didn't come through, though YouTube answers. %sIt goes on at %s." % (
                            lost, "That takes a newer yt-dlp, which usually comes within days; casting a video to Kodi makes it "
                            "look for one. " if pause == LONG_BREAK else "",
                            time.strftime("%H:%M", time.localtime(time.time() + pause))))
                        time.sleep(pause)
                        lost = 0
                else:
                    refused, lost = refused + 1 if asked and re.search(PAGES, str(e), re.I) else 0, 0
                    kept += 1
                    if asked or str(e).startswith("ffmpeg"):
                        self.say(head + "%s; next time again" % e)
                        if refused >= ENOUGH:
                            raise Stop("YouTube answers, but refused %d videos in a row; it's better to leave it alone for "
                                       "some hours" % refused)
                    else:
                        self.note(name, **{mark: str(e)})
                        self.say(head + ("no link, %s" if mark == "nolink" else "stays as it is, %s") % e)
            i, tries = i + 1, 0
            if i < len(names) and not (limit and done >= limit):
                time.sleep(self.pause)
        return done, kept

    def replaced(self):
        """[(a video that got another sound, its old one)]"""
        both = [(n, os.path.join(self.folder, OLD_SOUNDS, os.path.splitext(n)[0] + ".mka")) for n in self.files()]
        return [(n, old) for n, old in both if os.path.exists(old)]

    def check(self, progress=None):
        """The videos that got another sound which isn't the same as the old one everywhere. Only looks"""
        replaced, other = self.replaced(), []
        for i, (name, old) in enumerate(replaced):
            if progress:
                progress(i + 1, len(replaced))
            path = os.path.join(self.folder, name)
            try:  # as far as both of them go
                ends = [self.sounds.ends(self.sounds.probe(p)).get("file") for p in (path, old)]
                self.sounds.same(old, path, min([e for e in ends if e] or [0]))
            except (Problem, saver.SaveError) as e:
                other.append(name)
                self.say("%s: %s" % (name, e))
        self.say("%d with another sound, %s." % (len(replaced), "%d of them not the same as before" % len(other) if other else
                                                "all the same as before"))
        return other

    def longer(self):
        """The videos whose new sound goes on after their end, as it did before 0.3.3 when the end was cut off:
        {name: when it should end}. Only looks"""
        replaced, longer = self.replaced(), {}
        for name, old in replaced:
            try:
                now, was = (self.sounds.ends(self.sounds.probe(p)) for p in (os.path.join(self.folder, name), old))
            except saver.SaveError as e:
                self.say("%s: %s" % (name, e))
                continue
            if now.get("video") and was.get("file") and now.get("audio", 0) > max(now["video"], was["file"]) + LONGER:
                longer[name] = max(now["video"], was["file"])
                self.say("%s: its sound goes on for %.1f seconds after the end" % (name, now["audio"] - longer[name]))
        self.say("%d with another sound, %s." % (len(replaced), "%d of them longer than the video" % len(longer) if longer else
                                                "all of them end with the video"))
        return longer

    def _swap(self, name, sound, about, until=None):
        """This sound, which is or was its own, into the video"""
        path = os.path.join(self.folder, name)
        out = os.path.join(os.path.dirname(path), ".%s.ytcast-part" % os.path.basename(path))
        try:
            self._make(path, sound, out, 0, about, until=until)
            shutil.copystat(path, out)
            os.replace(out, path)
        finally:
            if os.path.exists(out):
                os.remove(out)

    def shorten(self, longer):
        """The sound of these ends with the video: {name: when that is}"""
        done = 0
        for name, end in longer.items():
            path = os.path.join(self.folder, name)
            try:
                self._swap(name, path, dict(self.sounds.about(path), duration=end), until=end)
                self.say("%s: its sound ends with the video now" % name)
                done += 1
            except (Problem, saver.SaveError) as e:
                self.say("%s: %s" % (name, e))
        return done

    def undo(self, names=None):
        """The old sound back into every video it was taken from, or into these"""
        back = 0
        for name in self.files() if names is None else names:
            old = os.path.join(self.folder, OLD_SOUNDS, os.path.splitext(name)[0] + ".mka")
            path = os.path.join(self.folder, name)
            if not os.path.exists(old):
                continue
            try:
                about = self.sounds.about(path)
                had, end = about["rate"], self.sounds.ends(self.sounds.probe(old)).get("file")
                self._swap(name, old, dict(about, duration=min(about["duration"], end or about["duration"])))
                os.remove(old)
                self.notes.pop(name, None)
                self.note(name, back=True, **({"premium": "its old sound was put back"} if had >= premium.BETTER else {}))
                self.say("%s: the old sound is back" % name)
                back += 1
            except (Problem, saver.SaveError) as e:
                self.say("%s: %s" % (name, e))
        return back


def tell_kodi(kodi, folder, links):
    """The links ({name: id}) into Kodi's library: (how many it didn't have, how many videos it doesn't know)"""
    norm = lambda s: unicodedata.normalize("NFC", s.replace("\\", "/"))
    known = {}
    for mv in (kodi.call("VideoLibrary.GetMusicVideos", {"properties": ["file", "uniqueid"]}, timeout=180) or {}
               ).get("musicvideos") or []:
        known.setdefault(norm(mv.get("file") or "").rsplit("/", 1)[-1], []).append(mv)
    told = missing = 0
    for name, video_id in links.items():
        path, found = os.path.join(folder, name), []
        for mv in known.get(norm(os.path.basename(name)), []):
            try:  # the folder may have two names (LibreELEC's /media and /var/media)
                same = os.path.samefile(mv["file"], path)
            except OSError:  # Kodi has it from the network, or it isn't on this machine
                same = norm(mv["file"]).endswith("/" + norm(os.path.join(os.path.basename(folder), name)))
            if same:
                found.append(mv)
        missing += not found
        for mv in found:
            if (mv.get("uniqueid") or {}).get("youtube") != video_id:
                kodi.call("VideoLibrary.SetMusicVideoDetails", {"musicvideoid": mv["musicvideoid"],
                                                                "uniqueid": {"youtube": video_id}})
                told += 1
    return told, missing


def clock(seconds):
    minutes = int(round(seconds / 60.0))
    return "%d h %02d min" % divmod(minutes, 60) if minutes >= 60 else "%d min" % minutes


# --------------------------------------------------------------- started --

def find_kodi(folder):
    """Kodi on this machine (its port 9090, no password), or None"""
    from . import mvtag
    return mvtag.find_kodi_tcp(folder)


def kodi_home():
    """The .kodi this add-on is installed in, or None"""
    here = os.path.abspath(__file__)
    home = here.split(os.sep + "addons" + os.sep + ADDON + os.sep)[0]
    return home if home != here else None


class Alone(object):
    """Only one at a time: two would get in each other's way"""

    def __init__(self, path):
        self.path = path

    def running(self):
        try:
            pid = int(open(self.path).read())
            with open("/proc/%d/cmdline" % pid, "rb") as f:
                return pid if b"ytcast_ytdlp" in f.read() else None
        except (OSError, ValueError):
            return None

    def __enter__(self):
        with open(self.path, "w") as f:
            f.write(str(os.getpid()))

    def __exit__(self, *args):
        try:
            os.remove(self.path)
        except OSError:
            pass


@contextlib.contextmanager
def working_in(folder):
    """A run takes days, and it's often started in the add-on's own folder, which an update takes away. Deno doesn't
    start in a folder that's gone, and without it yt-dlp doesn't see what YouTube has"""
    try:
        before = os.getcwd()
    except OSError:  # it's gone already
        before = None
    os.chdir(folder)
    try:
        yield
    finally:
        if before:
            with contextlib.suppress(OSError):
                os.chdir(before)


def main(argv=None):
    p = argparse.ArgumentParser(prog="python3 -m ytcast_ytdlp.sound", formatter_class=argparse.RawDescriptionHelpFormatter,
                                description=__doc__)
    p.add_argument("folder", help="the folder with the videos")
    p.add_argument("--apply", action="store_true", help="do it (without it: only look)")
    p.add_argument("--limit", type=int, default=0, metavar="N", help="stop after N replaced")
    p.add_argument("--match", default="", metavar="TEXT", help="only videos with this in their name")
    p.add_argument("--skip", default="", metavar="TEXT", help="none with this in their name")
    p.add_argument("--subfolders", action="store_true", help="the folders inside, too")
    p.add_argument("--links", action="store_true", help="with --apply: find all the videos on YouTube, to store "
                                                        "their links (their files stay as they are)")
    p.add_argument("--premium", action="store_true", help="with YouTube Premium's better sound, and your login")
    p.add_argument("--list", action="store_true", help="name the videos that would get another sound")
    p.add_argument("--again", action="store_true", help="also those nothing better was found for, or that got their old sound back")
    p.add_argument("--check", action="store_true", help="listen through those that got another sound, whether a word is "
                                                        "bleeped, muted or changed in it; with --apply: put the old one back there")
    p.add_argument("--ends", action="store_true", help="find those whose new sound goes on after the end of the video; with "
                                                       "--apply: end it there")
    p.add_argument("--undo", action="store_true", help="put the old sound back (with --match: only there)")
    p.add_argument("--stop", action="store_true", help="stop the one that's running")
    p.add_argument("--data", help=argparse.SUPPRESS)
    args = p.parse_args(argv)

    home = kodi_home()
    data = os.path.abspath(args.data) if args.data else os.path.join(home, "userdata", "addon_data", ADDON) if home \
        else os.path.join(os.path.expanduser("~"), ".cache", "ytcast-sound")
    os.makedirs(data, exist_ok=True)
    args.folder = os.path.abspath(args.folder)
    with working_in(data):
        return run(args, home, data)


def run(args, home, data):
    """main, once it's clear where everything is"""
    log = os.path.join(data, "sound.log")

    def say(message):
        with open(log, "a", encoding="utf-8", errors="replace") as f:
            f.write("%s %s\n" % (time.strftime("%Y-%m-%d %H:%M:%S"), message))
        try:
            print(message, flush=True)
        except OSError:
            pass  # the terminal is gone; the log goes on

    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(errors="replace")
    alone = Alone(os.path.join(data, "sound.pid"))
    busy = alone.running()
    if args.stop:
        if not busy:
            print("Nothing is running.")
            return 0
        os.kill(busy, signal.SIGTERM)
        for _ in range(600):  # it tidies up first
            if not alone.running():
                print("Stopped. The same command goes on from there.")
                return 0
            time.sleep(0.2)
        print("It's still finishing something. Once it's done, this says that nothing is running:  the same command with --stop")
        return 1
    only_listens = (args.check or args.ends) and not args.apply  # also while another one is at work
    if busy and not only_listens:
        print("It's running already. How far it is: tail -f %s\nTo stop it: the same command with --stop" % log)
        return 1
    folder = args.folder
    if not os.path.isdir(folder):
        print("There's no folder %s" % folder)
        return 2
    tools = saver.find_tools([os.path.join(home, "addons", "tools.ffmpeg-tools", "bin")] if home else [])
    if not tools:
        print("This needs ffmpeg and ffprobe. On LibreELEC: Kodi > Add-ons > Install from repository > LibreELEC "
              "Add-ons > Program add-ons > FFmpeg Tools. Elsewhere: your system's ffmpeg package.")
        return 2

    sounds = Sounds(*tools)
    engine = Engine(data, log=lambda m: say("  " + m))
    login = premium.Premium(engine, data, log=lambda m: say(m))
    if args.premium and not login.usable():
        trouble = login.state()["trouble"]
        print("%s. On your computer, this signs you in and puts the login here:\n"
              "  python3 youtube_login.py %s\n"
              "It's in the folder tools of https://github.com/Eugeniusz-Gienek/kodi-addons; the README there says more." % (
                  premium.Trouble(trouble) if trouble else "There's no YouTube login here yet",
                  "root@" + platform.node() if platform.node() else "USER@THIS-MACHINE"))
        return 2
    better = Better(folder, data, sounds, YouTube(engine, tools[0]), say, args.subfolders, args.match, args.skip,
                    login=login)

    def progress(i, n, doing="looking at"):
        if sys.stdout.isatty():
            print("\r%s %d of %d ..." % (doing, i, n), end="" if i < n else "\r" + " " * 40 + "\r", flush=True)

    if only_listens:
        os.nice(10)
        better.say = lambda message: print("\r%-40s" % message, flush=True)  # the log is the other one's
        if better.longer() if args.ends else better.check(lambda i, n: progress(i, n, "listening to")):
            print("Nothing was changed. The same command with --apply %s, with --match TEXT only for those with that in their "
                  "name.%s" % ("ends their sound with the video" if args.ends else "puts their old sound back",
                               " Stop the one that's running first: --stop" if busy else ""))
        return 0
    with alone:
        if args.ends:
            say("%d end with the video now." % better.shorten(better.longer()))
            return 0
        if args.check:
            say("%d put back." % better.undo(better.check(lambda i, n: progress(i, n, "listening to"))))
            return 0
        if args.undo:
            say("%d put back." % better.undo())
            return 0
        if args.again:
            for name in better.files():  # only those it's about: see --match
                for key in ("kept", "back", "nolink", "premium"):
                    (better.notes.get(name) or {}).pop(key, None)

        about = better.look(progress)
        wanted = better.report(about, args.premium)
        others = [n for n in about if n not in wanted and not better.link(n, about[n])]
        unsought = [n for n in others if not {"kept", "nolink"} & set(better.notes.get(n) or {})]
        say("Links to YouTube: %d known%s." % (
            len(about) - len([n for n in about if not better.link(n, about[n])]),
            "; --apply --links looks for the others (%d)" % len(unsought) if unsought and not args.links else ""))
        if args.list:
            for name in wanted:
                a = better.notes[name]["about"]
                say("  %-9s %s" % (sound_name(a["codec"], a["rate"]), name))
        if args.premium and wanted:
            say("The account is asked every %d minutes and at most %d times a day%s." % (
                premium.BETWEEN // 60, premium.PER_DAY, "" if args.limit else ", so this takes about %s" % (
                    "%d days" % math.ceil(len(wanted) / float(premium.PER_DAY)) if len(wanted) > premium.PER_DAY
                    else clock(len(wanted) * premium.BETWEEN))))
        if not args.apply:
            print("\nNothing was changed. %s" % (
                "The same command with --apply --limit 3 does the first three, with --apply all of them." if args.premium else
                "The same command with --apply does what's possible here, --apply --links looks for the links, too."))
            return 0

        def stop(*_):
            raise KeyboardInterrupt

        signal.signal(signal.SIGTERM, stop)
        if hasattr(signal, "SIGHUP"):
            signal.signal(signal.SIGHUP, signal.SIG_IGN)
        try:
            os.nice(10)  # Kodi comes first
            if not engine.ready():
                engine.prepare()
        except EngineError as e:
            say("yt-dlp isn't ready: %s" % e)
            return 2
        code = 0
        try:
            done, kept = better.apply(wanted, args.limit, better.improve_with_premium, "premium") if args.premium \
                else better.apply(wanted, args.limit)
            say("%d have more sound now, %d stayed as they were.%s" % (done, kept, " The old sound is in %s; --undo puts it "
                "back." % os.path.join(folder, OLD_SOUNDS) if done else ""))
            if args.links:
                done, kept = better.apply(unsought, args.limit, better.find_link, "nolink")
                say("%d more links found, %d not." % (done, kept))
        except KeyboardInterrupt:
            say("Stopped. The same command goes on from here.")
        except Stop as e:
            say("Stopped: %s. The same command, later, goes on from here." % e)
            code = 3
        better.share_links(better.look(), find_kodi(args.folder))
    return code


if __name__ == "__main__":
    sys.exit(main())
