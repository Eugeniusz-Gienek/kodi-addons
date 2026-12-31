#!/usr/bin/env python3
# Copyright 2026 Eugeniusz-Gienek
# Licensed under the MIT License, see LICENSE.txt
"""
mvtag - tidy up a Kodi music video collection.

For every clip it works out artist / title / album / year / genre
(MusicBrainz text search, AcoustID audio fingerprint as fallback), makes
artist spellings consistent, decides which artist(s) a clip "lives" under in
Kodi, and builds a before/after report. Only with --apply it then:
  * remuxes non-MKV files to MKV (lossless stream copy) with tags inside,
  * renames to "ARTIST - Title (feat. Guest).mkv" (sidecar files follow),
  * writes a Kodi .nfo next to each clip,
  * adds missing artwork: -fanart.jpg (sharpest frame), -poster.jpg
    (official cover) and -thumb.jpg (song's own single cover if unique,
    otherwise the frame).
Every change goes to an undo log (--undo LOGFILE reverts a run).

Examples:
  mvtag root@mediaserver2:/media/KitchenMedia/Wideo            # report only
  mvtag root@mediaserver2:/media/KitchenMedia/Wideo --match "beyond the black" --apply
  mvtag root@mediaserver2:/media/KitchenMedia/Wideo --apply
  mvtag root@mediaserver2:/media/KitchenMedia/Wideo --undo ~/.cache/mvtag/undo-<time>.jsonl
  mvtag root@mediaserver2:/media/KitchenMedia/Wideo --kodi-refresh   # tell Kodi about the last run
  mvtag root@mediaserver2:/media/KitchenMedia/Wideo --kodi-refresh all   # any stale picture in Kodi

Files:  ~/.config/mvtag/config.toml   (created on first run, see comments in it)
        ~/.config/mvtag/acoustid.conf (client = <app key>, user = <user key>)
        ~/.config/mvtag/kodi.conf     (optional: url = http://host:8080/jsonrpc,
                                       user = kodi, password = ...) - mvtag tells
                                       Kodi what changed after --apply/--undo; without
                                       it, through Kodi's own port 9090 on the share's
                                       machine (or this one), which needs no password
        ~/.cache/mvtag/               (cache, report.html, report.txt, logs, undo logs)
Needs:  Python 3.11+, ffmpeg + ffprobe, sshfs for user@host:/path sources.
        It is a module too: YouTube Cast Receiver's yt-dlp add-on runs it on the
        Kodi box to tag the videos it saves (run(args, kodi), FFMPEG/FFPROBE,
        LOG_HOOK, QUIET).
        Optional: fpcalc (media-libs/chromaprint[tools]) for AcoustID,
                  mkvpropedit (media-video/mkvtoolnix) to refresh tags inside
                  files that already are MKV (Kodi itself uses the .nfo).
"""

import argparse
import base64
import difflib
import hashlib
import html
import http.client
import json
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
import tomllib
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime
from pathlib import Path

VERSION = "1.11"
MB_API = "https://musicbrainz.org/ws/2/"
ACOUSTID_API = "https://api.acoustid.org/v2/lookup"
CAA_URL = "https://coverartarchive.org/release-group/{}/front-500"

VIDEO_EXTS = {".mkv", ".mp4", ".m4v", ".webm", ".mov", ".avi", ".ts", ".m2ts",
              ".mts", ".wmv", ".flv", ".mpg", ".mpeg", ".ogv"}
MKV_SUB_COPY = {"subrip", "srt", "ass", "ssa", "webvtt", "hdmv_pgs_subtitle",
                "dvd_subtitle", "dvb_subtitle"}
SUB_TO_SRT = {"mov_text", "text"}
BACKUP_DIRNAME = ".originals"
HDR_TRANSFERS = {"smpte2084", "arib-std-b67"}
ART_KINDS = ("fanart", "thumb", "poster")
SIDECAR_RE = re.compile(
    r"(\.nfo|-(?:thumb|poster|fanart|banner|clearlogo|landscape)\.(?:jpe?g|png)"
    r"|(?:\.[\w-]{2,8})?\.(?:srt|ass|ssa|sub|idx|vtt))", re.I)

# words that make a "(...)" group in a title pure noise
JUNK = set("""
official officiel oficial offizielles oficjalny oficjalne video vídeo videoclip
clip music musik musikvideo musicvideo audio hd hq uhd 4k 8k 1080p 1440p 2160p
720p 60fps full new premiere explicit records recordings napalm nuclear blast
century media afm frontiers spinefarm teledysk album single version the a by of
out now mv m/v кліп офіційний офіційне офіційне відео клип официальный
официальное видео
""".split())
# words that make a "(...)" group a meaningful version qualifier (kept)
QUALIFIERS = set("""
live acoustic unplugged cover remix mix edit demo lyric lyrics visualizer
visualiser orchestral piano session sessions rehearsal teaser trailer remaster
remastered instrumental karaoke acapella cappella extended uncensored alternate
alternative reprise reimagined redux stripped livestream concert dvd upscaled
cut uncut recorded rerecorded fan
""".split())
# words in a MusicBrainz title's "(...)" that mark a different version of a song
VERSION_WORDS = set("""
live remix rmx instrumental acoustic demo karaoke acapella cappella orchestral
piano electro ambient extended unplugged rehearsal dub club dance reprise
stripped session sessions symphonic
""".split())
# version notes that don't matter for a music video and are dropped from titles
NEUTRAL_VERSION_RE = re.compile(
    r"^(?:(?:single|radio|video|album|clip|original|short|full|main|official)\s+(?:version|mix|edit)|remaster(?:ed)?(?:\s+\d{4})?"
    r"|\d{4}\s+remaster(?:ed)?|explicit|clean)$", re.I)
PUNCT = str.maketrans({"\u2018": "'", "\u2019": "'", "\u201a": "'", "\u201b": "'", "\u2032": "'",
                       "\u201c": '"', "\u201d": '"', "\u201e": '"', "\u2033": '"',
                       "\u2010": "-", "\u2011": "-", "\u2012": "-", "\u2013": "-", "\u2014": "-",
                       "\u2026": "...", "\u00a0": " "})
TAIL_JUNK_RE = re.compile(
    r"\s*\b(official\s+(music\s+)?video|music\s+video|official\s+audio|official\s+clip"
    r"|videoclip|teledysk|4k|uhd|hd|hq|1080p|2160p|720p)\s*$", re.I)
FEAT_SPLIT = re.compile(r"\s+(?:feat\.?|fet\.|ft\.?|featuring)\s+", re.I)
GROUP_FEAT = re.compile(r"^(?:feat\.?|fet\.|ft\.?|featuring|with|w/)\s+(.+)$", re.I)
FEAT_JOIN = re.compile(r"\b(feat|ft|featuring|with)\b", re.I)
YTID_RE = re.compile(r"\s*\[[A-Za-z0-9_-]{11}\]$")
DASH_RE = re.compile(r"\s+[-–—]\s+")
SEP_RE = re.compile(r"\s+[-–—]\s*|\s*[-–—]\s+")
TAIL_QUAL_RE = re.compile(
    r"\s+(live\s+(?:at|in|from|@)\s[^()\[\]]+?|re-?recorded|remastered|upscaled|uncut)"
    r"(?=\s*(?:[\(\[]|$))", re.I)
FN_MAP = {"/": "-", "\\": "-", ":": " -", '"': "'", "?": "", "*": "",
          "<": "(", ">": ")", "|": "-"}
CYR = dict(zip("абвгґдеєжзиіїйклмнопрстуфхцчшщьюяыэёъ",
               ["a", "b", "v", "h", "g", "d", "e", "ye", "zh", "z", "y", "i", "yi",
                "y", "k", "l", "m", "n", "o", "p", "r", "s", "t", "u", "f", "kh",
                "ts", "ch", "sh", "shch", "", "yu", "ya", "y", "e", "yo", ""]))
UK_TR = {"а": "a", "б": "b", "в": "v", "г": "h", "ґ": "g", "д": "d", "е": "e", "є": "ie", "ж": "zh",
         "з": "z", "и": "y", "і": "i", "ї": "i", "й": "i", "к": "k", "л": "l", "м": "m", "н": "n",
         "о": "o", "п": "p", "р": "r", "с": "s", "т": "t", "у": "u", "ф": "f", "х": "kh", "ц": "ts",
         "ч": "ch", "ш": "sh", "щ": "shch", "ь": "", "ю": "iu", "я": "ia",
         "ы": "y", "э": "e", "ё": "io", "ъ": "", "ў": "u"}
UK_TR_INITIAL = {"є": "ye", "ї": "yi", "й": "y", "ю": "yu", "я": "ya", "ё": "yo"}
TONEMAP = ("zscale=t=linear:npl=100,format=gbrpf32le,zscale=p=bt709,"
           "tonemap=tonemap=hable:desat=0,zscale=t=bt709:m=bt709:r=tv,format=yuv420p")

DEFAULT_CONFIG = '''\
# mvtag configuration

# MusicBrainz asks every tool to put a contact (e-mail or URL) into its
# User-Agent. A Firefox Relay alias is perfectly fine here.
contact = ""

# folders (relative to the share root) mvtag leaves completely alone
exclude = []         # e.g. ["My own videos"]

# "Home" artists = the Kodi artist entries a clip is filed under.
# An artist becomes a home artist when it is the main artist of at least
# min_clips clips in the collection. Everybody else credited on a clip goes
# into the title as "(feat. ...)" or "(with ...)".
min_clips = 2
follow = []          # always home artists, e.g. ["Dämmerland"]
never = []           # never home artists (still credited in the title)
# The clip is filed (filename) under its main artist. Only when that main
# artist has fewer than min_clips clips and a guest has at least takeover x
# as many, the guest takes over (Rosenrot -> BEYOND THE BLACK).
takeover = 3

upper_filename_artist = true   # ARTIST - Title.mkv
feat_word = "feat."  # used when the moved artists were guests
with_word = "with"   # used when the home artist was the guest
script = "latin"     # "latin": Cyrillic names/titles are transliterated (Жива -> Zhyva), the
                     # original goes into the description; "original": keep them as they are
ascii_punctuation = true   # MusicBrainz' typographic ’ ‐ … -> plain ' - ...

[aliases]            # any spelling (case/hyphens/spaces ignored) -> how it should look
# The right side is used literally everywhere (also for clips MusicBrainz
# knows under that name), so write it the way Kodi should show it.
# "Alissa White Gluz" = "Alissa White-Gluz"

[titles]             # song or album titles -> how they should be shown (your own translations)
# "Залізна ластівка" = "Iron Hirundo"
# "Жива" = "Zhyva (Alive)"

[files]              # fixes for single files, key = path relative to the share root
# "Some Band - Some Song.mp4" = { recording = "<MusicBrainz recording id>" }
# "Other.mp4" = { artist = "Real Artist", title = "Real Title" }
# "Weird.mp4" = { skip = true }
# "Unknown Band - Song.mp4" = { album = "Some Album", year = 2024, genre = "Symphonic Metal" }
# "BACH - Toccata.mp4" = { local = true }   # no lookups, just tidy the name
# "Some Cover.mp4" = { title = "Song (DIANNE cover)", also = ["Dianne van Giersbergen"] }
#   also = extra Kodi artist entries for the clip (shown there, not credited as singers)
# After --apply the decision is remembered in the clip's .nfo, so the entry
# can be removed afterwards.
'''

WORKDIR = Path()
LOGFILE = None
CLEANUP = set()
HAS_ZSCALE = False
MKVPROPEDIT = None
_warned = set()
FFMPEG = "ffmpeg"    # the tools, where they aren't on PATH (set by whoever imports mvtag)
FFPROBE = "ffprobe"
LOG_HOOK = None      # log() lines go here instead of stdout when set (an add-on's log)
QUIET = False        # no progress lines on stdout


class NetError(Exception):
    pass


class ProbeError(Exception):
    pass


# ------------------------------------------------------------- helpers --

def log(msg, file_only=False):
    now = datetime.now()
    if not file_only:
        if LOG_HOOK:
            LOG_HOOK(msg)
        elif not QUIET:
            print(f"{now:%H:%M:%S} {msg}", flush=True)
    if LOGFILE:
        with open(LOGFILE, "a", encoding="utf-8") as f:
            f.write(f"{now:%Y-%m-%d %H:%M:%S} {msg}\n")


def progress(text, end=""):
    """A progress line on the terminal (not into a log)"""
    if not QUIET:
        print(text, end=end, flush=True)


def warn_once(key, msg):
    if key not in _warned:
        _warned.add(key)
        log(f"note: {msg}")


def die(msg):
    log(f"ERROR: {msg}")
    sys.exit(1)


def human(n):
    n = float(n)
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if abs(n) < 1024 or unit == "TiB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024


def translit(s):
    """Cyrillic -> Latin, Ukrainian national transliteration (Жива -> Zhyva)."""
    out, n = [], len(s or "")
    for i, ch in enumerate(s or ""):
        lo = ch.lower()
        prev = s[i - 1] if i else ""
        nxt = s[i + 1] if i + 1 < n else ""
        if lo not in UK_TR:
            if ch in "'\u2019\u02bc" and prev.lower() in UK_TR and nxt.lower() in UK_TR:
                continue                       # the apostrophe in м'ята is dropped
            out.append(ch)
            continue
        r = UK_TR_INITIAL[lo] if lo in UK_TR_INITIAL and not prev.isalnum() else UK_TR[lo]
        if lo == "г" and prev.lower() == "з":
            r = "gh"
        if ch.isupper() and r:
            whole_word_upper = nxt.isupper() or (not nxt.isalpha() and prev.isupper())
            r = r.upper() if whole_word_upper else r[0].upper() + r[1:]
        out.append(r)
    return "".join(out)


def has_cyrillic(s):
    return any("\u0400" <= ch <= "\u04ff" for ch in s or "")


# letters NFKD can't take apart: Vølfgang = Volfgang, Łzy = Lzy
LATIN_EXTRA = {"ø": "o", "æ": "ae", "œ": "oe", "ł": "l", "đ": "d", "ð": "d", "þ": "th",
               "ı": "i", "ŋ": "n", "ħ": "h"}
FOLD_MAP = {**CYR, **LATIN_EXTRA}


def fold(s):
    """Comparison key: no case, accents, punctuation; Cyrillic transliterated."""
    s = unicodedata.normalize("NFKD", s or "")
    s = "".join(ch for ch in s if not unicodedata.combining(ch)).casefold()
    s = s.replace("&", "and")
    s = "".join(FOLD_MAP.get(ch, ch) for ch in s)
    return re.sub(r"[\W_]+", "", s)


def sim(a, b):
    a, b = fold(a), fold(b)
    if not a or not b:
        return 0.0
    return difflib.SequenceMatcher(None, a, b).ratio()


def is_latin(s):
    for ch in s or "":
        if ch.isalpha():
            try:
                if not unicodedata.name(ch).startswith("LATIN"):
                    return False
            except ValueError:
                return False
    return True


def strip_parens(t):
    return re.sub(r"\s*[\(\[][^\)\]]*[\)\]]", "", t or "").strip()


def smart_case(s):
    if s.islower() or s.isupper():
        return " ".join(w[:1].upper() + w[1:].lower() for w in s.split())
    return s


def join_names(names):
    return names[0] if len(names) == 1 else ", ".join(names[:-1]) + " & " + names[-1]


def credit_line(credits):
    return "".join(c["name"] + (c.get("join") or "") for c in credits).strip()


def safe_fn(s):
    s = "".join(FN_MAP.get(ch, ch) for ch in s)
    s = "".join(ch for ch in s if ch >= " ")
    s = re.sub(r"\s+", " ", s).strip(" .")
    b = s.encode()
    if len(b) > 230:
        s = b[:230].decode("utf-8", "ignore").rstrip(" .")
    return s or "untitled"


def lq_phrase(s):
    return '"' + s.replace("\\", "\\\\").replace('"', '\\"') + '"'


def lq_words(s):
    return re.sub(r'([+\-&|!(){}\[\]^"~*?:\\/])', r"\\\1", s)


# ------------------------------------------------------- name parsing --

def split_people(s):
    return [p.strip() for p in re.split(r"\s*,\s*|\s+&\s+|\s+and\s+", s) if p.strip()]


def clean_person(p):
    """'@PiperAlly (Irish Pirate Metal)' -> 'PiperAlly'"""
    return re.sub(r"\s*[\(\[].*$", "", p).strip().lstrip("@").strip()


def strip_symbols(s):
    """Drop emoji and other pictographs (and their variation selectors)."""
    s = "".join(ch for ch in s if unicodedata.category(ch) != "So"
                and ch not in "️︎‍")
    return re.sub(r"\s+", " ", s).strip()


def _words(s):
    return [w for w in (x.strip(".") for x in re.findall(r"[\w'/.]+", s.casefold())) if w]


def classify_group(inner):
    """('feat', (names, quals)) | ('qual', text) | ('junk', None) | ('keep', None)"""
    m = GROUP_FEAT.match(inner.strip())
    if m:
        names, quals = [], []
        for piece in split_people(m[1]):       # "feat. POPPY, Live at Louder Than Life"
            if any(w in QUALIFIERS for w in _words(piece)):
                quals.append(smart_case(piece))
            elif clean_person(piece):
                names.append(clean_person(piece))
        return "feat", (names, quals)
    words = _words(inner)
    if not words:
        return "junk", None
    if any(w in QUALIFIERS for w in words):
        return "qual", smart_case(inner.strip())
    if all(w in JUNK or re.fullmatch(r"(19|20)\d\d", w) for w in words):
        return "junk", None
    return "keep", None


def clean_title(raw):
    """-> (base title, qualifiers, featured names)"""
    t = strip_symbols((raw or "").strip().split(" | ")[0])
    quals, feats = [], []

    def repl(m):
        kind, val = classify_group(m.group(1))
        if kind == "feat":
            feats.extend(val[0])
            quals.extend(val[1])
        elif kind == "qual":
            quals.append(val)
        elif kind == "keep":
            return m.group(0)
        return " "

    t = re.sub(r"\s*[\(\[]([^\(\)\[\]]*)[\)\]]", repl, t)
    parts = DASH_RE.split(t)
    keep = [parts[0]]
    for p in parts[1:]:
        kind, val = classify_group(p)
        if kind == "feat":
            feats.extend(val[0])
            quals.extend(val[1])
        elif kind == "qual" and len(p.split()) <= 3:
            quals.append(val)
        elif kind != "junk":
            keep.append(p)
    t = " - ".join(keep)
    bits = FEAT_SPLIT.split(t, maxsplit=1)
    if len(bits) == 2:
        t = re.sub(r"\s+by$", "", bits[0], flags=re.I)
        feats.extend(n for n in map(clean_person, split_people(bits[1])) if n)
    m = TAIL_QUAL_RE.search(t)
    if m and t[:m.start()].strip():
        quals.append(smart_case(m.group(1).strip()))
        t = t[:m.start()] + t[m.end():]
    prev = None
    while prev != t:
        prev, t = t, TAIL_JUNK_RE.sub("", t)
    t = re.sub(r"\s+", " ", t).strip(" -–—_")
    return t, quals, feats


# ARTIST 'Title' - Official Video, as some labels name their videos (an apostrophe inside the title is fine:
# the closing quote is the one followed by a space, punctuation or the end)
QUOTED_RE = re.compile(r"^(?P<artist>[^'\"\u2018\u201c\u201e]*?\S)\s+['\"\u2018\u201c\u201e](?P<title>.+?)"
                       r"['\"\u2019\u201d](?=\s|$|[-\u2013\u2014|(\[:,.!?])(?P<rest>.*)$")
LEADING_QUOTED_RE = re.compile(r"^['\"\u2018\u201c\u201e](.+?)['\"\u2019\u201d](?=\s|$)")


QUOTED_NEXT_RE = re.compile(r"^\s*(?:$|[-\u2013\u2014|(\[:]|(?:feat\.?|fet\.|ft\.?|featuring)\s)", re.I)


def split_quoted(s):
    """('ARTIST', 'Title (qualifiers) feat. guests') for 'ARTIST "Title" - Official Video'; None when s isn't
    like that. After the closing quote comes a dash, a bracket, a guest or nothing (so 'Johnny 'Guitar' Watson -
    Song' isn't taken apart); what follows it is noise, a qualifier, guests, or a description, which is dropped
    ('- our second single')"""
    m = QUOTED_RE.match(s)
    if not m or SEP_RE.search(m.group("artist")) or not QUOTED_NEXT_RE.match(m.group("rest")):
        return None
    left, quals, feats = clean_title(m.group("rest").strip(" -\u2013\u2014|:"))
    left = left.strip(" -\u2013\u2014|:")
    guests = GROUP_FEAT.match(left)
    if guests:
        feats += [n for n in map(clean_person, split_people(guests.group(1))) if n]
    elif left and classify_group(left)[0] == "qual":
        quals.append(classify_group(left)[1])
    title = m.group("title").strip() + "".join(" (%s)" % q for q in quals)
    if feats:
        title += " feat. " + join_names(feats)
    return m.group("artist").strip(), title


# "(symphonic metal cover by X)": whatever stands in front of "cover" in its brackets describes the cover. Without
# brackets those words can be the song's own ("Highway To Hell cover by X"), so only the usual ones count
COVER_BY_RE = re.compile(r"(?:[(\[|]\s*(?:[\w-]+\s+){0,3}|\b(?:(?:an?|the|my|our|new|full|live|band|studio|official|"
                         r"acoustic|unplugged|instrumental|orchestral|symphonic|epic|heavy|hard|power|death|black|folk|"
                         r"metal|metalcore|rock|punk|pop|jazz|goth(?:ic)?|industrial|electro|synthwave|a\s?cappella|"
                         r"piano|guitar|bass|drum|cello|violin|harp|vocal|female|male|duet)\s+)*)"
                         r"\b(?:cover(?:ed)?(?:\s+(?:version|song))?|performed)\s+by\s+"
                         r"(?P<who>[^()\[\]|]+)[)\]]?", re.I)


def split_cover(artist, title):
    """(performer with guests, 'Title', original artist or '') for a title that says who covers it:
    'KISS', "I Was Made For Lovin' You (cover by @A & B feat. @C)" -> ("A & B feat. C", "I Was ...", "KISS").
    None when it doesn't, or when the performer it names is the artist in front anyway."""
    m = COVER_BY_RE.search(title or "")
    if not m:
        return None
    who = re.sub(r"(?<!\w)@(?=\w)", "", DASH_RE.split(m.group("who").strip())[0]).strip(" -,.")
    song = (title[:m.start()].rstrip(" -\u2013\u2014|([") + " " + title[m.end():].strip()).strip()
    main = FEAT_SPLIT.split(who, maxsplit=1)[0]
    if not who or not strip_parens(song).strip(" -\u2013\u2014|") or (artist and sim(main, artist) >= 0.8):
        return None                                 # (just "(feat. somebody)" left isn't a song)
    return who, song, (artist or "").strip()


def cover_title(song, original):
    return f"{song} ({original} Cover)" if original else f"{song} (Cover)"


def parse_stem(stem):
    """(artist or None, title) from a file name or a video's title. In 'ORIGINAL - Title (cover by PERFORMER)'
    the artist is the performer, and the original goes into the title: 'Title (ORIGINAL Cover)'"""
    artist, title = _parse_stem(stem)
    cover = split_cover(artist, title)
    return (cover[0], cover_title(cover[1], cover[2])) if cover else (artist, title)


def _parse_stem(stem):
    s = strip_symbols(YTID_RE.sub("", stem))
    if " " not in s and "_" in s:
        s = s.replace("_", " ")
    quoted = split_quoted(s)
    if quoted:
        return quoted
    m = SEP_RE.search(s)
    if m and m.start() > 0:
        # 'Ayreon - "The Day That the World Breaks Down" (Official Video)': without the quotes
        return s[:m.start()].strip(), LEADING_QUOTED_RE.sub(r"\1", s[m.end():].strip())
    return None, s


def make_hint(artist_str, title_raw, extra_feats=()):
    base, quals, tfeats = clean_title(title_raw or "")
    mains, feats = [], []
    if artist_str:
        parts = FEAT_SPLIT.split(artist_str.strip(), maxsplit=1)
        mains = [parts[0].strip()] if parts[0].strip() else []
        if len(parts) == 2:
            feats = [n for n in map(clean_person, split_people(parts[1])) if n]
    for f in list(extra_feats) + tfeats:
        if f not in feats and f not in mains:
            feats.append(f)
    artists = []
    for x in ([artist_str] if artist_str else []) + mains + feats:
        if x and x not in artists:
            artists.append(x)
    return {"artist_str": artist_str, "mains": mains, "feats": feats,
            "artists": artists, "base": base, "core": strip_parens(base) or base,
            "quals": quals}


def _groups(title):
    return re.findall(r"[\(\[]([^\(\)\[\]]+)[\)\]]", title or "")


GENERIC_VERSION = {"version", "mix", "edit", "remix", "rmx", "rework", "cover"}


def version_marks(title):
    """{'remix'}, {'live'}, {'instrumental'} ... found in a title's brackets;
    'version*' for anything else that calls itself a version/mix/edit."""
    marks = set()
    for g in _groups(title):
        if NEUTRAL_VERSION_RE.match(g.strip()):
            continue
        ws = set(_words(g))
        m = ws & VERSION_WORDS
        if not m and ws & GENERIC_VERSION:
            m = {"version*"}
        marks |= m
    return marks


def wanted_marks(h):
    if not h:
        return set()
    ws = set(_words(" ".join(h["quals"]) + " " + h["base"]))
    return (ws & VERSION_WORDS) | ({"version*"} if ws & GENERIC_VERSION else set())


def mb_clean_title(t):
    """Drop '(official music video)', '(single version)', '(remastered)' ..."""
    def repl(m):
        g = m.group(1).strip()
        if NEUTRAL_VERSION_RE.match(g) or classify_group(g)[0] == "junk":
            return ""
        return m.group(0)
    return re.sub(r"\s*[\(\[]([^\(\)\[\]]+)[\)\]]", repl, t or "").strip()


def _tokens(s):
    s = unicodedata.normalize("NFKD", s or "")
    s = "".join(ch for ch in s if not unicodedata.combining(ch)).casefold().replace("&", " and ")
    return re.findall(r"\w+", "".join(FOLD_MAP.get(ch, ch) for ch in s))


def prefix_match(a, b):
    """One name is the other's first word(s): Tarja / Tarja Turunen."""
    ta, tb = _tokens(a), _tokens(b)
    ta, tb = (ta[1:] if ta[:1] == ["the"] else ta), (tb[1:] if tb[:1] == ["the"] else tb)
    if not ta or not tb:
        return False
    short, longer = (ta, tb) if len(ta) <= len(tb) else (tb, ta)
    return longer[:len(short)] == short and len("".join(short)) >= 4


def name_match(a, b):
    fa, fb = fold(a), fold(b)
    if not fa or not fb:
        return False
    if fa == fb or prefix_match(a, b):
        return True
    return difflib.SequenceMatcher(None, fa, fb).ratio() >= 0.85


def merge_hint_feats(credits, h, aliases_of=None):
    """Your file name's guests win: missing ones are added, and when none of
    them is credited on MusicBrainz (other language version...), MusicBrainz'
    guests are replaced by yours. aliases_of(mbid) -> other names of an artist
    (HarpTwins = Camille and Kennerly)."""
    hf = [f for f in (h or {}).get("feats") or [] if f]
    if not hf:
        return credits

    def credited(f, cr):
        if name_match(f, cr["name"]):
            return True
        return bool(aliases_of and cr.get("mbid")
                    and any(name_match(f, a) for a in aliases_of(cr["mbid"])))

    out = [dict(cr) for cr in credits]
    if not any(credited(f, cr) for f in hf for cr in out):
        out = [cr for cr in out if not cr["feat"]]
    missing = [f for f in hf if not any(credited(f, cr) for cr in out)]
    if not missing or not out:
        return out
    if not any(cr["feat"] for cr in out):
        out[-1]["join"] = " feat. "
    else:
        out[-1]["join"] = " & " if len(missing) == 1 else ", "
    for i, f in enumerate(missing):
        join = "" if i == len(missing) - 1 else (" & " if i == len(missing) - 2 else ", ")
        out.append({"name": f, "mbid": None, "feat": True, "join": join})
    return out


# ------------------------------------------------------------ probing --

def ffprobe(path, timeout=300):
    r = subprocess.run(
        [FFPROBE, "-v", "error", "-print_format", "json",
         "-show_format", "-show_streams", str(path)],
        capture_output=True, text=True, errors="replace", timeout=timeout)
    if r.returncode != 0:
        raise ProbeError(r.stderr.strip() or f"ffprobe exit {r.returncode}")
    return json.loads(r.stdout)


def analyze(info):
    streams = info.get("streams", [])
    vids = [s for s in streams
            if s.get("codec_type") == "video"
            and not s.get("disposition", {}).get("attached_pic")
            and s.get("codec_name") not in ("mjpeg", "png", "bmp", "gif")]
    subs, dropped = [], 0
    for s in streams:
        if s.get("codec_type") != "subtitle":
            continue
        c = s.get("codec_name") or ""
        if c in MKV_SUB_COPY:
            subs.append([s["index"], "copy"])
        elif c in SUB_TO_SRT:
            subs.append([s["index"], "srt"])
        else:
            dropped += 1
    fmt = info.get("format", {})
    tags = {k.lower(): v for k, v in (fmt.get("tags") or {}).items()}
    dur = None
    try:
        dur = float(fmt.get("duration"))
    except (TypeError, ValueError):
        pass
    a = {"vidx": None, "codec": None, "hdr": False, "duration": dur,
         "n_audio": sum(1 for s in streams if s.get("codec_type") == "audio"),
         "subs": subs, "dropped_subs": dropped, "tags": tags}
    if vids:
        v = max(vids, key=lambda s: (s.get("width") or 0) * (s.get("height") or 0))
        a.update(vidx=v["index"], codec=v.get("codec_name"),
                 hdr=v.get("color_transfer") in HDR_TRANSFERS)
        if not dur:
            try:
                a["duration"] = float(v.get("duration"))
            except (TypeError, ValueError):
                pass
    return a


def read_nfo(path):
    """-> (raw text, mvtag meta or None, foreign info or None)"""
    try:
        raw = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None, None, None
    m = re.search(r"<!--\s*mvtag\s+(\{.*?\})\s*-->", raw, re.S)
    if m:
        try:
            return raw, json.loads(m.group(1)), None
        except ValueError:
            pass
    try:
        root = ET.fromstring(raw[raw.find("<"):])
        if root.tag == "musicvideo":
            return raw, None, {
                "title": (root.findtext("title") or "").strip(),
                "artists": [a.text.strip() for a in root.findall("artist") if a.text],
                "album": (root.findtext("album") or "").strip(),
                "year": (root.findtext("year") or "").strip()}
    except ET.ParseError:
        pass
    return raw, None, None


# ------------------------------------------------------------ network --

class Web:
    def __init__(self, cachedir, ua, offline):
        self.dir = cachedir / "http"
        self.dir.mkdir(parents=True, exist_ok=True)
        self.ua, self.offline, self.last = ua, offline, {}

    def _file(self, key):
        return self.dir / (hashlib.sha1(key.encode()).hexdigest() + ".json")

    def _throttle(self, host, interval):
        wait = self.last.get(host, 0) + interval - time.monotonic()
        if wait > 0:
            time.sleep(wait)
        self.last[host] = time.monotonic()

    def json(self, url, interval, data=None, cache_key=None, cache_if=None):
        f = self._file(cache_key or url)
        if f.exists():
            try:
                return json.loads(f.read_text())
            except ValueError:
                pass
        if self.offline:
            raise NetError("not cached and --offline")
        host = urllib.parse.urlsplit(url).hostname
        body = urllib.parse.urlencode(data).encode() if data else None
        err = None
        for attempt in range(4):
            self._throttle(host, interval)
            req = urllib.request.Request(url, data=body, headers={
                "User-Agent": self.ua, "Accept": "application/json"})
            try:
                with urllib.request.urlopen(req, timeout=30) as r:
                    result = json.loads(r.read().decode("utf-8"))
                break
            except urllib.error.HTTPError as e:
                if e.code == 404:
                    result = None
                    break
                if e.code in (429, 500, 502, 503, 504):
                    err = f"HTTP {e.code}"
                    time.sleep(3 * (attempt + 1))
                    continue
                try:
                    detail = e.read().decode("utf-8", "replace")[:200]
                except OSError:
                    detail = ""
                raise NetError(f"{host}: HTTP {e.code} {detail}")
            except (urllib.error.URLError, OSError, ValueError) as e:
                err = str(e)
                time.sleep(2 * (attempt + 1))
        else:
            raise NetError(f"{host}: giving up ({err})")
        if cache_if is None or cache_if(result):
            f.write_text(json.dumps(result))
        return result

    def download(self, url, dest, interval=0.5):
        """True = got it, False = the server says there is none (404),
        None = couldn't reach it right now (worth trying again another time)."""
        if self.offline:
            return None
        host = urllib.parse.urlsplit(url).hostname
        part = dest.with_name(dest.name + ".part")
        err = None
        for attempt in range(3):
            self._throttle(host, interval)
            req = urllib.request.Request(url, headers={"User-Agent": self.ua})
            try:
                with urllib.request.urlopen(req, timeout=60) as r, open(part, "wb") as fo:
                    shutil.copyfileobj(r, fo)
                if part.stat().st_size > 0:
                    os.replace(part, dest)
                    return True
                err = "empty file"
            except urllib.error.HTTPError as e:
                if e.code == 404:
                    part.unlink(missing_ok=True)
                    return False
                err = f"HTTP {e.code}"
            except (urllib.error.URLError, OSError, http.client.HTTPException) as e:
                err = str(getattr(e, "reason", None) or e)
            part.unlink(missing_ok=True)
            if attempt < 2:
                time.sleep(3 * (attempt + 1))
        log(f"  warning: {url}: {err} (3 tries)")
        return None


# -------------------------------------------------------------- context --

class Ctx:
    def __init__(self, cfg, args, web, akeys, state):
        self.cfg, self.args, self.web, self.akeys, self.state = cfg, args, web, akeys, state
        self.aliases = {fold(k): v for k, v in cfg["aliases"].items()}
        for v in cfg["aliases"].values():
            self.aliases.setdefault(fold(v), v)
        self.follow = {fold(x) for x in cfg["follow"]}
        self.never = {fold(x) for x in cfg["never"]}
        self.overrides = cfg["files"]
        self.titles = {fold(k): v for k, v in cfg["titles"].items()}
        self.excl = [e.strip("/").casefold() for e in cfg["exclude"]]
        self.fpcalc = shutil.which("fpcalc")
        self.mbid_of = {}       # fold(artist name) -> MusicBrainz id, from all clips

    def excluded(self, rel):
        r = rel.casefold()
        return any(r == e or r.startswith(e + "/") for e in self.excl)

    # --- MusicBrainz
    def mb(self, path, params):
        url = MB_API + path + "?" + urllib.parse.urlencode({**params, "fmt": "json"})
        return self.web.json(url, 1.05)

    def mb_search(self, query):
        return (self.mb("recording", {"query": query, "limit": 25}) or {}).get("recordings") or []

    def mb_recording(self, rid):
        return self.mb(f"recording/{rid}", {"inc": "artists+releases+release-groups"})

    def artist_info(self, mbid):
        if not mbid:
            return None
        try:
            return self.mb(f"artist/{mbid}", {"inc": "aliases+genres"})
        except NetError:
            return None

    def genres(self, mbid):
        info = self.artist_info(mbid) or {}
        gs = sorted(info.get("genres") or [], key=lambda g: -(g.get("count") or 0))
        return [g["name"].title() for g in gs[:2] if g.get("name")]

    def display_name(self, art, credited, hint_names):
        name = art.get("name") or credited or "?"
        if self.cfg["script"] == "original" or is_latin(name):
            return name
        if credited and is_latin(credited):
            return credited
        info = self.artist_info(art.get("id")) or {}
        cands = [a for a in info.get("aliases") or [] if is_latin(a.get("name", ""))]
        for a in cands:
            if any(sim(a["name"], h) >= 0.85 for h in hint_names):
                return a["name"]
        for a in cands:
            if a.get("primary") and (a.get("locale") or "").startswith("en"):
                return a["name"]
        for a in cands:
            if a.get("primary"):
                return a["name"]
        if cands:
            return cands[0]["name"]
        for h in hint_names:
            if sim(name, h) >= 0.8:
                return smart_case(h)
        return name

    # --- AcoustID
    def fingerprint(self, c, path):
        fc = c["fcache"]
        if "fp" in fc:
            return fc["fp"]
        try:
            r = subprocess.run([self.fpcalc, "-json", "-length", "120", str(path)],
                               capture_output=True, text=True, timeout=600)
            d = json.loads(r.stdout) if r.returncode == 0 else None
            fc["fp"] = [d["duration"], d["fingerprint"]] if d else None
        except (subprocess.TimeoutExpired, ValueError, KeyError):
            fc["fp"] = None
        return fc["fp"]

    def acoustid(self, c, path, hints):
        if not self.akeys or self.args.no_acoustid:
            return None
        if not self.fpcalc:
            warn_once("fpcalc", "fpcalc not found, AcoustID disabled "
                      "(emerge media-libs/chromaprint with USE=tools)")
            return None
        fp = self.fingerprint(c, path)
        if not fp:
            return None
        params = {"client": self.akeys["client"], "format": "json",
                  "meta": "recordings releasegroups compress",
                  "duration": str(int(fp[0])), "fingerprint": fp[1]}
        if self.akeys.get("user"):
            params["user"] = self.akeys["user"]
        data = self.web.json(
            ACOUSTID_API, 0.34, data=params,
            cache_key="acoustid:" + hashlib.sha1(fp[1].encode()).hexdigest(),
            cache_if=lambda d: isinstance(d, dict) and d.get("status") == "ok")
        if not data or data.get("status") != "ok":
            return None
        h_names = [x for h in hints for x in h["artists"]]
        h_titles = [h["base"] for h in hints if h["base"]]
        best = None
        for res in data.get("results") or []:
            sc = res.get("score") or 0
            if sc < 0.5:
                continue
            for rec in res.get("recordings") or []:
                arts = rec.get("artists") or []
                if not rec.get("title") or not arts:
                    continue
                credit = "".join(a.get("name", "") + a.get("joinphrase", "") for a in arts)
                names = [credit] + [a.get("name", "") for a in arts]
                ts = max((max(sim(t, rec["title"]), sim(t, strip_parens(rec["title"])))
                          for t in h_titles), default=None)
                as_ = max((sim(x, n) for x in h_names for n in names), default=None)
                alb = any(g.get("type") == "Album" and not g.get("secondarytypes")
                          for g in rec.get("releasegroups") or [])
                rank = sc * 2 + (ts or 0) + (as_ or 0) + (0.3 if alb else 0)
                if best is None or rank > best[0]:
                    best = (rank, sc, ts, as_, rec["id"], f"{credit} - {rec['title']}")
        if not best:
            return None
        _, sc, ts, as_, rid, what = best
        if as_ is not None:
            verdict = "ok" if as_ >= 0.6 else "conflict"
            if verdict == "ok" and ts is not None and ts < 0.5 and sc < 0.9:
                verdict = "conflict"      # same artist, other song (Herzblut / A fond le coeur)
        elif sc >= 0.85 or (ts is not None and ts >= 0.7 and sc >= 0.6):
            verdict = "ok"
        else:
            return None
        return verdict, rid, sc, what


# ------------------------------------------------------ identification --

def evaluate(rec, h):
    t = rec.get("title") or ""
    ts = max(sim(h["base"], t), sim(h["base"], strip_parens(t)),
             sim(h.get("core") or h["base"], strip_parens(t)))
    if ts < 0.85:
        return None
    ac = rec.get("artist-credit") or []
    names = [x for c in ac for x in (c.get("name"), (c.get("artist") or {}).get("name")) if x]
    names.append("".join((c.get("name") or "") + (c.get("joinphrase") or "") for c in ac))
    as_ = max((max(sim(x, n), 0.8 if prefix_match(x, n) else 0) for x in h["artists"] for n in names),
              default=0)
    if as_ < 0.75:
        return None
    rels = rec.get("releases") or []
    off = [r for r in rels if (r.get("status") or "Official") == "Official"]
    types = [((r.get("release-group") or {}).get("primary-type"),
              (r.get("release-group") or {}).get("secondary-types") or []) for r in off]
    bonus = 0.0
    if any(pt == "Album" and not st for pt, st in types):
        bonus += 0.3
    elif any(pt in ("Single", "EP") and not st for pt, st in types):
        bonus += 0.15
    if not rels:
        bonus -= 0.3
    live_wanted = any("live" in q.casefold() for q in h["quals"])
    all_live = bool(off) and all(is_live_release(r) for r in off)
    if all_live and not live_wanted:
        bonus -= 0.3
    elif live_wanted and not all_live:
        bonus -= 0.1
    if rec.get("video"):
        bonus -= 0.05
    # a remix / instrumental / electro version you didn't ask for
    if version_marks(t) - wanted_marks(h):
        bonus -= 0.5
    # the guests from your file name are credited on this recording
    if h["feats"]:
        credited = names[:-1]
        hit = sum(1 for f in h["feats"] if any(name_match(f, n) for n in credited))
        bonus += 0.3 * hit / len(h["feats"])
    date = re.sub(r"\D", "", rec.get("first-release-date") or "")[:8].ljust(8, "9")
    return (round(ts * 2 + as_ + bonus, 4), -int(date))


def mb_text_match(ctx, h):
    if not h["base"] or not h["artists"]:
        return None
    titles = list(dict.fromkeys([h["base"], h.get("core") or h["base"]]))
    qs = [f"recording:{lq_phrase(t)} AND artist:{lq_phrase(a)}"
          for t in titles for a in h["artists"]]
    main = h["mains"][0] if h["mains"] else h["artists"][0]
    qs.append(f"recording:({lq_words(titles[-1])}) AND artist:({lq_words(main)})")
    for q in dict.fromkeys(qs):
        best = None
        for rec in ctx.mb_search(q):
            ev = evaluate(rec, h)
            if ev and (best is None or ev > best[0]):
                best = (ev, rec)
        if best:
            return best[1]
    return None


LIVE_TITLE_RE = re.compile(r"\b(live|tour|concert|unplugged|bootleg)\b", re.I)
VA_MBID = "89ad4ac3-39f7-470e-963a-56509c546377"


def _rg(r):
    return r.get("release-group") or {}


def is_live_release(r):
    return ("Live" in (_rg(r).get("secondary-types") or [])
            or bool(LIVE_TITLE_RE.search(_rg(r).get("title") or r.get("title") or "")))


def is_va_release(r):
    return any((c.get("artist") or {}).get("id") == VA_MBID or c.get("name") == "Various Artists"
               for c in r.get("artist-credit") or [])


def release_choice(rec, base_title):
    rels = rec.get("releases") or []
    off = [r for r in rels if (r.get("status") or "Official") == "Official"] or rels
    off = [r for r in off if not is_live_release(r) and not is_va_release(r)] or off
    rg = _rg

    def when(r):
        return r.get("date") or "9999"

    def sec(r):
        return set(rg(r).get("secondary-types") or [])

    album = None
    tiers = [lambda r: rg(r).get("primary-type") == "Album" and not sec(r),
             lambda r: rg(r).get("primary-type") == "Album" and sec(r) <= {"Soundtrack"},
             lambda r: rg(r).get("primary-type") == "EP" and not sec(r),
             lambda r: rg(r).get("primary-type") == "Single" and not sec(r)]
    for tier in tiers:
        pool = [r for r in off if tier(r)]
        if pool:
            album = min(pool, key=when)
            break
    if album is None and off:
        album = min(off, key=when)
    singles = [r for r in off if rg(r).get("primary-type") == "Single"
               and sim(strip_parens(rg(r).get("title") or r.get("title") or ""),
                       strip_parens(base_title)) >= 0.85]
    single = min(singles, key=when) if singles else None
    return album, single


def mb_credits(ctx, ac, hint_names):
    out, featmode = [], False
    for c in ac:
        art = c.get("artist") or {}
        out.append({"name": ctx.display_name(art, c.get("name"), hint_names),
                    "mbid": art.get("id"), "join": c.get("joinphrase") or "",
                    "feat": featmode})
        if FEAT_JOIN.search(c.get("joinphrase") or ""):
            featmode = True
    return out


def local_credits(mains, feats):
    out = []
    for i, n in enumerate(mains):
        last = i == len(mains) - 1
        out.append({"name": n, "mbid": None, "feat": False,
                    "join": (" feat. " if feats else "") if last else ", "})
    for i, n in enumerate(feats):
        join = "" if i == len(feats) - 1 else (" & " if i == len(feats) - 2 else ", ")
        out.append({"name": n, "mbid": None, "feat": True, "join": join})
    return out


def _studio(rec):
    return any((r.get("status") or "Official") == "Official"
               and not (r.get("release-group") or {}).get("secondary-types")
               for r in rec.get("releases") or [])


def song_recordings(ctx, rec, h):
    """The chosen recording plus the artist's other plain recordings of the same
    song - a single search result often misses the original album."""
    recs = [rec]
    title = mb_clean_title(rec.get("title") or "")
    ac = rec.get("artist-credit") or []
    arid = ((ac[0] if ac else {}).get("artist") or {}).get("id")
    if not arid or not title or version_marks(title) or "live" in wanted_marks(h):
        return recs
    try:
        data = ctx.mb("recording", {"query": f"arid:{arid} AND recording:"
                                             f"{lq_phrase(strip_parens(title) or title)}",
                                    "limit": 100})
    except NetError:
        return recs
    for r in (data or {}).get("recordings") or []:
        t = mb_clean_title(r.get("title") or "")
        if r.get("id") != rec.get("id") and fold(t) == fold(title) and not version_marks(t):
            recs.append(r)
    return recs


def apply_recording(ctx, c, rec, status, h):
    hint_names = h["artists"] if h else []
    def aliases_of(mbid):
        return [a.get("name", "") for a in (ctx.artist_info(mbid) or {}).get("aliases") or []]

    c["credits"] = merge_hint_feats(mb_credits(ctx, rec.get("artist-credit") or [], hint_names),
                                    h, aliases_of)
    title = mb_clean_title(rec.get("title") or "") or (h["base"] if h else c["stem"])
    # Japanese & co. can't be transliterated here - keep your file name's title then
    # (Cyrillic is kept and transliterated on output, the original goes to the description)
    if (ctx.cfg["script"] == "latin" and not is_latin(title) and not has_cyrillic(title)
            and h and h["base"] and is_latin(h["base"])):
        title = h["base"]
    quals = list(h["quals"]) if h else []
    if h:   # "(from DVD)", "(Stay Home Fan Version)" ... that MusicBrainz' title lacks
        for g in _groups(h["base"]):
            if fold(g) and fold(g) not in fold(title):
                quals.append(smart_case(g.strip()))
    # your "(Volbeat Acoustic Cover)" replaces MusicBrainz' "(acoustic version)"
    for g in _groups(title):
        gw = set(_words(g)) & (VERSION_WORDS | QUALIFIERS)
        if gw and any(gw & set(_words(q)) for q in quals):
            title = re.sub(r"\s*[\(\[]" + re.escape(g) + r"[\)\]]", "", title).strip()
    # "Gurenge (Gurenge METAL COVER)" -> "Gurenge (Metal Cover)"
    tw = {fold(w) for w in title.split()}
    c["quals"] = []
    for q in quals:
        kept = [w for w in q.split() if fold(w) not in tw]
        if any(fold(w) for w in kept):
            c["quals"].append(smart_case(" ".join(kept).strip(" ,-")))
    c["base_title"] = title
    c["alt_title"] = ""
    if has_cyrillic(title) and h and h["mains"]:
        mine = (h.get("core") or strip_parens(h["base"]) or "").strip()
        if mine and is_latin(mine) and sim(mine, translit(strip_parens(title) or title)) < 0.75:
            c["alt_title"] = mine

    recs = song_recordings(ctx, rec, h)
    album, single = release_choice({"releases": [x for r in recs for x in r.get("releases") or []]},
                                   title)
    ag = (album or {}).get("release-group") or {}
    c["album"] = ag.get("title") or (album or {}).get("title") or ""
    c["album_rg"] = ag.get("id")
    c["single_rg"] = ((single or {}).get("release-group") or {}).get("id")
    dates = sorted(r["first-release-date"] for r in recs
                   if r.get("first-release-date") and (_studio(r) or r is rec))
    date = (dates[0] if dates else "") or (album or {}).get("date") or ""
    c["date"] = date
    c["year"] = date[:4] if re.match(r"\d{4}", date) else ""
    c["rec_id"] = rec.get("id")
    c["status"] = status


def apply_local(c, h, status):
    c["status"] = status
    if not h or not h["mains"]:
        c["status"] = "unknown"
        c["credits"] = []
        c["base_title"] = h["base"] if h and h["base"] else c["stem"]
        return
    c["credits"] = local_credits(h["mains"], h["feats"])
    c["base_title"] = h["base"] or c["stem"]
    c["quals"] = h["quals"]
    tags = c["probe"]["tags"]
    if tags.get("artist") and sim(tags["artist"], h["mains"][0]) >= 0.8:
        c["album"] = tags.get("album", "")
        m = re.match(r"((?:19|20)\d\d)", tags.get("date", ""))
        c["year"] = m.group(1) if m else ""


def apply_meta(c, m):
    for k in ("credits", "base_title", "alt_title", "quals", "album", "album_rg", "single_rg",
              "year", "date", "genres", "also"):
        if k in m:
            c[k] = m[k]
    c["rec_id"] = m.get("recording")
    c["status"] = m.get("status") or "local"
    c["remembered"] = True


def hints_for(c, ov):
    hs = []
    if ov.get("artist") or ov.get("title"):
        fa, ft = parse_stem(c["stem"])
        hs.append(make_hint(ov.get("artist") or fa, ov.get("title") or ft))
    fn = c.get("foreign_nfo")
    if fn and fn.get("title"):
        arts = fn.get("artists") or []
        hs.append(make_hint(arts[0] if arts else None, fn["title"], arts[1:]))
    a, t = parse_stem(c["stem"])
    hs.append(make_hint(a, t))
    tags = c["probe"]["tags"]
    if tags.get("title"):
        hs.append(make_hint(tags.get("artist"), tags["title"]))
    out, seen = [], set()
    for h in hs:
        key = (fold(h["artist_str"] or ""), fold(h["base"]))
        if key not in seen and h["base"]:
            seen.add(key)
            out.append(h)
    return out


def identify(ctx, c, path):
    ov = ctx.overrides.get(c["rel"]) or {}
    if ov.get("skip"):
        c["status"] = "skip"
        return
    try:
        if ov.get("recording"):
            rec = ctx.mb_recording(ov["recording"])
            if rec:
                apply_recording(ctx, c, rec, "override", (hints_for(c, ov) or [None])[0])
                return
        if c.get("meta") and not ctx.args.refresh and not ov:
            apply_meta(c, c["meta"])
            return
        hints = hints_for(c, ov)
        main_hint = next((h for h in hints if h["mains"]), hints[0] if hints else None)
        if ov.get("local"):
            apply_local(c, main_hint, "override")
            return
        url = source_url(c)
        if url:
            rec = mb_by_url(ctx, url, main_hint)
            if rec:
                apply_recording(ctx, c, rec, "musicbrainz", main_hint)
                c["note"] = "MusicBrainz links this video to the recording"
                return
        for h in hints:
            if h["mains"]:
                rec = mb_text_match(ctx, h)
                if rec:
                    apply_recording(ctx, c, rec, "musicbrainz", h)
                    return
        res = ctx.acoustid(c, path, [h for h in hints if h["mains"]] or hints)
        if res:
            verdict, rid, score, what = res
            if verdict == "ok":
                rec = ctx.mb_recording(rid)
                if rec:
                    apply_recording(ctx, c, rec, "acoustid", main_hint)
                    c["note"] = f"AcoustID score {score:.2f}"
                    return
            else:
                c["note"] = f"AcoustID thinks this is: {what} (score {score:.2f})"
                apply_local(c, main_hint, "conflict")
                return
        apply_local(c, main_hint, "override" if ov.get("artist") or ov.get("title") else "local")
    except NetError as e:
        c["status"] = "error"
        c["note"] = str(e)


YT_ID_RE = re.compile(r"(?:youtube\.com/(?:watch\?(?:.*&)?v=|shorts/|embed/|live/)|youtu\.be/)([\w-]{11})")

NFO_YT_RE = re.compile(r'<uniqueid\b[^>]*\btype="youtube"[^>]*>\s*([\w-]{11})\s*</uniqueid>')


def source_url(c):
    """The web address a clip came from, if its tags carry one (mvget writes it)."""
    tags = c["probe"]["tags"]
    for k in ("purl", "comment", "url"):
        v = (tags.get(k) or "").strip()
        if v.startswith(("http://", "https://")):
            return v
    return ""


def mb_by_url(ctx, url, hint):
    """MusicBrainz links many official videos to their recording - ask by address."""
    m = YT_ID_RE.search(url)
    forms = ([f"https://www.youtube.com/watch?v={m.group(1)}"] if m else []) + [url]
    for u in dict.fromkeys(forms):
        res = ctx.web.json(MB_API + "url?" + urllib.parse.urlencode(
            {"resource": u, "inc": "recording-rels", "fmt": "json"}), 1.05,
            cache_if=lambda r: r is not None)
        rids = [r["recording"]["id"] for r in (res or {}).get("relations") or []
                if (r.get("recording") or {}).get("id")]
        recs = [x for x in (ctx.mb_recording(rid) for rid in list(dict.fromkeys(rids))[:4]) if x]
        if recs:
            if hint and len(recs) > 1:
                scored = [(evaluate(x, hint) or (-9,), x) for x in recs]
                return max(scored, key=lambda t: t[0])[1]
            return recs[0]
    return None


def retry_artist(ctx, c):
    """Whose songs a second try would search for this clip (None = no second try)."""
    ov = ctx.overrides.get(c["rel"]) or {}
    if c.get("remembered") or ov.get("local") or ov.get("recording"):
        return None
    h = next((h for h in hints_for(c, ov) if h["mains"] and h["base"]), None)
    return h["mains"][0] if h else None


def second_chance(ctx, c, mbids):
    """For clips found nowhere: search only that artist's recordings, with the
    title's words and the title written as one word."""
    ov = ctx.overrides.get(c["rel"]) or {}
    if c.get("remembered") or ov.get("local") or ov.get("recording"):
        return False
    hints = [h for h in hints_for(c, ov) if h["mains"] and h["base"]]
    for h in hints:
        arid = None
        for a in h["mains"]:
            a = ctx.aliases.get(fold(a), a)
            arid = mbids.get(fold(a)) or next((v for k, v in mbids.items()
                                               if prefix_match(a, k) and len(k) >= 4), None)
            if arid:
                break
        if not arid:
            continue
        base = h.get("core") or strip_parens(h["base"]) or h["base"]
        words = [w for w in re.findall(r"\w+", base) if len(w) > 1]
        if not words:
            continue
        terms = " OR ".join(dict.fromkeys([lq_words(w) for w in words] + ["".join(words)]))
        try:
            recs = (ctx.mb("recording", {"query": f"arid:{arid} AND recording:({terms})",
                                         "limit": 100}) or {}).get("recordings") or []
        except NetError:
            return False
        best = None
        for rec in recs:
            ev = evaluate(rec, h)
            if ev and (best is None or ev > best[0]):
                best = (ev, rec)
        if best:
            was = c.get("note") or ""
            apply_recording(ctx, c, best[1], "musicbrainz", h)
            c["note"] = "Found by searching only this artist's songs" + (
                f" (AcoustID had suggested: {was.split(': ', 1)[-1]})" if was.startswith("AcoustID") else "")
            return True
    return False


def apply_file_overrides(ctx, c):
    ov = ctx.overrides.get(c["rel"]) or {}
    if c["status"] in ("skip", "error"):
        return
    if ov.get("also"):
        c["also"] = [ov["also"]] if isinstance(ov["also"], str) else list(ov["also"])
    if ov.get("album"):
        c["album"] = str(ov["album"])
    if ov.get("year"):
        c["year"] = str(ov["year"])[:4]
        if not (c.get("date") or "").startswith(c["year"]):
            c["date"] = c["year"]
    if ov.get("genre"):
        g = ov["genre"]
        c["genres"] = [g] if isinstance(g, str) else [str(x) for x in g]


def quick_local(ctx, c):
    """No network: for clips outside a --match/--limit selection (counts only)."""
    if c.get("meta") and not ctx.args.refresh:
        apply_meta(c, c["meta"])
        return
    hints = hints_for(c, ctx.overrides.get(c["rel"]) or {})
    apply_local(c, next((h for h in hints if h["mains"]), None), "local")


# ------------------------------------------------------------ planning --

def canonicalize(ctx, clips):
    mb_names, local = {}, {}
    for c in clips:
        for cr in c.get("credits") or []:
            k = fold(cr["name"])
            if cr.get("mbid"):
                mb_names.setdefault(k, cr["name"])
            else:
                local.setdefault(k, {}).setdefault(cr["name"], 0)
                local[k][cr["name"]] += 1

    best_local = {}
    for k, spell in local.items():
        mixed = {s: n for s, n in spell.items() if not (s.isupper() or s.islower())}
        pool = mixed or spell
        s = max(sorted(pool), key=lambda x: pool[x])
        if s.isupper() and sum(ch.isalpha() for ch in s) > 4:
            s = smart_case(s)
        best_local[k] = s

    # near-identical to a MusicBrainz name ("Theater of Tragedy")
    fuzzy = {}
    for k in local:
        if k in mb_names or k in ctx.aliases or len(k) < 6:
            continue
        best = max(((difflib.SequenceMatcher(None, k, mk).ratio(), mv)
                    for mk, mv in mb_names.items()), default=(0, None))
        if best[0] >= 0.9:
            fuzzy[k] = best[1]

    merges = {}
    for c in clips:
        for cr in c.get("credits") or []:
            k, old = fold(cr["name"]), cr["name"]
            new = (ctx.aliases.get(k) or mb_names.get(k) or fuzzy.get(k)
                   or best_local.get(k) or old)
            if new != old:
                merges[(old, new)] = merges.get((old, new), 0) + 1
                cr["name"] = new
    ctx.mbid_of.update(known_mbids(clips))
    return merges


def known_mbids(clips):
    out = {}
    for c in clips:
        for cr in c.get("credits") or []:
            if cr.get("mbid"):
                out.setdefault(fold(cr["name"]), cr["mbid"])
    return out


def split_known(ctx, clips):
    """'POPPY, AMY LEE, COURTNEY LAPLANTE' (from a file name) -> three artists,
    but only when one of the pieces is an artist known from elsewhere."""
    known = set(ctx.follow) | set(ctx.aliases)
    for c in clips:
        for cr in c.get("credits") or []:
            if not re.search(r",|\s&\s|\sand\s", cr["name"]):
                known.add(fold(cr["name"]))
    for c in clips:
        out, changed = [], False
        for cr in c.get("credits") or []:
            pieces = split_people(cr["name"]) if not cr.get("mbid") else [cr["name"]]
            if len(pieces) > 1 and any(fold(p) in known for p in pieces):
                for i, p in enumerate(pieces):
                    out.append({"name": p, "mbid": None, "feat": cr["feat"],
                                "join": ", " if i < len(pieces) - 1 else cr.get("join", "")})
                changed = True
            else:
                out.append(cr)
        if changed:
            c["credits"] = out


def main_counts(clips):
    counts = {}
    for c in clips:
        if c["status"] in ("skip", "error"):
            continue
        for k in {fold(cr["name"]) for cr in c.get("credits") or [] if not cr["feat"]}:
            counts[k] = counts.get(k, 0) + 1
    return counts


def build_nfo(c, p):
    root = ET.Element("musicvideo")
    ET.SubElement(root, "title").text = p["title"]
    for a in p["home"]:
        ET.SubElement(root, "artist").text = a
    if p.get("album"):
        ET.SubElement(root, "album").text = p["album"]
    if c.get("year"):
        ET.SubElement(root, "year").text = c["year"]
    if len(c.get("date") or "") == 10:
        ET.SubElement(root, "premiered").text = c["date"]
    for g in p["genres"]:
        ET.SubElement(root, "genre").text = g
    if p["plot"]:
        ET.SubElement(root, "plot").text = p["plot"]
    meta = {"v": 1, "status": c["status"], "recording": c.get("rec_id"),
            "credits": c["credits"], "base_title": c.get("base_title"),
            "quals": c.get("quals") or [], "album": c.get("album") or "",
            "album_rg": c.get("album_rg"), "single_rg": c.get("single_rg"),
            "year": c.get("year") or "", "date": c.get("date") or "",
            "genres": p["genres"], "also": c.get("also") or []}
    if c.get("alt_title"):
        meta["alt_title"] = c["alt_title"]
    # its video on YouTube, from the file's tags or an earlier .nfo: Kodi keeps it as the clip's unique id
    video = YT_ID_RE.search(source_url(c)) or NFO_YT_RE.search(c.get("nfo_text") or "")
    if video:
        ET.SubElement(root, "uniqueid", type="youtube", default="true").text = video.group(1)
    blob = json.dumps(meta, ensure_ascii=False, sort_keys=True).replace("--", "-\\u002d")
    root.append(ET.Comment(f" mvtag {blob} "))
    ET.indent(root, "  ")
    return ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
            + ET.tostring(root, encoding="unicode") + "\n")


def plan_clip(ctx, c, counts):
    p = {"remux": c["ext"] != ".mkv", "stem": c["stem"], "home": [], "title": "",
         "nfo": None, "tags": {}, "genres": [], "plot": "", "actions": [],
         "thumb_rg": None, "poster_rg": None}
    if c["status"] in ("skip", "error") or c["probe"]["vidx"] is None:
        p["remux"] = False
        return p
    credits = c.get("credits") or []
    if not credits:
        p["title"] = c.get("base_title") or c["stem"]
        return p
    keys = [fold(x["name"]) for x in credits]
    mc, tk = ctx.cfg["min_clips"], ctx.cfg["takeover"]

    def cnt(i):
        return counts.get(keys[i], 0)

    core = [i for i, k in enumerate(keys) if k not in ctx.never
            and (k in ctx.follow or cnt(i) >= mc)]
    mains = [i for i, x in enumerate(credits) if not x["feat"] and keys[i] not in ctx.never]
    guests = [i for i in core if credits[i]["feat"]]
    best_guest = max(guests, key=lambda i: (cnt(i), -i)) if guests else None
    file_artist = FEAT_SPLIT.split(c.get("file_artist") or "", maxsplit=1)[0].strip()
    main_core = [i for i in mains if cnt(i) >= mc]
    # Which artist is the clip filed under (file name)?
    if main_core:
        # 1. a main artist you collect (Tanzwut & Elli Berlin -> Elli Berlin)
        primary = main_core[0]
    elif best_guest is not None and cnt(best_guest) >= tk * max(cnt(mains[0]) if mains else 0, 1):
        # 2. a one-off main artist, but a guest you clearly collect
        #    (Rosenrot -> Beyond the Black)
        primary = best_guest
    else:
        # 3. whoever your current file name is filed under (Adamski feat.
        #    Nina Hagen stays NINA HAGEN), 4. else the main artist
        primary = next((i for i, x in enumerate(credits) if file_artist
                        and keys[i] not in ctx.never and name_match(file_artist, x["name"])), None)
        if primary is None:
            primary = mains[0] if mains else (max(core, key=lambda i: (cnt(i), -i)) if core else 0)
    home_idx = [primary] + sorted((i for i in core if i != primary),
                                  key=lambda i: (credits[i]["feat"], -cnt(i), i))
    def P(x):
        x = x or ""
        if ctx.cfg["ascii_punctuation"]:
            x = x.translate(PUNCT)
        if ctx.cfg["script"] == "latin" and has_cyrillic(x):
            x = translit(x)
        return x

    def T(x):       # your [titles] translations
        return ctx.titles.get(fold(x), x) if x else x

    originals = []
    base0, album0 = c.get("base_title") or c["stem"], c.get("album") or ""
    if T(base0) != base0 or (ctx.cfg["script"] == "latin" and has_cyrillic(base0)):
        originals.append(f"Original title: {base0}")
    if album0 and (T(album0) != album0 or (ctx.cfg["script"] == "latin" and has_cyrillic(album0))):
        originals.append(f"Original album: {album0}")
    home = []
    for i in home_idx:
        if P(credits[i]["name"]) not in home:
            home.append(P(credits[i]["name"]))
    others = [credits[i] for i in range(len(credits))
              if i not in home_idx and P(credits[i]["name"]) not in home]
    for a in c.get("also") or []:           # extra Kodi artist entries from [files]
        a = P(ctx.aliases.get(fold(a), a))
        if fold(a) not in {fold(x) for x in home}:
            home.append(a)
    title = P(T(base0))
    alt = c.get("alt_title")
    if alt and T(base0) == base0 and fold(alt) not in fold(title):
        title += f" ({P(alt)})"
    if others:
        word = ctx.cfg["feat_word"] if all(o["feat"] for o in others) else ctx.cfg["with_word"]
        title += f" ({word} {join_names(list(dict.fromkeys(P(o['name']) for o in others)))})"
    for q in c.get("quals") or []:
        if fold(q) not in fold(title):
            title += f" ({P(q)})"
    genres = c.get("genres")
    if not genres:
        pc = credits[primary]
        mbid = pc.get("mbid") or ctx.mbid_of.get(fold(pc["name"]))
        genres = ctx.genres(mbid) if mbid else []
    c["genres"] = genres
    artist_fn = home[0].upper() if ctx.cfg["upper_filename_artist"] else home[0]
    plot = ([f"Credits: {P(credit_line(credits))}"] if len(credits) > 1 else []) + originals
    p.update(home=home, title=title, genres=genres, album=P(T(album0)),
             plot="\n".join(plot),
             stem=safe_fn(f"{artist_fn} - {title}"))
    p["tags"] = {"title": title, "artist": P(credit_line(credits)),
                 "album": p["album"], "date_released": c.get("year") or "",
                 "genre": ", ".join(genres)}
    url = c["probe"]["tags"].get("purl") or c["probe"]["tags"].get("comment") or ""
    if url.startswith("http"):
        p["tags"]["comment"] = url
    p["nfo"] = build_nfo(c, p)
    return p


def finish_plans(ctx, clips, plans, dir_names, caa_missing, recovered=frozenset()):
    # filename collisions
    claimed = {}
    for c in sorted(clips, key=lambda x: x["rel"]):
        p = plans[c["rel"]]
        d = str(Path(c["rel"]).parent)
        base, n = p["stem"], 2
        while True:
            name = (p["stem"] + ".mkv").casefold()
            other_file = name in dir_names.get(d, set()) and name != c["name"].casefold()
            if (d, name) not in claimed and not other_file:
                break
            p["stem"] = f"{base} ({n})"
            n += 1
            if n == 3:
                c["note"] = ((c.get("note") + "; ") if c.get("note") else "") + \
                    f"another clip already gets the name '{base}.mkv' - duplicate?"
        claimed[(d, name)] = c["rel"]
    # a single cover is only used as thumb when it belongs to exactly one clip
    flat = set(ctx.state.get("flat_covers", []))     # single covers that are ~all black/white
    use = {}
    for c in clips:
        if plans[c["rel"]]["home"] and c.get("single_rg"):
            use[c["single_rg"]] = use.get(c["single_rg"], 0) + 1
    for c in clips:
        p = plans[c["rel"]]
        if not p["home"]:
            continue
        s, a = c.get("single_rg"), c.get("album_rg")
        p["thumb_rg"] = s if s and use.get(s) == 1 and s not in caa_missing and s not in flat else None
        p["poster_rg"] = next((x for x in (s, a) if x and x not in caa_missing and x not in flat), None)
    # actions
    for c in clips:
        p = plans[c["rel"]]
        acts = []
        if c["status"] in ("error", "skip") or c["probe"]["vidx"] is None:
            p["actions"] = []
            continue
        if p["remux"]:
            acts.append("remux")
        if p["stem"] + ".mkv" != c["name"]:
            acts.append("rename")
        if p["nfo"] is not None and p["nfo"] != c.get("nfo_text"):
            acts.append("nfo")
        if (MKVPROPEDIT and not p["remux"] and p["tags"]
                and any(v and c["probe"]["tags"].get(k) != v for k, v in p["tags"].items())):
            acts.append("tags")
        if p["home"] and not ctx.args.no_art:
            have = {m.group(1).lower() for s in c["sidecars"]
                    for m in [re.match(r"-(\w+)\.", s)] if m}
            retries = ctx.state.setdefault("art_retry", {})
            again = set(retries.get(c["rel"], []))
            found = {k for k, rg in (("thumb", p["thumb_rg"]), ("poster", p["poster_rg"]))
                     if rg and rg in recovered}
            if found - again:           # remember until the --apply run that uses it
                retries[c["rel"]] = sorted(again | found)
            again = {k for k in again | found if p["thumb_rg" if k == "thumb" else "poster_rg"]}
            need = [k for k in ART_KINDS if ctx.args.redo_art or k not in have or k in again]
            if "poster" in need and not p["poster_rg"]:
                need.remove("poster")
            if need:
                acts.append("art")
                p["art_need"] = need
        p["actions"] = acts


# ------------------------------------------------------------- report --

STATUS_TEXT = {
    "musicbrainz": "MusicBrainz", "acoustid": "AcoustID", "override": "override",
    "local": "filename only", "conflict": "CHECK", "unknown": "no artist",
    "error": "ERROR", "skip": "skipped"}
STATUS_COLOR = {
    "musicbrainz": "#2e7d32", "acoustid": "#1565c0", "override": "#6a1b9a",
    "local": "#ef6c00", "conflict": "#c62828", "unknown": "#c62828",
    "error": "#c62828", "skip": "#757575"}


def write_reports(ctx, clips, plans, merges, counts, selected):
    rows_txt, rows_html = [], []
    changed = [c for c in selected if plans[c["rel"]]["actions"]]
    for c in sorted(selected, key=lambda x: (not plans[x["rel"]]["actions"], x["rel"])):
        p = plans[c["rel"]]
        st = c["status"] + (" (remembered)" if c.get("remembered") else "")
        new_rel = str(Path(c["rel"]).with_name(p["stem"] + ".mkv"))
        tags = c["probe"]["tags"]
        before_meta = " · ".join(x for x in (
            tags.get("artist", ""), tags.get("title", ""), tags.get("album", "")) if x)
        if c.get("foreign_nfo"):
            fnfo = c["foreign_nfo"]
            before_meta = "nfo: " + " / ".join(fnfo["artists"]) + " · " + fnfo["title"]
        after = []
        if p["home"]:
            after.append("Kodi artist: " + " / ".join(p["home"]))
            after.append("title: " + p["title"])
            if p.get("album"):
                after.append(f"album: {p['album']}" + (f" ({c['year']})" if c.get("year") else ""))
            elif c.get("year"):
                after.append(f"year: {c['year']}")
            if p["genres"]:
                after.append("genre: " + ", ".join(p["genres"]))
            if p["plot"]:
                after.extend(p["plot"].split("\n"))
        acts = ", ".join(p["actions"]) or "nothing to do"
        rows_txt.append(f"[{STATUS_TEXT.get(c['status'], c['status'])}] {c['rel']}\n"
                        + (f"    -> {new_rel}\n" if new_rel != c["rel"] else "")
                        + "".join(f"       {x}\n" for x in after)
                        + (f"       note: {c['note']}\n" if c.get("note") else "")
                        + f"       actions: {acts}\n")
        mb = (f' <a href="https://musicbrainz.org/recording/{c["rec_id"]}">MB</a>'
              if c.get("rec_id") else "")
        e = html.escape
        rows_html.append(
            f'<tr class="{"chg" if p["actions"] else "same"}">'
            f'<td><span class="st" style="background:{STATUS_COLOR.get(c["status"], "#555")}">'
            f'{e(STATUS_TEXT.get(c["status"], c["status"]))}</span>'
            f'{" <small>remembered</small>" if c.get("remembered") else ""}{mb}</td>'
            f'<td><div class="fn">{e(c["rel"])}</div><div class="meta">{e(before_meta)}</div></td>'
            f'<td><div class="fn{" new" if new_rel != c["rel"] else ""}">{e(new_rel)}</div>'
            f'<div class="meta">{"<br>".join(e(x) for x in after)}</div>'
            + (f'<div class="note">{e(c["note"])}</div>' if c.get("note") else "")
            + f'</td><td class="acts">{e(acts)}</td></tr>')

    by_status = {}
    for c in selected:
        by_status[c["status"]] = by_status.get(c["status"], 0) + 1
    summary = ", ".join(f"{STATUS_TEXT.get(k, k)}: {v}" for k, v in sorted(by_status.items()))
    home_counts = {}
    for c in clips:
        for a in plans[c["rel"]]["home"]:
            home_counts[a] = home_counts.get(a, 0) + 1
    P = (lambda x: x.translate(PUNCT)) if ctx.cfg["ascii_punctuation"] else (lambda x: x)
    merge_lines = sorted({f"{old}  ->  {P(new)}   ({n}x)" for (old, new), n in merges.items()
                          if P(old) != P(new)})

    txt = (f"mvtag report {datetime.now():%Y-%m-%d %H:%M}\n{summary}\n"
           f"{len(changed)} of {len(selected)} clips would change\n\n"
           + ("Spelling fixes:\n" + "".join(f"  {m}\n" for m in merge_lines) + "\n"
              if merge_lines else "")
           + "\n".join(rows_txt))
    (WORKDIR / "report.txt").write_text(txt, encoding="utf-8")

    e = html.escape
    page = f"""<!DOCTYPE html><html><head><meta charset="utf-8"><title>mvtag report</title>
<style>
body{{font:14px/1.4 system-ui,sans-serif;margin:1.5em;background:#fafafa;color:#222}}
@media(prefers-color-scheme:dark){{body{{background:#1b1b1b;color:#ddd}}td,th{{border-color:#333!important}}
tr.same{{opacity:.55}} .meta{{color:#aaa!important}} a{{color:#8ab4f8}}}}
table{{border-collapse:collapse;width:100%}} th,td{{border-bottom:1px solid #ddd;padding:6px 8px;vertical-align:top;text-align:left}}
.st{{color:#fff;border-radius:4px;padding:1px 6px;font-size:12px;white-space:nowrap}}
.fn{{font-family:ui-monospace,monospace;font-size:13px;word-break:break-all}} .fn.new{{font-weight:600}}
.meta{{color:#555;font-size:12.5px;margin-top:3px}} .note{{color:#c62828;font-size:12.5px;margin-top:3px}}
.acts{{font-size:12px;white-space:nowrap}} tr.same{{opacity:.6}} details{{margin:.6em 0}}
#f{{margin:.8em 0}}</style></head><body>
<h2>mvtag report <small>{datetime.now():%Y-%m-%d %H:%M}</small></h2>
<p>{e(summary)}<br>{len(changed)} of {len(selected)} clips would change.</p>
<details><summary>Spelling fixes ({len(merge_lines)})</summary><pre>{e(chr(10).join(merge_lines))}</pre></details>
<details><summary>Kodi artist entries ({len(home_counts)})</summary><pre>{e(chr(10).join(f"{n:4d}  {a}" for a, n in sorted(home_counts.items(), key=lambda x: (-x[1], x[0].casefold()))))}</pre></details>
<label id="f"><input type="checkbox" onchange="document.querySelectorAll('tr.same').forEach(r=>r.style.display=this.checked?'none':'')"> hide unchanged</label>
<table><tr><th>match</th><th>before</th><th>after</th><th>actions</th></tr>
{"".join(rows_html)}</table></body></html>"""
    (WORKDIR / "report.html").write_text(page, encoding="utf-8")
    return summary, changed


# -------------------------------------------------------------- apply --

class Undo:
    def __init__(self, path):
        self.path = path

    def add(self, **op):
        with open(self.path, "a", encoding="utf-8") as f:
            f.write(json.dumps(op, ensure_ascii=False) + "\n")


def rel_of(root, p):
    return p.relative_to(root).as_posix()


def backup(root, path, undo):
    dst = root / BACKUP_DIRNAME / path.relative_to(root)
    dst.parent.mkdir(parents=True, exist_ok=True)
    (root / BACKUP_DIRNAME / ".nomedia").touch()
    if dst.exists():
        dst = dst.with_name(f"{dst.stem}.{datetime.now():%Y%m%d-%H%M%S}{dst.suffix}")
    os.rename(path, dst)
    undo.add(op="backup", src=rel_of(root, path), dst=rel_of(root, dst))


def rename(root, a, b, undo):
    if a == b:
        return
    if a.name.casefold() == b.name.casefold():
        tmp = a.with_name(f".{a.name}.mvtag-case")
        os.rename(a, tmp)
        os.rename(tmp, b)
    else:
        if b.exists():
            raise OSError(f"{b.name} already exists")
        os.rename(a, b)
    undo.add(op="rename", src=rel_of(root, a), dst=rel_of(root, b))


def put_file(root, local, dest, undo):
    """Copy a small local file onto the share (atomically), logging for undo."""
    tmp = dest.with_name(f".{dest.name}.mvtag-tmp")
    CLEANUP.add(tmp)
    shutil.copyfile(local, tmp)
    if dest.exists():
        backup(root, dest, undo)
    os.rename(tmp, dest)
    CLEANUP.discard(tmp)
    undo.add(op="create", path=rel_of(root, dest))


def copy_with_progress(src, dst, label):
    total = src.stat().st_size
    done, last, t0 = 0, 0.0, time.monotonic()
    with open(src, "rb") as fi, open(dst, "wb") as fo:
        while True:
            buf = fi.read(8 << 20)
            if not buf:
                break
            fo.write(buf)
            done += len(buf)
            now = time.monotonic()
            if now - last > 0.5 or done == total:
                progress(f"\r  {label}: {done * 100 // max(total, 1):3d}%  {human(done)} / "
                         f"{human(total)}  {human(done / max(now - t0, 1e-6))}/s   ")
                last = now
        fo.flush()
        try:
            os.fsync(fo.fileno())
        except OSError:
            pass
    progress("", "\n")


def remux_cmd(src, out, a, tags):
    cmd = [FFMPEG, "-hide_banner", "-nostdin", "-y", "-v", "error"]
    if src.suffix.lower() == ".avi":
        cmd += ["-fflags", "+genpts"]
    cmd += ["-i", str(src), "-map", f"0:{a['vidx']}", "-map", "0:a?"]
    for idx, _ in a["subs"]:
        cmd += ["-map", f"0:{idx}"]
    cmd += ["-map", "0:t?", "-c:v", "copy", "-c:a", "copy", "-c:t", "copy"]
    for i, (_, codec) in enumerate(a["subs"]):
        cmd += [f"-c:s:{i}", codec]
    cmd += ["-map_metadata:g", "-1"]
    for k, v in tags.items():
        if v:
            cmd += ["-metadata", f"{k}={v}"]
    return cmd + ["-f", "matroska", str(out)]


def verify_remux(out, a):
    try:
        info = ffprobe(out)
    except (ProbeError, ValueError) as e:
        return f"can't probe result: {e}"
    st = info.get("streams", [])
    if sum(1 for s in st if s.get("codec_type") == "video"
           and not s.get("disposition", {}).get("attached_pic")) != 1:
        return "result doesn't have exactly one video stream"
    if sum(1 for s in st if s.get("codec_type") == "audio") != a["n_audio"]:
        return "audio track count differs"
    if sum(1 for s in st if s.get("codec_type") == "subtitle") != len(a["subs"]):
        return "subtitle track count differs"
    if a["duration"]:
        try:
            d = float(info["format"]["duration"])
        except (KeyError, TypeError, ValueError):
            return "result has no duration"
        if abs(d - a["duration"]) > max(2.0, a["duration"] * 0.001):
            return f"duration differs ({a['duration']:.2f} s vs {d:.2f} s)"
    return None


def mkv_tags_xml(tags):
    root = ET.Element("Tags")
    tag = ET.SubElement(root, "Tag")
    ET.SubElement(ET.SubElement(tag, "Targets"), "TargetTypeValue").text = "50"
    for k, v in tags.items():
        if v and k != "title":
            s = ET.SubElement(tag, "Simple")
            ET.SubElement(s, "Name").text = k.upper()
            ET.SubElement(s, "String").text = v
    return '<?xml version="1.0" encoding="UTF-8"?>\n' + ET.tostring(root, encoding="unicode")


def frame_stats(buf, w, h):
    """How good a small grey frame would look as a picture: black bars are
    cut off first, then exposure, contrast and sharpness are measured - the
    middle square counts most, because skins and remotes crop thumbs to it."""
    if w < 8 or h < 8:
        return {"ok": False, "score": 0.0, "quality": 0.0}

    def row_mean(y):
        return sum(buf[y * w:(y + 1) * w]) / w

    def col_mean(x):
        return sum(buf[y * w + x] for y in range(top, bot, 2)) / max(len(range(top, bot, 2)), 1)

    top, bot = 0, h
    while top < h and row_mean(top) < 18:
        top += 1
    while bot > top and row_mean(bot - 1) < 18:
        bot -= 1
    left, right = 0, w
    if bot - top >= 8:
        while left < w and col_mean(left) < 18:
            left += 1
        while right > left and col_mean(right - 1) < 18:
            right -= 1
    top, bot, left, right = top + 1, bot - 1, left + 1, right - 1   # skip the bar edge itself
    if bot - top < h * 0.3 or right - left < w * 0.3:
        return {"ok": False, "score": 0.0, "quality": 0.0, "mean": 0.0}

    n = sm = sq = dark = bright = 0
    for y in range(top, bot, 2):
        row = y * w
        for x in range(left, right, 2):
            v = buf[row + x]
            n += 1
            sm += v
            sq += v * v
            dark += v < 24
            bright += v > 232
    mean = sm / n
    std = max(sq / n - mean * mean, 0) ** 0.5

    def lap(x0, x1):
        s1 = s2 = c = 0
        for y in range(max(top, 1), min(bot, h - 1), 2):
            row = y * w
            for x in range(max(x0, 1), min(x1, w - 1), 2):
                i = row + x
                v = 4 * buf[i] - buf[i - 1] - buf[i + 1] - buf[i - w] - buf[i + w]
                s1 += v
                s2 += v * v
                c += 1
        return (s2 / c - (s1 / c) ** 2) if c else 0.0

    half = min(bot - top, right - left) // 2
    cx = (left + right) // 2
    score = 0.4 * lap(left, right) + 0.6 * lap(cx - half, cx + half)
    ok = (40 <= mean <= 215 and std >= 28
          and dark / n < 0.55 and bright / n < 0.55)
    quality = std * (1 - abs(mean - 128) / 128)
    return {"ok": ok, "score": score, "quality": quality, "mean": mean, "std": std}


FRAME_SPOTS = (0.12, 0.2, 0.28, 0.36, 0.44, 0.52, 0.6, 0.68, 0.76, 0.84)


def best_frame(video, a, out_full):
    dur = a.get("duration") or 0
    if not dur:
        return False
    chain = (TONEMAP + ",") if a.get("hdr") and HAS_ZSCALE else ""
    if a.get("hdr") and not HAS_ZSCALE:
        warn_once("zscale", "ffmpeg has no zscale filter (USE=zimg), HDR frames will look pale")
    base = [FFMPEG, "-hide_banner", "-nostdin", "-v", "error",
            "-noaccurate_seek", "-skip_frame", "nokey"]
    cands = []
    for f in FRAME_SPOTS:
        t = f"{dur * f:.2f}"
        r = subprocess.run(base + ["-ss", t, "-i", str(video), "-map", f"0:{a['vidx']}",
                                   "-frames:v", "1", "-vf", chain + "scale=320:-2,format=gray",
                                   "-f", "rawvideo", "-"], capture_output=True, timeout=120)
        raw = r.stdout
        if r.returncode != 0 or len(raw) < 320 * 40:
            continue
        cands.append((frame_stats(raw, 320, len(raw) // 320), t))
    if not cands:
        return False
    good = [c for c in cands if c[0]["ok"]]
    # a well-exposed frame always beats a "sharp" white flash or noisy black one
    best = max(good, key=lambda c: c[0]["score"]) if good else max(cands, key=lambda c: c[0]["quality"])
    r = subprocess.run(base + ["-ss", best[1], "-i", str(video), "-map", f"0:{a['vidx']}",
                               "-frames:v", "1", "-vf", chain + "scale='min(1920,iw)':-2",
                               "-q:v", "2", "-y", str(out_full)], capture_output=True, timeout=120)
    return r.returncode == 0 and out_full.exists() and out_full.stat().st_size > 0


def picture_ok(path):
    """Check an existing jpg the same way (for --fix-frames)."""
    r = subprocess.run([FFMPEG, "-hide_banner", "-nostdin", "-v", "error", "-i", str(path),
                        "-frames:v", "1", "-vf", "scale=320:-2,format=gray", "-f", "rawvideo", "-"],
                       capture_output=True, timeout=60)
    if r.returncode != 0 or len(r.stdout) < 320 * 40:
        return False
    return frame_stats(r.stdout, 320, len(r.stdout) // 320)["ok"]


def fix_frames(ctx, root, clips, plans, sel):
    """Redo artwork that came out white, black or flat: video frames get a
    better frame; a single's own cover that is ~all black/white is replaced
    by a frame (thumb) or the album cover (poster). Album covers stay."""
    bad = 0
    done = ctx.state.get("frames_v2", {})
    flat = ctx.state.setdefault("flat_covers", [])
    missing = ctx.state.get("caa_missing", [])
    todo = [c for c in clips if c["rel"] in sel and plans[c["rel"]]["home"]
            and c["status"] not in ("error", "skip") and c["probe"]["vidx"] is not None]
    log(f"checking artwork of {len(todo)} clips")
    for i, c in enumerate(todo, 1):
        p = plans[c["rel"]]
        src = root / c["rel"]
        single = c.get("single_rg")

        def pic(kind):
            suf = next((x for x in c["sidecars"] if x.lower() == f"-{kind}.jpg"), None)
            return src.with_name(c["stem"] + suf) if suf else None

        frames_checked = c["rel"] in done and not ctx.args.redo_art
        redo, why = [], []
        t = pic("thumb")
        if t and p.get("thumb_rg"):                 # the single's own cover
            if not picture_ok(t):
                flat.append(p["thumb_rg"])
                p["thumb_rg"] = None
                redo.append("thumb")
                why.append("single cover used as thumb is ~all black/white")
        elif t and not frames_checked and not picture_ok(t):
            redo.append("thumb")
            why.append("thumb frame looked white/black/flat")
        f = pic("fanart")
        if f and not frames_checked and not picture_ok(f):
            redo.append("fanart")
            why.append("fanart frame looked white/black/flat")
        po = pic("poster")
        if po and single and p.get("poster_rg") == single and (single in flat or not picture_ok(po)):
            if single not in flat:
                flat.append(single)
            alt = c.get("album_rg")
            if alt and alt != single and alt not in flat and alt not in missing:
                p["poster_rg"] = alt
                redo.append("poster")
                why.append("poster: album cover instead of the ~black/white single cover")
        if redo:
            bad += 1
            need = p.get("art_need") or []
            p["art_need"] = [k for k in ART_KINDS if k in need or k in redo]
            if "art" not in p["actions"]:
                p["actions"].append("art")
            c["note"] = ((c.get("note") + "; ") if c.get("note") else "") + ", ".join(why)
        if i % 50 == 0:
            log(f"  {i}/{len(todo)} checked, {bad} to redo")
    log(f"artwork to redo: {bad} clips")


def recheck_covers(ctx, state):
    """Covers remembered as 'missing' may only have hit a network hiccup."""
    missing = sorted(set(state.get("caa_missing", [])))
    if not missing:
        return set()
    log(f"rechecking {len(missing)} covers remembered as missing")
    tmpd = WORKDIR / "art-check"
    tmpd.mkdir(exist_ok=True)
    recovered, still = set(), []
    for i, rg in enumerate(missing, 1):
        f = tmpd / "c.jpg"
        got = ctx.web.download(CAA_URL.format(rg), f)
        f.unlink(missing_ok=True)
        (recovered.add(rg) if got else still.append(rg))
        if i % 25 == 0:
            log(f"  {i}/{len(missing)} checked, {len(recovered)} found after all")
    state["caa_missing"] = still
    save_state(state)
    log(f"covers found after all: {len(recovered)} (those clips get them on --apply)")
    return recovered


def make_art(ctx, root, c, p, video, undo):
    need = p.get("art_need") or []
    if not need:
        return
    tmpd = WORKDIR / "art"
    tmpd.mkdir(exist_ok=True)
    for f in tmpd.iterdir():
        f.unlink()
    frame = tmpd / "frame.jpg"
    have_frame = None

    def get_frame():
        nonlocal have_frame
        if have_frame is None:
            have_frame = best_frame(video, c["probe"], frame)
        return have_frame

    made = []
    retries = ctx.state.setdefault("art_retry", {})
    key = rel_of(root, video)
    retry = set(retries.pop(c["rel"], [])) | set(retries.get(key, []))
    for kind in need:
        dest = video.with_name(f"{p['stem']}-{kind}.jpg")
        local = None
        if kind == "fanart":
            local = frame if get_frame() else None
        elif kind in ("thumb", "poster"):
            flat = ctx.state.setdefault("flat_covers", [])
            missing = ctx.state.setdefault("caa_missing", [])
            single = c.get("single_rg")
            first = p["thumb_rg"] if kind == "thumb" else p["poster_rg"]
            cands = [first] if kind == "thumb" else [first, c.get("album_rg")]
            unreachable = False
            for rg in dict.fromkeys(x for x in cands if x and x not in flat and x not in missing):
                f = tmpd / f"cover-{rg}.jpg"
                got = True if f.exists() else ctx.web.download(CAA_URL.format(rg), f)
                if got is None:
                    unreachable = True
                    break
                if got is False:
                    missing.append(rg)
                    continue
                if rg == single and not picture_ok(f):
                    flat.append(rg)     # e.g. a plain black single cover: useless as a thumbnail
                    log(f"  {kind}: the single's cover is almost all black/white - using "
                        + ("a video frame" if kind == "thumb" else "the album cover") + " instead")
                    continue
                local = f
                break
            if unreachable:
                retry.add(kind)
                if dest.exists() and not ctx.args.redo_art:
                    continue                # keep what's there, try again next run
                log(f"  {kind}: cover unreachable right now - "
                    + ("using a video frame, " if kind == "thumb" else "")
                    + "will try again on the next run")
            elif first:
                retry.discard(kind)
            if kind == "thumb" and local is None and get_frame():
                local = frame
        if local:
            put_file(root, local, dest, undo)
            made.append(kind)
    if retry:
        retries[key] = sorted(retry)
    else:
        retries.pop(key, None)
    picked = ctx.state.setdefault("frames_v2", {})   # frames chosen by the 1.4.2 picker
    picked.pop(c["rel"], None)
    if have_frame and any(k in made for k in ("fanart", "thumb")):
        picked[key] = 1
    if made:
        log(f"  artwork: {', '.join(made)}")


def apply_clip(ctx, root, c, p, undo):
    src = root / c["rel"]
    d, old_stem = src.parent, src.stem
    video = d / (p["stem"] + ".mkv")
    st = src.stat()

    if "remux" in p["actions"]:
        out = WORKDIR / "remux.mkv.part"
        CLEANUP.add(out)
        r = subprocess.run(remux_cmd(src, out, c["probe"], p["tags"]))
        if r.returncode != 0:
            out.unlink(missing_ok=True)
            raise RuntimeError("ffmpeg remux failed")
        err = verify_remux(out, c["probe"])
        if err:
            out.unlink(missing_ok=True)
            raise RuntimeError(err)
        if shutil.disk_usage(d).free < out.stat().st_size + (256 << 20):
            out.unlink(missing_ok=True)
            raise RuntimeError("not enough space on the share")
        tmp = d / f".{video.name}.mvtag-tmp"
        CLEANUP.add(tmp)
        try:
            copy_with_progress(out, tmp, "upload")
            if tmp.stat().st_size != out.stat().st_size:
                raise OSError("uploaded size doesn't match")
        except OSError:
            tmp.unlink(missing_ok=True)
            raise
        finally:
            out.unlink(missing_ok=True)
            CLEANUP.discard(out)
        if video.exists() and video.name.casefold() != src.name.casefold():
            tmp.unlink(missing_ok=True)
            raise RuntimeError(f"{video.name} appeared meanwhile")
        if ctx.args.delete_originals:
            os.unlink(src)
            undo.add(op="delete", path=c["rel"])
        else:
            backup(root, src, undo)
        try:
            os.rename(tmp, video)
        except BaseException:
            log(f"  !! couldn't put {video.name} in place; the new file is {tmp.name}")
            raise
        CLEANUP.discard(tmp)
        undo.add(op="create", path=rel_of(root, video))
        try:
            os.utime(video, (st.st_atime, st.st_mtime))
        except OSError:
            pass
    else:
        if "tags" in p["actions"]:
            xmlf = WORKDIR / "tags.xml"
            xmlf.write_text(mkv_tags_xml(p["tags"]), encoding="utf-8")
            r = subprocess.run([MKVPROPEDIT, "-q", str(src), "--edit", "info", "--set",
                                f"title={p['tags']['title']}", "--tags", f"global:{xmlf}"])
            if r.returncode == 0:
                undo.add(op="tagedit", path=c["rel"], previous=c["probe"]["tags"],
                         mtime=st.st_mtime)
                os.utime(src, (st.st_atime, st.st_mtime))
            else:
                log("  warning: mkvpropedit failed, tags inside the file unchanged")
        if "rename" in p["actions"]:
            rename(root, src, video, undo)

    if p["stem"] != old_stem:
        for suf in c["sidecars"]:
            a, b = d / (old_stem + suf), d / (p["stem"] + suf)
            if not a.exists():
                continue
            if b.exists() and b.name.casefold() != a.name.casefold():
                backup(root, b, undo)
            rename(root, a, b, undo)

    if "nfo" in p["actions"]:
        nfo = d / (p["stem"] + ".nfo")
        prev, prev_meta, _ = read_nfo(nfo) if nfo.exists() else (None, None, None)
        tmp = nfo.with_name(f".{nfo.name}.mvtag-tmp")
        CLEANUP.add(tmp)
        tmp.write_text(p["nfo"], encoding="utf-8")
        if prev is not None and prev_meta is None:
            backup(root, nfo, undo)            # somebody else's nfo: keep a copy
            prev = None
        os.rename(tmp, nfo)
        CLEANUP.discard(tmp)
        if prev is None:
            undo.add(op="create", path=rel_of(root, nfo))
        else:
            undo.add(op="write", path=rel_of(root, nfo), previous=prev)

    if "art" in p["actions"]:
        make_art(ctx, root, c, p, video, undo)


def do_undo(root, logfile):
    ops = [json.loads(l) for l in logfile.read_text(encoding="utf-8").splitlines() if l.strip()]
    log(f"undoing {len(ops)} operations from {logfile.name}")
    bad = 0
    for op in reversed(ops):
        try:
            if op["op"] == "rename":
                a, b = root / op["src"], root / op["dst"]
                if a.name.casefold() == b.name.casefold() and a.name != b.name:
                    tmp = b.with_name(f".{b.name}.mvtag-case")
                    os.rename(b, tmp)
                    os.rename(tmp, a)
                elif not a.exists():
                    os.rename(b, a)
                else:
                    raise OSError(f"{op['src']} exists")
            elif op["op"] == "backup":
                a, b = root / op["src"], root / op["dst"]
                if a.exists():
                    raise OSError(f"{op['src']} exists")
                os.rename(b, a)
            elif op["op"] == "create":
                (root / op["path"]).unlink()
            elif op["op"] == "write":
                (root / op["path"]).write_text(op["previous"], encoding="utf-8")
            elif op["op"] == "delete":
                log(f"  can't bring back deleted {op['path']}")
            elif op["op"] == "tagedit":
                f, prev = root / op["path"], op.get("previous")
                if not MKVPROPEDIT or prev is None:
                    log(f"  tags inside {op['path']} stay as they are")
                    continue
                xmlf = WORKDIR / "tags-undo.xml"
                xmlf.write_text(mkv_tags_xml(prev), encoding="utf-8")
                title = (["--set", f"title={prev['title']}"] if prev.get("title")
                         else ["--delete", "title"])
                r = subprocess.run([MKVPROPEDIT, "-q", str(f), "--edit", "info", *title,
                                    "--tags", f"global:{xmlf}"])
                if r.returncode != 0:
                    raise OSError("mkvpropedit failed")
                if op.get("mtime"):
                    os.utime(f, (op["mtime"], op["mtime"]))
        except OSError as e:
            bad += 1
            log(f"  problem with {op}: {e}")
    for d in {(root / op["dst"]).parent for op in ops if op["op"] == "backup"}:
        try:                            # tidy an emptied .originals folder away
            if d.name == BACKUP_DIRNAME and {x.name for x in d.iterdir()} <= {".nomedia"}:
                (d / ".nomedia").unlink(missing_ok=True)
                d.rmdir()
        except OSError:
            pass
    log(f"undo finished, {bad} problem(s)")


# ------------------------------------------------------------- source --

def open_source(spec):
    if os.path.isdir(spec):
        return Path(spec).resolve(), None
    if not re.match(r"^[^/:]+:", spec):
        die(f"'{spec}' is neither a local directory nor user@host:/path")
    if not shutil.which("sshfs"):
        die("sshfs not found (emerge net-fs/sshfs)")
    mnt = Path(tempfile.mkdtemp(prefix="mnt-", dir=WORKDIR))
    log(f"mounting {spec} via sshfs")
    r = subprocess.run(["sshfs", spec, str(mnt), "-o",
                        "reconnect,ServerAliveInterval=15,ServerAliveCountMax=3,idmap=user"])
    if r.returncode != 0:
        mnt.rmdir()
        die("sshfs mount failed")
    return mnt, mnt


def unmount(mnt):
    for tool in ("fusermount3", "fusermount"):
        if shutil.which(tool) and subprocess.run([tool, "-u", str(mnt)]).returncode == 0:
            break
    else:
        subprocess.run(["umount", str(mnt)])
    try:
        mnt.rmdir()
    except OSError:
        log(f"warning: couldn't unmount/remove {mnt}")


def scan(ctx, root, fcache):
    clips, dir_names, n = [], {}, 0
    for dirpath, dirnames, filenames in os.walk(root):
        reldir = Path(dirpath).relative_to(root)
        dirnames[:] = sorted(d for d in dirnames if not d.startswith(".")
                             and not ctx.excluded((reldir / d).as_posix()))
        names = sorted(f for f in filenames if not f.startswith("."))
        dir_names[str(reldir)] = {f.casefold() for f in names}
        for name in names:
            p = Path(dirpath) / name
            if p.suffix.lower() not in VIDEO_EXTS:
                continue
            rel = p.relative_to(root).as_posix()
            try:
                st = p.stat()
            except OSError:
                continue
            n += 1
            progress(f"\rreading files... {n}")
            fc = fcache.get(rel)
            if not fc or fc.get("size") != st.st_size or fc.get("mtime") != int(st.st_mtime):
                try:
                    fc = {"size": st.st_size, "mtime": int(st.st_mtime), "probe": analyze(ffprobe(p))}
                except (ProbeError, ValueError, subprocess.TimeoutExpired) as e:
                    progress("", "\n")
                    log(f"warning: can't read {rel}: {str(e)[:200]}")
                    continue
                fcache[rel] = fc
            stem = p.stem
            sidecars = [f[len(stem):] for f in names
                        if f.startswith(stem) and SIDECAR_RE.fullmatch(f[len(stem):])]
            c = {"rel": rel, "name": name, "stem": stem, "ext": p.suffix.lower(),
                 "file_artist": parse_stem(stem)[0],
                 "size": st.st_size, "probe": fc["probe"], "fcache": fc,
                 "sidecars": sidecars, "status": "new", "credits": [], "quals": []}
            if ".nfo" in [s.lower() for s in sidecars]:
                nfo_name = next(f for f in names if f.casefold() == (stem + ".nfo").casefold())
                raw, meta, foreign = read_nfo(Path(dirpath) / nfo_name)
                c["nfo_text"], c["meta"], c["foreign_nfo"] = raw, meta, foreign
            clips.append(c)
    progress("", "\n")
    return clips, dir_names


def load_state():
    try:
        return json.loads((WORKDIR / "state.json").read_text())
    except (OSError, ValueError):
        return {}


def save_state(state):
    tmp = WORKDIR / "state.json.tmp"
    tmp.write_text(json.dumps(state))
    os.replace(tmp, WORKDIR / "state.json")


def load_config(path):
    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(DEFAULT_CONFIG, encoding="utf-8")
        log(f"created {path} - have a look at it")
    with open(path, "rb") as f:
        try:
            cfg = tomllib.load(f)
        except tomllib.TOMLDecodeError as e:
            die(f"{path}: {e}")
    defaults = {"contact": "", "exclude": [], "min_clips": 2,
                "follow": [], "never": [], "takeover": 3, "upper_filename_artist": True,
                "feat_word": "feat.", "with_word": "with", "script": "latin", "ascii_punctuation": True,
                "aliases": {}, "files": {}, "titles": {}}
    for k, v in defaults.items():
        cfg.setdefault(k, v)
    for extra in sorted((path.parent / "files.d").glob("*.toml")):
        try:
            with open(extra, "rb") as f:
                more = tomllib.load(f)
        except (OSError, tomllib.TOMLDecodeError) as e:
            die(f"{extra}: {e}")
        for k in ("files", "titles", "aliases"):
            cfg[k] = {**cfg[k], **(more.get(k) or {})}
    return cfg


def load_acoustid(path):
    if not path.exists():
        return None
    keys = {}
    for line in path.read_text().splitlines():
        line = line.split("#", 1)[0].strip()
        if "=" in line:
            k, v = line.split("=", 1)
            keys[k.strip()] = v.strip().strip("\"'")
    return keys if keys.get("client") else None


# ------------------------------------------------------------------ kodi --

ART_FILE_RE = re.compile(r"-(?:thumb|fanart|poster|banner|clearlogo)\.(?:jpe?g|png)$", re.I)


class KodiError(Exception):
    pass


class Kodi:
    """Kodi's JSON-RPC over HTTP (the same thing remote apps use)."""

    def __init__(self, url, user="kodi", password=""):
        self.url = url
        self.auth = ("Basic " + base64.b64encode(f"{user}:{password}".encode()).decode()
                     if password else None)

    def call(self, method, params=None, timeout=60):
        body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method,
                           "params": params or {}}).encode()
        headers = {"Content-Type": "application/json"}
        if self.auth:
            headers["Authorization"] = self.auth
        req = urllib.request.Request(self.url, data=body, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                res = json.loads(r.read().decode("utf-8", "replace"))
        except urllib.error.HTTPError as e:
            if e.code == 401:
                raise KodiError("Kodi says the user name or password in kodi.conf is wrong")
            raise KodiError(f"HTTP {e.code}")
        except (urllib.error.URLError, OSError, http.client.HTTPException, ValueError) as e:
            raise KodiError(f"can't reach Kodi at {self.url} ({getattr(e, 'reason', None) or e}) - "
                            "check that it's running and 'Allow remote control via HTTP' is on")
        if res.get("error"):
            raise KodiError(f"{method}: {res['error'].get('message', res['error'])}")
        return res.get("result")

    def scanning(self):
        r = self.call("XBMC.GetInfoBooleans", {"booleans": ["Library.IsScanningVideo"]}) or {}
        return bool(r.get("Library.IsScanningVideo"))

    def wait_scan(self, limit=1800):
        t0 = time.monotonic()
        while time.monotonic() - t0 < 15 and not self.scanning():   # give it time to start
            time.sleep(1)
        while time.monotonic() - t0 < limit and self.scanning():
            time.sleep(2)

    def wait_idle(self, limit=1800):
        """Kodi's update command is a toggle: sent while Kodi scans or cleans the video library, it stops that
        instead of scanning. So it waits until Kodi isn't busy with the library."""
        t0 = time.monotonic()
        while time.monotonic() - t0 < limit and self.scanning():
            time.sleep(1)


class KodiTcp(Kodi):
    """Kodi's JSON-RPC over its TCP port (9090): what remote apps such as Kore use. No password, and on by
    default for programs on Kodi's own machine; others need Settings - Services - Control - "Allow remote
    control from applications on other systems"."""

    def __init__(self, host, port=9090):
        self.host, self.port = host, port
        self.url = f"{host}:{port}"
        self.serial = 0

    def call(self, method, params=None, timeout=60):
        self.serial += 1
        ask = {"jsonrpc": "2.0", "id": self.serial, "method": method, "params": params or {}}
        res = None
        try:
            with socket.create_connection((self.host, self.port), timeout=timeout) as sock:
                sock.sendall(json.dumps(ask).encode())
                decoder, data = json.JSONDecoder(), b""
                while res is None:
                    chunk = sock.recv(65536)
                    if not chunk:
                        raise OSError("Kodi closed the connection")
                    data += chunk
                    try:
                        text = data.decode("utf-8")
                    except UnicodeDecodeError:
                        continue                # a character cut in two: wait for the rest
                    pos = 0
                    while res is None:          # Kodi sends its notifications on the same connection
                        while pos < len(text) and text[pos].isspace():
                            pos += 1
                        try:
                            obj, pos = decoder.raw_decode(text, pos)
                        except ValueError:      # not all there yet
                            break
                        if isinstance(obj, dict) and obj.get("id") == self.serial:
                            res = obj
                    data = text[pos:].encode("utf-8")
        except (OSError, ValueError) as e:
            raise KodiError(f"can't reach Kodi at {self.url} ({e}) - check that it's running and remote "
                            "control from applications is allowed in its settings")
        if res.get("error"):
            raise KodiError(f"{method}: {res['error'].get('message', res['error'])}")
        return res.get("result")


def kodi_host(source):
    """The machine a user@host:/path source is on, else this one"""
    m = re.match(r"^(?:[^@/]+@)?([^:/]+):/", source)
    return m.group(1) if m else "localhost"


def find_kodi_tcp(source, port=9090, wait=1.5):
    """Kodi's TCP port on the share's machine, when something answers there"""
    host = kodi_host(source)
    try:
        socket.create_connection((host, port), timeout=wait).close()
    except OSError:
        return None
    return KodiTcp(host, port)


def load_kodi(path, source):
    if not path.exists():
        kodi = find_kodi_tcp(source)
        if kodi:
            log(f"Kodi: no {path.name}, using Kodi's port 9090 on {kodi.host}", file_only=True)
        return kodi
    conf = {}
    for line in path.read_text().splitlines():
        line = line.split("#", 1)[0].strip()
        if "=" in line:
            k, v = line.split("=", 1)
            conf[k.strip()] = v.strip().strip("\"'")
    if not conf.get("url"):
        conf["url"] = f"http://{kodi_host(source)}:8080/jsonrpc"
    return Kodi(conf["url"], conf.get("user") or "kodi", conf.get("password") or "")


def kodi_path(url):
    """Kodi texture URL -> plain file path. Kodi's form is
    image://<url-encoded path>/<options>, where options can be e.g.
    'transform?size=thumb' (the smaller copies remote apps get) and the
    path itself can be another image:// URL."""
    u = url or ""
    for _ in range(4):
        if not u.startswith("image://"):
            break
        u = urllib.parse.unquote(u[len("image://"):].split("/", 1)[0])
    return unicodedata.normalize("NFC", u.replace("\\", "/"))


def touched(ops):
    """What a run (or its undo) changed, as share-relative paths."""
    imgs, nfos, vids = set(), set(), set()
    for op in ops:
        if op.get("op") == "tagedit":
            continue                    # tags inside an MKV - Kodi goes by the .nfo
        for k in ("path", "src", "dst"):
            v = op.get(k)
            if not v or v.split("/", 1)[0] == BACKUP_DIRNAME:
                continue
            if ART_FILE_RE.search(v):
                imgs.add(v)
            elif v.lower().endswith(".nfo"):
                nfos.add(v)
            elif Path(v).suffix.lower() in VIDEO_EXTS:
                vids.add(v)
    return imgs, nfos, vids


def nudge(video):
    """Kodi remembers a folder by its videos' names, sizes and dates, and skips it while those stay the same. An
    .nfo doesn't count: a clip it once saw without one is never looked at again. One second on its date (Kodi
    looks at whole seconds) makes Kodi read the folder anew."""
    try:
        st = os.stat(video)
        os.utime(video, (st.st_atime, int(st.st_mtime) + 1))
    except OSError as e:
        log(f"  can't change the date of {Path(video).name}: {e}")


def kodi_sync(kodi, root, ops):
    """Make Kodi show the changes right away instead of 'one day':
    drop its cached copies of replaced pictures, add renamed/new clips (also ones
    that only now got their .nfo), re-read changed .nfo files of clips that kept
    their name, forget old files."""
    imgs, nfos, vids = touched(ops)
    if not (imgs or nfos or vids):
        return
    try:
        kodi.call("JSONRPC.Ping", timeout=10)
    except KodiError as e:
        log(f"Kodi: {e}. Do Update + Clean library by hand this time.")
        return
    try:
        dropped = 0
        if imgs:
            by_name = {}
            for rel in imgs:
                rel = unicodedata.normalize("NFC", rel)
                by_name.setdefault(rel.rsplit("/", 1)[-1], []).append("/" + rel)
            res = kodi.call("Textures.GetTextures", {"properties": ["url"]}, timeout=120) or {}
            for t in res.get("textures") or []:
                pth = kodi_path(t.get("url"))
                sufs = by_name.get(pth.rsplit("/", 1)[-1])
                if sufs and any(pth.endswith(x) for x in sufs):
                    kodi.call("Textures.RemoveTexture", {"textureid": t["textureid"]})
                    log(f"  Kodi: dropped cached {t.get('url')}", file_only=True)
                    dropped += 1
        before = (kodi.call("VideoLibrary.GetMusicVideos", {"properties": ["file"]}) or {}
                  ).get("musicvideos") or []
        nfo_stems = {n[:-4] for n in nfos}
        kodi_root = None
        refresh = []
        known = set()
        for mv in before:
            f = (mv.get("file") or "").replace("\\", "/")
            for stem in nfo_stems | {v.rsplit(".", 1)[0] for v in vids}:
                ext = f[f.rfind("."):] if "." in f else ""
                if f.endswith("/" + stem + ext):
                    known.add(stem)
                    kodi_root = kodi_root or f[:len(f) - len(stem + ext)]
                    if stem in nfo_stems and (root / (stem + ext)).exists():
                        refresh.append(mv["musicvideoid"])
                    break
        scanned = False
        new = {}                                # clips with an .nfo from this run that Kodi doesn't have
        if getattr(kodi, "adds_new", True):
            for stem in sorted(nfo_stems - known):
                video = next((root / (stem + e) for e in sorted(VIDEO_EXTS) if (root / (stem + e)).exists()), None)
                if video:
                    new[stem] = video
        if vids or new:
            kodi.wait_idle()  # a scan asked while Kodi scans or cleans would stop that instead
            for video in new.values():
                nudge(video)
            kodi.call("VideoLibrary.Scan", {"directory": kodi_root or "", "showdialogs": False})
            kodi.wait_scan()
            scanned = True
        for mid in refresh:
            kodi.call("VideoLibrary.RefreshMusicVideo", {"musicvideoid": mid})
        if vids:
            kodi.call("VideoLibrary.Clean", {"showdialogs": False})
        missing = []
        if new:
            files = [(mv.get("file") or "").replace("\\", "/") for mv in
                     (kodi.call("VideoLibrary.GetMusicVideos", {"properties": ["file"]}) or {}).get("musicvideos") or []]
            missing = [v.name for stem, v in new.items()
                       if not any(f.endswith("/" + stem + v.suffix) for f in files)]
            for name in missing:
                log(f"Kodi: {name} didn't get into the library")
        log(f"Kodi: {dropped} cached picture(s) dropped, "
            + ("library scanned, " if scanned else "")
            + (f"{len(new) - len(missing)} clip(s) added, " if new else "")
            + f"{len(refresh)} clip(s) re-read"
            + (", old entries being cleaned up" if vids else ""))
    except KodiError as e:
        log(f"Kodi: {e} - do Update + Clean library by hand")


def kodi_drop_stale(kodi, root):
    """Every picture Kodi has cached from this folder - full size and the
    smaller copies remote apps get - is compared with the file itself: Kodi
    notes its time and size when caching ('d<mtime>s<size>'). Stale copies
    are dropped; Kodi loads them fresh the next time they're shown."""
    arts = {}
    for dp, dns, fns in os.walk(root):
        dns[:] = [d for d in dns if d != BACKUP_DIRNAME and not d.startswith(".")]
        for f in fns:
            if ART_FILE_RE.search(f):
                rel = Path(dp, f).relative_to(root).as_posix()
                arts.setdefault(unicodedata.normalize("NFC", f), []).append(rel)
    log(f"Kodi: comparing its cached pictures with the {sum(map(len, arts.values()))} on the share")
    try:
        kodi.call("JSONRPC.Ping", timeout=10)
        try:
            res = kodi.call("Textures.GetTextures", {"properties": ["url", "imagehash"]}, timeout=120)
            hashes = True
        except KodiError:      # an old Kodi without 'imagehash': drop them all, it's safe
            res = kodi.call("Textures.GetTextures", {"properties": ["url"]}, timeout=120)
            hashes = False
        dropped = fresh = 0
        cands, prefixes = [], {}
        for t in (res or {}).get("textures") or []:
            pth = kodi_path(t.get("url"))
            rel = max((r for r in arts.get(pth.rsplit("/", 1)[-1], [])
                       if pth.endswith("/" + unicodedata.normalize("NFC", r))), key=len, default=None)
            if rel is not None:
                pre = pth[:len(pth) - len(unicodedata.normalize("NFC", rel))]
                cands.append((t, rel, pre))
                prefixes[pre] = prefixes.get(pre, 0) + 1
        kodi_root = max(prefixes, key=prefixes.get) if prefixes else None   # Kodi's path to this folder
        for t, rel, pre in cands:
            if pre != kodi_root:
                continue                # e.g. a picture in the .originals backup folder
            if hashes:
                try:
                    st = (root / rel).stat()
                    if t.get("imagehash") == f"d{int(st.st_mtime)}s{st.st_size}":
                        fresh += 1
                        continue
                except OSError:
                    pass
            kodi.call("Textures.RemoveTexture", {"textureid": t["textureid"]})
            log(f"  Kodi: dropped cached {t.get('url')}", file_only=True)
            dropped += 1
        log(f"Kodi: {dropped} stale cached picture(s) dropped, {fresh} already up to date"
            + ("" if hashes else " (this Kodi doesn't say which are stale, so all were dropped)"))
    except KodiError as e:
        log(f"Kodi: {e}.")


def write_json(path, selected, plans, results):
    out = []
    for c in selected:
        p = plans.get(c["rel"]) or {}
        after = (Path(c["rel"]).with_name(p["stem"] + ".mkv").as_posix()
                 if p.get("actions") and p.get("stem") else c["rel"])
        out.append({"before": c["rel"], "after": after, "status": c["status"],
                    "status_text": STATUS_TEXT.get(c["status"], c["status"]),
                    "note": c.get("note") or "", "artists": p.get("home") or [],
                    "credits": [cr["name"] for cr in c.get("credits") or []],
                    "title": p.get("title") or "", "album": p.get("album") or "",
                    "year": c.get("year") or "", "genres": p.get("genres") or [],
                    "actions": p.get("actions") or [], "result": results.get(c["rel"])})
    tmp = Path(path).with_name(Path(path).name + ".tmp")
    tmp.write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, path)


def latest_undo_log():
    logs = sorted(WORKDIR.glob("undo-*.jsonl"), key=lambda x: x.stat().st_mtime)
    return logs[-1] if logs else None


def parse_args(argv=None):
    cfgdir = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) / "mvtag"
    cachedir = Path(os.environ.get("XDG_CACHE_HOME", Path.home() / ".cache")) / "mvtag"
    ap = argparse.ArgumentParser(
        description="Tidy up a Kodi music video collection (report first, --apply to change).",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter)
    ap.add_argument("source", help="user@host:/path (mounted via sshfs) or a local directory")
    ap.add_argument("--apply", action="store_true", help="actually change files")
    ap.add_argument("--match", help="only clips whose path contains this (case-insensitive)")
    ap.add_argument("--only", metavar="PATH", help="only this clip: its path relative to the source, exactly")
    ap.add_argument("--limit", type=int, default=0, help="only the first N (matching) clips")
    ap.add_argument("--refresh", action="store_true",
                    help="ignore what earlier runs stored in the .nfo files and look clips up again")
    ap.add_argument("--offline", action="store_true", help="no network, use cached answers only")
    ap.add_argument("--no-acoustid", action="store_true", help="don't fingerprint audio")
    ap.add_argument("--no-art", action="store_true", help="don't create artwork")
    ap.add_argument("--redo-art", action="store_true", help="replace existing artwork too")
    ap.add_argument("--json", metavar="FILE", help="also write what happens to each selected clip as JSON")
    ap.add_argument("--fix-frames", action="store_true",
                    help="find video-frame artwork that came out white, black or flat and pick better frames")
    ap.add_argument("--recheck-covers", action="store_true",
                    help="ask the Cover Art Archive again about every cover remembered as missing")
    ap.add_argument("--delete-originals", action="store_true",
                    help=f"delete files after remuxing instead of moving them to {BACKUP_DIRNAME}/")
    ap.add_argument("--undo", metavar="LOGFILE", help="revert the changes recorded in an undo log")
    ap.add_argument("--kodi-refresh", metavar="LOGFILE", nargs="?", const="latest",
                    help="only tell Kodi about the changes of a run (default: the last one); "
                         "'all' = drop every cached picture of the folder that no longer matches its file")
    ap.add_argument("--no-kodi", action="store_true",
                    help="don't tell Kodi about changes even if kodi.conf exists")
    ap.add_argument("--config", default=str(cfgdir / "config.toml"))
    ap.add_argument("--acoustid-conf", default=str(cfgdir / "acoustid.conf"))
    ap.add_argument("--kodi-conf", default=str(cfgdir / "kodi.conf"))
    ap.add_argument("--workdir", default=str(cachedir))
    return ap.parse_args(argv)


def _interrupted(signum, frame):
    raise KeyboardInterrupt


def main(argv=None):
    run(parse_args(argv))


def run(args, kodi=None):
    """What the command does, for args from parse_args(). kodi: something with Kodi's call(method,
    params) to tell it about changes (kodi.conf otherwise). Ends with SystemExit where the command would."""
    global WORKDIR, LOGFILE, HAS_ZSCALE, MKVPROPEDIT
    WORKDIR = Path(args.workdir).expanduser()
    WORKDIR.mkdir(parents=True, exist_ok=True)
    LOGFILE = WORKDIR / "mvtag.log"
    try:  # only Python's main interpreter (not a Kodi add-on's) on its main thread can
        signal.signal(signal.SIGTERM, _interrupted)
        signal.signal(signal.SIGHUP, _interrupted)
    except ValueError:
        pass
    log(f"=== mvtag {' '.join(sys.argv[1:]) if kodi is None else (args.only or args.match or '')}",
        file_only=True)

    for tool in (FFMPEG, FFPROBE):
        if not (shutil.which(tool) or os.path.isfile(tool)):
            die(f"{tool} not found")
    cfg = load_config(Path(args.config).expanduser())
    akeys = load_acoustid(Path(args.acoustid_conf).expanduser())
    if not akeys and not args.no_acoustid:
        warn_once("akeys", f"no AcoustID key in {args.acoustid_conf}, audio fingerprinting off")
    if not cfg["contact"]:
        warn_once("contact", "set 'contact' in the config, MusicBrainz asks for it")
    HAS_ZSCALE = " zscale " in subprocess.run([FFMPEG, "-hide_banner", "-filters"],
                                              capture_output=True, text=True).stdout
    MKVPROPEDIT = shutil.which("mkvpropedit")

    if kodi is None and not args.no_kodi:
        kodi = load_kodi(Path(args.kodi_conf).expanduser(), args.source)
    if args.kodi_refresh and not kodi:
        die(f"no {args.kodi_conf} - see the top of this script for what goes in it")

    root, mnt = open_source(args.source)
    if args.undo or args.kodi_refresh:
        try:
            if args.kodi_refresh == "all":
                kodi_drop_stale(kodi, root)
                return
            lf = Path(args.undo or args.kodi_refresh).expanduser()
            if args.kodi_refresh == "latest":
                lf = latest_undo_log()
                if not lf:
                    die(f"no undo logs in {WORKDIR}")
            if args.undo:
                do_undo(root, lf)
            if kodi:
                log(f"telling Kodi about {lf.name}")
                kodi_sync(kodi, root, [json.loads(l) for l in lf.read_text(encoding="utf-8").splitlines()
                                       if l.strip()])
        finally:
            if mnt:
                unmount(mnt)
        return

    state = load_state()
    key = args.source.rstrip("/") if mnt else str(root)
    sstate = state.setdefault("sources", {}).setdefault(key, {})
    fcache = sstate.setdefault("files", {})
    caa_missing = set(state.setdefault("caa_missing", []))
    ua = f"mvtag/{VERSION} ( {cfg['contact'] or 'private use'} )"
    ctx = Ctx(cfg, args, Web(WORKDIR, ua, args.offline), akeys, state)
    ok = fail = 0
    try:
        clips, dir_names = scan(ctx, root, fcache)
        save_state(state)
        selected = [c for c in clips if (not args.match or args.match.casefold() in c["rel"].casefold())
                    and (not args.only or c["rel"] == args.only)]
        if args.limit:
            selected = selected[:args.limit]
        sel = {c["rel"] for c in selected}
        log(f"{len(clips)} clips, {len(selected)} selected"
            + (" (others counted from their names only)" if len(selected) < len(clips) else ""))

        for i, c in enumerate(clips, 1):
            if c["rel"] in sel:
                identify(ctx, c, root / c["rel"])
                apply_file_overrides(ctx, c)
                who = (retry_artist(ctx, c) if c["status"] in ("local", "conflict")
                       and not args.offline else None)
                if who:     # the verdict comes after the second try, once all clips are read
                    word = "not found yet" if c["status"] == "local" else "unsure yet"
                    log(f"[{i}/{len(clips)}] {word:13s} {c['rel']} - will try {who}'s own songs next")
                else:
                    log(f"[{i}/{len(clips)}] {STATUS_TEXT.get(c['status'], c['status']):13s} {c['rel']}",
                        file_only=bool(c.get("remembered")))
                if i % 25 == 0:
                    save_state(state)
            else:
                quick_local(ctx, c)
                apply_file_overrides(ctx, c)
        save_state(state)
        mbids = known_mbids(clips)
        retry = [c for c in clips if c["rel"] in sel and c["status"] in ("local", "conflict")]
        if retry and not args.offline:
            found = 0
            for c in retry:
                if second_chance(ctx, c, mbids):
                    apply_file_overrides(ctx, c)
                    found += 1
                    log(f"second try found: {c['rel']} -> {c['base_title']}")
                elif retry_artist(ctx, c):
                    log(f"second try found nothing either: {c['rel']} stays "
                        f"'{STATUS_TEXT.get(c['status'], c['status'])}'")
            log(f"second try (artist search): {found} of {len(retry)} more found")
            save_state(state)

        split_known(ctx, clips)
        merges = canonicalize(ctx, clips)
        counts = main_counts(clips)
        plans = {c["rel"]: plan_clip(ctx, c, counts) for c in clips}
        recovered = recheck_covers(ctx, state) if args.recheck_covers else set()
        caa_missing = set(state.get("caa_missing", []))
        finish_plans(ctx, clips, plans, dir_names, caa_missing, recovered)
        if args.fix_frames and not args.no_art:
            fix_frames(ctx, root, clips, plans, sel)
        summary, changed = write_reports(ctx, clips, plans, merges, counts, selected)

        log(summary)
        for c in changed[:12]:
            p = plans[c["rel"]]
            progress(f"  {c['rel']}\n    -> {Path(c['rel']).with_name(p['stem'] + '.mkv')}"
                     f"   [{', '.join(p['actions'])}]", "\n")
        if len(changed) > 12:
            progress(f"  ... and {len(changed) - 12} more", "\n")
        log(f"{len(changed)} of {len(selected)} clips would change. "
            f"Full report: {WORKDIR / 'report.html'}")

        results = {}
        if args.json:
            write_json(args.json, selected, plans, results)
        if not args.apply:
            if changed:
                log("nothing was changed - run again with --apply when the report looks right")
            return

        todo = [c for c in changed if c["status"] not in ("error", "skip")]
        undo = Undo(WORKDIR / f"undo-{datetime.now():%Y%m%d-%H%M%S}.jsonl")
        log(f"applying {len(todo)} clips, undo log: {undo.path}")
        for i, c in enumerate(todo, 1):
            p = plans[c["rel"]]
            log(f"[{i}/{len(todo)}] {c['rel']}  [{', '.join(p['actions'])}]")
            try:
                apply_clip(ctx, root, c, p, undo)
                ok += 1
                results[c["rel"]] = "ok"
            except (OSError, RuntimeError, subprocess.SubprocessError) as e:
                fail += 1
                results[c["rel"]] = f"failed: {e}"
                log(f"  FAILED: {e}")
            state["caa_missing"] = sorted(set(state.get("caa_missing", [])))
            save_state(state)
        ops = ([json.loads(l) for l in undo.path.read_text(encoding="utf-8").splitlines() if l.strip()]
               if undo.path.exists() else [])
        if kodi and ops:
            kodi_sync(kodi, root, ops)
            log(f"done: {ok} ok, {fail} failed.")
        else:
            imgs, nfos, vids = touched(ops)
            hint = ("In Kodi: Update library, then Clean library." if vids else
                    "In Kodi: refresh the changed clips (Information -> Refresh)." if nfos else
                    "Kodi shows the new pictures within a day." if imgs else "")
            if (imgs or nfos or vids) and not kodi and not args.no_kodi:
                hint += (" (mvtag does this for you when Kodi allows remote control by applications, or"
                         " with a kodi.conf - see the top of the script.)")
            log(f"done: {ok} ok, {fail} failed. {hint}".rstrip())
        log(f"to revert this run: mvtag {args.source} --undo {undo.path}")
        if args.json:
            write_json(args.json, selected, plans, results)
    except KeyboardInterrupt:
        progress("", "\n")
        log("interrupted, cleaning up")
        for f in CLEANUP:
            try:
                f.unlink()
            except OSError:
                pass
        sys.exit(130)
    finally:
        save_state(state)
        if mnt:
            unmount(mnt)


if __name__ == "__main__":
    main()
