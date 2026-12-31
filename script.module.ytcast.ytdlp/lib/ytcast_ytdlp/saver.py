# Copyright 2026 Eugeniusz-Gienek
# Licensed under the MIT License, see LICENSE.txt
"""Saving a YouTube video into a Kodi music video library on this machine, the way mvget does it on a server.

- yt-dlp gets the best video up to the chosen height (SDR first, VP9 before AV1, which few boxes decode) and the
  best original sound (not a dubbed track, not YouTube's "stable volume" version), with the thumbnail
- video above 1080p, or AV1, becomes HEVC on the graphics chip (VAAPI), when it can; HEVC and up to 1080p VP9 or
  H.264 are only repacked; the sound is never touched; the result is an MKV with YouTube's title, artist, date and
  the video's address in its tags
- it goes into the library folder (a temporary name first), the thumbnail too when mvtag's picture check likes it
- then mvtag tidies it like the rest of the collection: MusicBrainz by the video's address, then by name, the
  collection's spellings and filing rules, "ARTIST - Title.mkv", .nfo and artwork; and tells Kodi

The downloads go to a hidden folder in the library folder (same disk, so nothing is copied twice, and the box's
own small disk stays out of it). Plain Python: Kodi only through rpc(request text) -> answer text.
"""

import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time

WORK = ".ytcast-saving"
QP = 22  # VAAPI's constant quantizer: about the size of YouTube's 4K VP9, with no visible loss
CONTACT = "https://github.com/Eugeniusz-Gienek/kodi-addons"  # for MusicBrainz, which asks every tool for one
VIDEO_EXTS = {".mkv", ".mp4", ".m4v", ".webm", ".mov"}
MKV_SUB_COPY = {"subrip", "srt", "ass", "ssa", "webvtt"}
SUB_TO_SRT = {"mov_text", "text"}
HDR_TRANSFERS = {"smpte2084", "arib-std-b67"}
COLOR_TAGS = [
    ("color_primaries", "-color_primaries", {"bt709", "bt2020", "smpte170m", "bt470bg", "smpte432"}),
    ("color_transfer", "-color_trc", {"bt709", "smpte2084", "arib-std-b67", "smpte170m", "bt2020-10",
                                      "iec61966-2-1", "gamma22"}),
    ("color_space", "-colorspace", {"bt709", "bt2020nc", "bt2020c", "smpte170m", "bt470bg"}),
    ("color_range", "-color_range", {"tv", "pc"}),
]
SURE = {"musicbrainz", "acoustid", "override"}  # mvtag found it, or you told it
LIBRARY_START = 15  # seconds a library scan gets to start before "it didn't take it" (a short one may be over)
MVTAG_RETRY = 20  # seconds before mvtag looks a video up once more, when MusicBrainz or the network failed it


class SaveError(Exception):
    """kind: python, ffmpeg, folder, space, lookup, download, convert, tagging"""

    def __init__(self, kind, message):
        Exception.__init__(self, message)
        self.kind = kind


class Cancelled(Exception):
    pass


# ------------------------------------------------------------------ tools --

def find_tools(folders=()):
    """(ffmpeg, ffprobe), from the first of folders that has both, else PATH; None when there aren't any"""
    names = [("ffmpeg.exe", "ffprobe.exe"), ("ffmpeg", "ffprobe")] if os.name == "nt" else [("ffmpeg", "ffprobe")]
    for folder in folders:
        for ffmpeg, ffprobe in names:
            pair = (os.path.join(folder, ffmpeg), os.path.join(folder, ffprobe))
            if all(os.path.isfile(x) and os.access(x, os.X_OK) for x in pair):
                return pair
    pair = (shutil.which("ffmpeg"), shutil.which("ffprobe"))
    return pair if all(pair) else None


def vaapi_device(folder="/dev/dri"):
    """The graphics chip's render node, for VAAPI; None without one"""
    try:
        nodes = sorted(n for n in os.listdir(folder) if n.startswith("renderD"))
    except OSError:
        return None
    return os.path.join(folder, nodes[0]) if nodes else None


def ffprobe(ffprobe_path, path):
    r = subprocess.run([ffprobe_path, "-v", "error", "-print_format", "json", "-show_format", "-show_streams",
                        str(path)], capture_output=True, text=True, errors="replace", timeout=300)
    if r.returncode != 0:
        raise SaveError("convert", "ffprobe can't read it: %s" % r.stderr.strip()[:200])
    return json.loads(r.stdout)


def _f(x):
    try:
        return float(x)
    except (TypeError, ValueError):
        return None


def analyze(info):
    """The parts of ffprobe's answer that decide what happens to the file (as mvget)"""
    streams = info.get("streams", [])
    vids = [s for s in streams if s.get("codec_type") == "video"
            and not (s.get("disposition") or {}).get("attached_pic")
            and s.get("codec_name") not in ("mjpeg", "png", "bmp", "gif")]
    if not vids:
        raise SaveError("convert", "there's no video in it")
    v = max(vids, key=lambda s: (s.get("width") or 0) * (s.get("height") or 0))
    pix = v.get("pix_fmt") or ""
    fps = None
    try:
        n, d = (v.get("avg_frame_rate") or v.get("r_frame_rate") or "0/1").split("/")
        fps = float(n) / float(d) if float(d) else None
    except ValueError:
        pass
    color = []
    for key, option, allowed in COLOR_TAGS:
        if v.get(key) in allowed:
            color += [option, v[key]]
    subs = []
    for s in streams:
        if s.get("codec_type") == "subtitle":
            c = s.get("codec_name") or ""
            if c in MKV_SUB_COPY:
                subs.append([s["index"], "copy"])
            elif c in SUB_TO_SRT:
                subs.append([s["index"], "srt"])
    return {"vidx": v["index"], "codec": v.get("codec_name") or "?", "width": v.get("width") or 0,
            "height": v.get("height") or 0, "ten_bit": bool(re.search(r"p010|p016|p10|p12|p16", pix)),
            "hdr": v.get("color_transfer") in HDR_TRANSFERS, "fps": fps,
            "duration": _f((info.get("format") or {}).get("duration")) or _f(v.get("duration")),
            "n_audio": sum(1 for s in streams if s.get("codec_type") == "audio"), "subs": subs, "color": color}


def describe(a):
    return "%s %dx%d%s%s%s" % (a["codec"], a["width"], a["height"], " 10-bit" if a["ten_bit"] else "",
                               " HDR" if a["hdr"] else "", " %.0ffps" % a["fps"] if a["fps"] else "")


def needs_encode(a):
    """What a Chromebox-class box can't play smoothly: above 1080p unless HEVC, and AV1"""
    return a["codec"] != "hevc" and (a["height"] > 1080 or a["codec"] == "av1")


def convert_cmd(ffmpeg, src, out, a, meta, mode, device=None, sound=None):
    """mode: copy (repack), vaapi-hw (decoded and encoded on the chip), vaapi (decoded by the processor).
    sound: (file, seconds it comes later), to be taken instead of the one in src"""
    cmd = [ffmpeg, "-hide_banner", "-nostdin", "-y", "-loglevel", "error", "-progress", "pipe:1", "-nostats"]
    if mode != "copy":
        cmd += ["-init_hw_device", "vaapi=va:%s" % device, "-filter_hw_device", "va"]
        if mode == "vaapi-hw":
            cmd += ["-hwaccel", "vaapi", "-hwaccel_output_format", "vaapi"]
    cmd += ["-i", str(src)] + (["-itsoffset", "%.3f" % sound[1], "-i", str(sound[0])] if sound else [])
    cmd += ["-map", "0:%d" % a["vidx"], "-map", "1:a:0" if sound else "0:a?"]
    for index, _ in a["subs"]:
        cmd += ["-map", "0:%d" % index]
    cmd += ["-map_metadata:g", "-1", "-c:a", "copy"]
    if mode == "copy":
        cmd += ["-c:v", "copy"]
    else:
        if mode == "vaapi":
            cmd += ["-vf", "format=%s,hwupload" % ("p010" if a["ten_bit"] else "nv12")]
        gop = max(24, min(600, round((a["fps"] or 25) * 5)))
        cmd += ["-c:v", "hevc_vaapi", "-qp", str(QP), "-g", str(gop),
                "-profile:v", "main10" if a["ten_bit"] else "main"] + a["color"]
    for i, (_, codec) in enumerate(a["subs"]):
        cmd += ["-c:s:%d" % i, codec]
    for key, value in meta.items():
        if value:
            cmd += ["-metadata", "%s=%s" % (key, value)]
    return cmd + ["-fps_mode", "passthrough", "-max_muxing_queue_size", "4096", "-f", "matroska", str(out)]


# ----------------------------------------------------------------- naming --

DASH_RE = re.compile(r"\s+[-\u2013\u2014]\s+")


def safe_fn(s, limit=150):
    s = s.replace("/", "-").replace("\\", "-").replace(":", " -").replace("|", "-")
    s = re.sub(r'[*?"<>\x00-\x1f]', "", s)
    s = re.sub(r"\s+", " ", s).strip(" .")
    return s[:limit].rstrip(" .") or "video"


def clean_channel(channel):
    channel = (channel or "").strip()
    cleaned = re.sub(r"\s*-\s*Topic$", "", channel)
    cleaned = re.sub(r"VEVO$", "", cleaned)
    cleaned = re.sub(r"\s*\b(official(\s+(channel|youtube|page|music))?|music|tv)$", "", cleaned, flags=re.I)
    return cleaned.strip(" -") or channel


# a channel that puts up other people's videos: its name isn't the performer's
LABEL_RE = re.compile(r"\b(records?|recordings?|musi[ck]|media|entertainment|productions?|label|vevo|tv|radio|magazine|"
                      r"festival|topic)\b|music$", re.I)
# "(Metal Cover)": what else may stand by the word when it doesn't name the original artist
COVER_WORDS = set("""a an the cover covers version song music video official full band live studio session acoustic
unplugged piano guitar bass drum drums violin cello harp vocal vocals female male metal rock punk pop folk power
gothic symphonic orchestral epic heavy melodic death black doom industrial electronic synthwave medieval celtic
christmas new hd 4k lyric lyrics audio""".split())


def _same(a, b):
    from . import mvtag
    fa, fb = mvtag.fold(a), mvtag.fold(b)
    return bool(fa and fb) and (fa == fb or (min(len(fa), len(fb)) >= 4 and (fa in fb or fb in fa)) or
                                mvtag.sim(a, b) >= 0.8)


def find_cover(info):
    """(performer, song, original artist or "", guests) when the title says the video is a cover and by whom, or
    that it's a cover while the channel is somebody other than the artist in front. Else None.

    YouTube's own music details name the original then, and so would MusicBrainz. The performer is the channel (a
    band's channel has the name it goes by today, the title may have an old one), unless the channel is a label's,
    a guest's or the original artist's: then it's the one the title names."""
    from . import mvtag
    title = (info.get("title") or "").strip()
    raw_channel = info.get("channel") or info.get("uploader") or ""
    channel = clean_channel(raw_channel)
    label = not channel or bool(LABEL_RE.search(raw_channel))
    artist, rest = mvtag._parse_stem(title)
    named = mvtag.split_cover(artist, rest)
    if named:
        who, song, original = named
        parts = mvtag.FEAT_SPLIT.split(who, maxsplit=1)
        performer = parts[0].strip()
        guests = [g for g in map(mvtag.clean_person, mvtag.split_people(parts[1])) if g] if len(parts) > 1 else []
        everyone = [performer] + mvtag.split_people(performer) + guests
        if not label and not _same(channel, original) and not any(_same(channel, n) for n in everyone):
            performer = channel
        return performer, song, original, guests
    if not artist or label or _same(channel, artist):
        return None
    for group in re.findall(r"[(\[]([^()\[\]]*)[)\]]", rest) + mvtag.DASH_RE.split(rest)[1:]:
        words = [w.casefold() for w in re.findall(r"[\w']+", group)]
        if "cover" in words and all(w in COVER_WORDS for w in words):  # "(Metal Cover)": nobody named
            song = rest.replace(group, "").replace("()", "").replace("[]", "").strip(" -\u2013\u2014")
            return channel, song, artist, []
    return None


def may_be_cover(info, artists):
    """The title doesn't say cover, but the description does, and the channel isn't one of the artists found (nor a
    label's): worth a look"""
    raw = info.get("channel") or info.get("uploader") or ""
    channel = clean_channel(raw)
    if not channel or LABEL_RE.search(raw) or any(_same(channel, a) for a in artists):
        return False
    text = "%s\n%s" % (info.get("title") or "", (info.get("description") or "")[:1500])
    return bool(re.search(r"\b(cover(ed|s)?|originally (performed |recorded )?by|original (song|artist|by))\b", text, re.I))


def pick_name(info, fallback="video"):
    """('ARTIST - Title' to start with, MKV tags) from YouTube's details, as mvget; mvtag polishes both"""
    title = (info.get("title") or "").strip()
    artists = info.get("artists") or ([info["artist"]] if info.get("artist") else [])
    artist = artists[0] if artists else ""
    track = (info.get("track") or "").strip()
    channel = clean_channel(info.get("channel") or info.get("uploader") or "")
    cover = find_cover(info)
    if cover:
        from . import mvtag
        t_artist, song, original, guests = cover
        t_title = _clean_track(song)
        if guests and "feat." not in t_title:
            t_title += " (feat. %s)" % mvtag.join_names(guests)
        t_title = mvtag.cover_title(t_title, original)
        base = "%s - %s" % (t_artist, t_title)
    elif artist and track:
        base, t_artist, t_title = "%s - %s" % (artist, track), artist, track
        extra = DASH_RE.split(title, 1)[-1] if DASH_RE.search(title) else title
        for group in re.findall(r"[(\[][^)\]]*[)\]]", extra):  # keeps "(Metal Version)" and such
            if group.lower().strip("()[]") not in track.lower() and not re.search(
                    r"official|video|lyric|visuali[sz]er|audio|hd|4k|uhd", group, re.I):
                base += " " + group
    elif title and _parse_title(title)[0]:
        # mvtag's reading of it: "ARTIST - Title", also "ARTIST 'Title' - Official Video" as labels name them
        t_artist, t_title = _parse_title(title)
        t_title = _clean_track(t_title)
        base = "%s - %s" % (t_artist, t_title)
    elif title and channel:
        t_title = _clean_track(title)
        base, t_artist = "%s - %s" % (channel, t_title), channel
    else:
        base, t_artist, t_title = title or fallback, "", title or fallback
    date = info.get("release_date") or info.get("upload_date") or ""
    if re.fullmatch(r"\d{8}", date):
        date = "%s-%s-%s" % (date[:4], date[4:6], date[6:])
    url = info.get("webpage_url") or info.get("original_url") or ""
    tags = {"title": t_title.strip(), "artist": t_artist.strip(), "album": info.get("album") or "",
            "date": date, "purl": url, "comment": url}
    return safe_fn(base), tags


def _parse_title(title):
    from . import mvtag
    return mvtag.parse_stem(title)


NOISE_RE = re.compile(r"official|video|lyric|visuali[sz]er|audio|hd|4k|uhd", re.I)


def _clean_track(title):
    """"Dark Christmas (Official Video)" -> "Dark Christmas", "Ice Queen (Live)" stays: mvtag's reading of a
    title, so the name is right also when mvtag can't look the video up"""
    from . import mvtag
    base, quals, feats = mvtag.clean_title(title)
    base = (base or "").strip()
    if not base:
        return title
    base += "".join(" (%s)" % q for q in quals if not NOISE_RE.search(q))
    if feats:
        base += " (feat. %s)" % ", ".join(feats)
    return base


def free_name(folder, base, ext=".mkv"):
    taken = {n.casefold() for n in os.listdir(folder)}
    name, i = base + ext, 2
    while name.casefold() in taken or (".%s.ytcast-part" % name).casefold() in taken:
        name = "%s (%d)%s" % (base, i, ext)
        i += 1
    return name


def human(n):
    for unit in ("B", "KiB", "MiB", "GiB"):
        if abs(n) < 1024 or unit == "GiB":
            return ("%.1f %s" % (n, unit)) if unit != "B" else "%d B" % n
        n /= 1024.0


# ------------------------------------------------------------------ saver --

class Saver(object):
    """Saves YouTube videos with an Engine's yt-dlp. data_dir: where mvtag keeps its config and cache.
    tool_folders: where to look for ffmpeg first. rpc: Kodi's JSON-RPC (None: Kodi isn't told)."""

    def __init__(self, engine, data_dir, log=None, tool_folders=(), rpc=None, device=None):
        self.engine = engine
        self.dir = data_dir
        self.log = log or (lambda message: None)
        self.tool_folders = list(tool_folders)
        self.rpc = rpc
        self.device = device

    def save(self, video_id, library, max_height=2160, hevc=True, av1=False, status=None, cancelled=None):
        """Saves one video into library. status(step, fraction or None) as it goes: looking, video, audio,
        convert, repack, tagging, library. Returns mvtag's word on it (file, title, artists, sure, ...),
        better_sound and better_picture: whether they're YouTube Premium's, login: None or why the login for that wasn't used (see
        premium.Trouble's kinds), and in_library: True once Kodi has it, False when Kodi's scan didn't take it (the folder isn't a music
        video source there), None when that couldn't be told.
        Raises SaveError, or Cancelled when cancelled() turns true."""
        status = status or (lambda step, fraction=None: None)
        cancelled = cancelled or (lambda: False)
        if sys.version_info < (3, 11):
            raise SaveError("python", "Python %d.%d" % sys.version_info[:2])
        tools = find_tools(self.tool_folders)
        if not tools:
            raise SaveError("ffmpeg", "ffmpeg and ffprobe not found")
        if not library or not os.path.isdir(library) or not os.access(library, os.W_OK):
            raise SaveError("folder", library or "")
        if not self.engine.ready():
            status("looking")
            try:
                self.engine.prepare()
            except Exception as e:
                raise SaveError("lookup", str(e))
        work_root = os.path.join(library, WORK)
        work = os.path.join(work_root, "%s-%d" % (video_id, int(time.time())))
        try:
            os.makedirs(work)
            open(os.path.join(work_root, ".nomedia"), "a").close()  # Kodi leaves it alone
        except OSError as e:
            raise SaveError("folder", "%s: %s" % (library, e))
        try:
            media, info, thumb = self._download(video_id, work, tools, max_height, hevc, av1, status, cancelled,
                                                library)
            media, sound, login, better = self._premium(video_id, media, info, work, tools, library, av1, status, cancelled)
            out = os.path.join(work, "out.mkv")
            base, tags = pick_name(info)
            kept = self._make_mkv(media, out, tags, tools, hevc, status, cancelled, sound)
            name = self._place(out, library, base)
            self._thumbnail(thumb, library, name, tools)
            result = self._tag(library, name, tools, work, status, cancelled, tags)
            if result["sure"] and "links this video" not in result["note"] and may_be_cover(info, result["artists"]):
                result["sure"] = False
                self.log("  %s's channel and description say this may be a cover, not %s's own"
                         % (info.get("channel") or "The", " / ".join(result["artists"]) or "the artist"))
            result["kept"] = kept
            result["better_sound"], result["better_picture"], result["login"] = bool(sound), better, login
            result["in_library"] = (self._into_library(library, os.path.basename(result["file"]), status)
                                    if self.rpc else None)
            return result
        finally:
            shutil.rmtree(work, ignore_errors=True)
            try:
                if set(os.listdir(work_root)) <= {".nomedia"}:
                    shutil.rmtree(work_root, ignore_errors=True)
            except OSError:
                pass

    # --- downloading

    def _download(self, video_id, work, tools, max_height, hevc, av1, status, cancelled, library):
        status("looking")
        height = int(max_height)
        sort = ["hdr:sdr", "res:%d" % height, "fps"] + ([] if av1 else ["vcodec:vp9"]) + ["br"]
        progress = {"part": None}

        with self.engine.using_ytdlp() as module:
            stop = getattr(getattr(module, "utils", None), "DownloadCancelled", Cancelled)

            def hook(d):
                if cancelled():
                    raise stop("cancelled")
                if d.get("status") != "downloading":
                    return
                fmt = d.get("info_dict") or {}
                part = "video" if fmt.get("vcodec") not in (None, "none") else "audio"
                progress["part"] = part
                total = d.get("total_bytes") or d.get("total_bytes_estimate")
                fraction = min(1.0, float(d.get("downloaded_bytes") or 0) / total) if total else None
                status(part, fraction)

            options = self.engine.options(
                format="bv*[height<={h}]+ba[format_id!*=drc]/bv*[height<={h}]+ba/b[height<={h}]/b".format(h=height),
                format_sort=sort, outtmpl={"default": os.path.join(work, "media.%(ext)s")},
                merge_output_format="mkv", writethumbnail=True, ffmpeg_location=os.path.dirname(tools[0]),
                postprocessors=[{"key": "FFmpegThumbnailsConvertor", "format": "jpg", "when": "before_dl"}],
                progress_hooks=[hook], retries=10, fragment_retries=10, overwrites=True)
            url = "https://www.youtube.com/watch?v=" + video_id
            try:
                with module.YoutubeDL(options) as ydl:
                    info = ydl.extract_info(url, download=False)
                    self._check_space(info, library, hevc)
                    if cancelled():
                        raise Cancelled()
                    info = ydl.process_ie_result(info, download=True)
            except (SaveError, Cancelled):
                raise
            except Exception as e:
                if cancelled() or isinstance(e, stop):
                    raise Cancelled()
                message = str(e).replace("ERROR: ", "").split("\n")[0][:300]
                raise SaveError("download" if progress["part"] else "lookup", message)
        for fmt in info.get("requested_formats") or [info]:
            if fmt.get("vcodec") not in (None, "none"):
                self.log("  video: %sp %s %sfps %s (format %s)" % (fmt.get("height"), fmt.get("vcodec"),
                         fmt.get("fps") or "", fmt.get("dynamic_range") or "", fmt.get("format_id")))
            if fmt.get("acodec") not in (None, "none"):
                self.log("  sound: %s %sk %s (format %s)" % (fmt.get("acodec"), round(fmt.get("abr") or 0),
                         fmt.get("language") or "", fmt.get("format_id")))
        media = next((os.path.join(work, n) for n in sorted(os.listdir(work))
                      if n.startswith("media.") and os.path.splitext(n)[1].lower() in VIDEO_EXTS), None)
        if not media:
            raise SaveError("download", "yt-dlp finished, but there's no video file")
        thumb = os.path.join(work, "media.jpg")
        return media, info, thumb if os.path.isfile(thumb) else None

    def _check_space(self, info, library, hevc):
        """Room for the download and, above 1080p, the converted copy next to it"""
        duration = info.get("duration") or 0
        size, tall = 0, False
        for fmt in info.get("requested_formats") or [info]:
            size += fmt.get("filesize") or fmt.get("filesize_approx") or (fmt.get("tbr") or 0) * duration * 125
            tall = tall or (fmt.get("height") or 0) > 1080 or str(fmt.get("vcodec") or "").startswith("av01")
        need = int(size * (2.1 if hevc and tall else 1.1)) + (300 << 20)
        free = shutil.disk_usage(library).free
        if free < need:
            raise SaveError("space", human(need))

    # --- making the MKV

    def _premium(self, video_id, media, info, work, tools, library, av1, status, cancelled):
        """What YouTube Premium has better of this video, for those who put their login there: (media, maybe with a better
        picture; (file with better sound, seconds it comes later) or None; None or what's wrong with the login; whether the
        picture is the better one). Whatever goes wrong here, there's always the usual"""
        from . import premium, sound
        login = premium.Premium(self.engine, self.dir, log=self.log)
        if not login.there():
            return media, None, None, False
        status("audio")
        a = analyze(ffprobe(tools[1], media))

        def room(size):
            return shutil.disk_usage(library).free > 2.1 * size + (300 << 20)

        try:
            got = login.fetch(video_id, work, better_than=(a["width"], a["height"]), av1=av1, room=room, cancelled=cancelled,
                              progress=status)
        except Cancelled:
            raise
        except premium.Trouble as e:
            return media, None, e.kind, False
        except Exception as e:
            self.log("  YouTube Premium's couldn't be had, so it's the usual: %s"
                     % str(e).replace("ERROR: ", "").split("\n")[0][:200])
            return media, None, None, False
        if not any(got.values()):
            self.log("  YouTube Premium has nothing better of it")
        better, picture = None, False
        try:
            if got["sound"]:
                sounds = sound.Sounds(*tools)
                better = got["sound"], sounds.compare(media, got["sound"], a["duration"])[1]
        except Exception as e:
            self.log("  YouTube Premium's sound doesn't fit, so it's the usual one: %s" % e)
        if got["picture"]:
            b = analyze(ffprobe(tools[1], got["picture"]))
            if a["duration"] and b["duration"] and abs(a["duration"] - b["duration"]) < 1:
                merged = os.path.join(work, "better.mkv")
                r = subprocess.run([tools[0], "-hide_banner", "-nostdin", "-y", "-v", "error", "-i", got["picture"], "-i", media,
                                    "-map", "0:v:0", "-map", "1:a?", "-map", "1:s?", "-c", "copy", merged],
                                   capture_output=True, text=True, errors="replace")
                if r.returncode == 0:
                    media, picture = merged, True
            if not picture:
                self.log("  YouTube Premium's picture doesn't fit, so it's the usual one")
        return media, better, None, picture

    def _make_mkv(self, media, out, tags, tools, hevc, status, cancelled, sound=None):
        """Returns None, or the codec the video was kept in when it should have become HEVC but couldn't"""
        a = analyze(ffprobe(tools[1], media))
        device = self.device or vaapi_device()
        kept = None
        if needs_encode(a) and hevc and device:
            modes = ["vaapi-hw", "vaapi"]
            self.log("  %s -> HEVC on the graphics chip (VAAPI, qp %d); sound as it is" % (describe(a), QP))
        else:
            modes = ["copy"]
            if needs_encode(a) and hevc:
                kept = a["codec"]
                self.log("  %s: no graphics chip for HEVC here (no %s), kept as it is" % (describe(a), "/dev/dri"))
            else:
                self.log("  %s -> repacked as MKV, nothing converted" % describe(a))
        started = time.time()
        for mode in modes:
            code, error = self._ffmpeg(convert_cmd(tools[0], media, out, a, tags, mode, device, sound), a,
                                       "convert" if mode != "copy" else "repack", status, cancelled)
            if code == 0:
                break
            if os.path.exists(out):
                os.remove(out)
            self.log("  ffmpeg failed (%s): %s" % (mode, error[-300:]))
        else:
            if modes != ["copy"]:  # the chip can't: the video stays as YouTube sent it
                self.log("  converting failed, keeping %s" % a["codec"])
                kept = a["codec"]
                code, error = self._ffmpeg(convert_cmd(tools[0], media, out, a, tags, "copy", sound=sound), a, "repack", status,
                                           cancelled)
                if code == 0:
                    modes = ["copy"]
            if not os.path.exists(out) or code != 0:
                raise SaveError("convert", error[-300:] or "ffmpeg couldn't make the MKV")
        b = analyze(ffprobe(tools[1], out))
        if b["n_audio"] != (1 if sound else a["n_audio"]):
            raise SaveError("convert", "sound tracks: %d before, %d after" % (a["n_audio"], b["n_audio"]))
        if a["duration"] and b["duration"] and abs(a["duration"] - b["duration"]) > max(2, a["duration"] * 0.002):
            raise SaveError("convert", "length changed: %.1f s -> %.1f s" % (a["duration"], b["duration"]))
        if modes != ["copy"] and b["codec"] != "hevc":
            raise SaveError("convert", "the result isn't HEVC")
        self.log("  done in %.0f s: %s, %s (was %s)" % (time.time() - started, describe(b),
                 human(os.path.getsize(out)), human(os.path.getsize(media))))
        return kept

    def _ffmpeg(self, cmd, a, step, status, cancelled):
        status(step, 0.0)
        p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, errors="replace")
        errors = []
        reader = threading.Thread(target=lambda: errors.extend(p.stderr.readlines()), daemon=True)
        reader.start()
        duration = a["duration"] or 0
        for line in p.stdout:
            if cancelled():
                p.kill()
                p.wait()
                raise Cancelled()
            if line.startswith("out_time_us=") and duration:
                try:
                    status(step, min(0.99, int(line.split("=")[1]) / 1e6 / duration))
                except ValueError:
                    pass
        code = p.wait()
        reader.join(5)
        return code, "".join(errors[-5:]).strip()

    # --- into the library

    def _place(self, out, library, base):
        """Into the library folder under a hidden name, then its own (same disk: renames only)"""
        name = free_name(library, base)
        hidden = os.path.join(library, ".%s.ytcast-part" % name)
        os.replace(out, hidden)
        final = os.path.join(library, name)
        if os.path.exists(final):
            os.remove(hidden)
            raise SaveError("folder", "%s appeared meanwhile" % name)
        os.rename(hidden, final)
        self.log("  in the library as %s" % name)
        return name

    def _thumbnail(self, thumb, library, name, tools):
        """YouTube's thumbnail as the clip's own picture, unless it's all black, white or flat (mvtag then
        picks a frame)"""
        if not thumb:
            return
        mvtag = self._mvtag(tools)
        if mvtag.picture_ok(thumb):
            shutil.copyfile(thumb, os.path.join(library, os.path.splitext(name)[0] + "-thumb.jpg"))
            self.log("  thumbnail: the video's own")
        else:
            self.log("  thumbnail: the video's own is black/white/flat, mvtag picks a frame")

    def _mvtag(self, tools):
        from . import mvtag
        mvtag.FFMPEG, mvtag.FFPROBE = tools
        mvtag.QUIET = True
        return mvtag

    def _tag(self, library, name, tools, work, status, cancelled, tags=None):
        """mvtag names, tags and files the clip. When it couldn't look it up (MusicBrainz or the network failed
        it), once more in a while. A clip mvtag leaves without an .nfo, for whatever reason, gets a plain one with
        what YouTube said, so Kodi takes it all the same (a later mvtag run does it properly). Cancelled here, the
        clip goes again."""
        status("tagging")
        try:
            mine = self._look_up(library, name, tools, work, cancelled)
        except Cancelled:
            for ours in (name, os.path.splitext(name)[0] + "-thumb.jpg"):
                try:
                    os.remove(os.path.join(library, ours))
                except OSError:
                    pass
            raise
        except Exception:
            if os.path.exists(os.path.join(library, name)):
                self._plain_nfo(library, name, tags or {})
            raise
        self._plain_nfo(library, mine["after"], tags or {})
        return {"file": mine["after"], "title": mine.get("title") or "", "artists": mine.get("artists") or [],
                "status": mine["status"], "sure": mine["status"] in SURE, "note": mine.get("note") or "",
                "tagged": mine["status"] not in ("error", "skip")}

    def _look_up(self, library, name, tools, work, cancelled):
        mine = self._run_mvtag(library, name, tools, work, cancelled)
        if mine["status"] == "error":
            self.log("  mvtag couldn't look it up (%s), once more in %d s" % (mine.get("note") or "?", MVTAG_RETRY))
            waited = time.monotonic()
            while time.monotonic() - waited < MVTAG_RETRY:
                if cancelled():
                    raise Cancelled()
                time.sleep(0.2)
            mine = self._run_mvtag(library, name, tools, work, cancelled)
        return mine

    def _run_mvtag(self, library, name, tools, work, cancelled):
        mvtag = self._mvtag(tools)
        folder = os.path.join(self.dir, "mvtag")
        config = os.path.join(folder, "config.toml")
        if not os.path.isfile(config):
            os.makedirs(folder, exist_ok=True)
            with open(config, "w", encoding="utf-8") as f:
                f.write(mvtag.DEFAULT_CONFIG.replace('contact = ""', 'contact = "%s"' % CONTACT, 1))
        summary = os.path.join(work, "mvtag.json")
        argv = [library, "--apply", "--only", name, "--json", summary, "--config", config,
                "--acoustid-conf", os.path.join(folder, "acoustid.conf"),
                "--kodi-conf", os.path.join(folder, "kodi.conf"), "--workdir", os.path.join(folder, "cache")]
        if self.rpc is None:
            argv.append("--no-kodi")
        lines = []

        def hook(message):
            lines.append(message)
            if cancelled():
                raise KeyboardInterrupt
            self.log("  mvtag: %s" % message)
        mvtag.LOG_HOOK = hook
        try:
            mvtag.run(mvtag.parse_args(argv), kodi=_RpcKodi(mvtag, self.rpc) if self.rpc else None)
        except SystemExit as e:
            if e.code == 130 or cancelled():
                raise Cancelled()
            if e.code not in (0, None):
                raise SaveError("tagging", (lines[-1] if lines else "mvtag stopped (%s)" % e.code)[:300])
        except KeyboardInterrupt:
            raise Cancelled()
        finally:
            mvtag.LOG_HOOK = None
        try:
            with open(summary, encoding="utf-8") as f:
                mine = next((r for r in json.load(f) if r["before"] == name), None)
        except (OSError, ValueError):
            mine = None
        if mine is None:
            raise SaveError("tagging", "mvtag didn't see %s" % name)
        if (mine.get("result") or "ok") != "ok":
            raise SaveError("tagging", mine["result"])
        return mine

    def _plain_nfo(self, library, name, tags):
        """A .nfo with what YouTube said (artist, title, year), when mvtag made none: Kodi needs one to take the
        clip, and mvtag replaces it when it gets to the clip again"""
        nfo = os.path.join(library, os.path.splitext(name)[0] + ".nfo")
        if os.path.exists(nfo):
            return
        import xml.etree.ElementTree as ET
        clean = lambda v: re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", "", v or "").strip()
        stem = os.path.splitext(os.path.basename(name))[0]
        artist, _, title = stem.partition(" - ")  # the file's name is the cleanest reading of YouTube's title
        if not title:
            artist, title = "", stem
        root = ET.Element("musicvideo")
        ET.SubElement(root, "title").text = clean(title) or clean(tags.get("title")) or stem
        if clean(artist) or clean(tags.get("artist")):
            ET.SubElement(root, "artist").text = clean(artist) or clean(tags.get("artist"))
        if clean(tags.get("album")):
            ET.SubElement(root, "album").text = clean(tags.get("album"))
        date = clean(tags.get("date"))
        if re.match(r"\d{4}", date):
            ET.SubElement(root, "year").text = date[:4]
        if clean(tags.get("purl")):
            ET.SubElement(root, "plot").text = clean(tags.get("purl"))
            video = re.search(r"[?&]v=([\w-]{11})", tags["purl"])
            if video:
                ET.SubElement(root, "uniqueid", type="youtube", default="true").text = video.group(1)
        tmp = os.path.join(library, ".%s.ytcast-part" % os.path.basename(nfo))
        with open(tmp, "w", encoding="utf-8") as f:
            f.write('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n' +
                    ET.tostring(root, encoding="unicode") + "\n")
        os.replace(tmp, nfo)
        self.log("  wrote a plain %s (mvtag couldn't tag it)" % os.path.basename(nfo))

    def _into_library(self, library, name, status, limit=600):
        """Kodi's library scan of the folder, followed until Kodi has the clip (mvtag only scans when it renamed
        it). True when it's in, False when Kodi's scans ended without it, None when Kodi couldn't be asked."""
        status("library")
        ask = lambda method, params=None: _RpcKodi.ask(self.rpc, method, params)
        busy = lambda: bool((ask("XBMC.GetInfoBooleans", {"booleans": ["Library.IsScanningVideo"]}) or {})
                            .get("Library.IsScanningVideo"))
        try:
            # Kodi's update command is a toggle: asked while Kodi still scans or cleans (mvtag's clean after a
            # rename, say), it stops that instead of scanning, and the clip never gets in. So Kodi is let be first
            waited = time.monotonic()
            while busy() and not self._in_library(ask, name) and time.monotonic() - waited < limit:
                time.sleep(1)
            folder = self._kodi_folder(ask, library)
            for attempt in (1, 2):
                if self._in_library(ask, name):
                    self.log("  in Kodi's library")
                    return True
                self._show_kodi(library, name)
                ask("VideoLibrary.Scan", {"directory": folder, "showdialogs": False})
                found = self._follow_scan(ask, busy, name, limit)
                if found is not False:
                    if found:
                        self.log("  in Kodi's library")
                    return found
                if attempt == 1:
                    self.log("  Kodi's scan of %s didn't take it, once more" % folder)
            self.log("  Kodi's library scan didn't take it: is the folder a music video source in Kodi?")
            return False
        except Exception as e:
            self.log("  Kodi's library: %s" % e)
            return None

    def _follow_scan(self, ask, busy, name, limit):
        started, seen = time.monotonic(), False
        while True:
            if self._in_library(ask, name):
                return True
            scanning = busy()
            seen = seen or scanning
            waited = time.monotonic() - started
            if not scanning and (seen or waited > LIBRARY_START):
                return False
            if waited > limit:
                return None
            time.sleep(1)

    @staticmethod
    def _kodi_folder(ask, library):
        """The folder as Kodi's sources name it, which Kodi's scan needs: one folder can have two names (on
        LibreELEC /media is /var/media), and a scan of a name no source has does nothing"""
        want = os.path.realpath(library)
        best = None
        try:
            sources = (ask("Files.GetSources", {"media": "video"}) or {}).get("sources") or []
        except Exception:
            sources = []
        for source in sources:
            path = source.get("file") or ""
            if not path or "://" in path:
                continue
            real = os.path.realpath(path)
            if (want == real or want.startswith(real.rstrip(os.sep) + os.sep)) and (best is None or
                                                                                     len(real) > len(best[1])):
                best = (path, real)
        if best is None:
            return library.rstrip("/\\") + os.sep
        rest = os.path.relpath(want, best[1])
        folder = best[0] if rest == "." else os.path.join(best[0], rest)
        return folder.rstrip("/\\") + os.sep

    @staticmethod
    def _show_kodi(library, name):
        """Makes Kodi read the folder anew. Kodi skips a folder that looks as it did at its last scan: by its
        videos' names, sizes and dates, or by the folder's own time when it has no folders inside. An .nfo doesn't
        count, so a clip Kodi saw before its .nfo was there would never get in. The clip gets one second more on
        its date (Kodi looks at whole seconds), and the folder a new second."""
        from . import mvtag
        mvtag.nudge(os.path.join(library, name))
        try:
            before = int(os.stat(library).st_mtime)
            while int(time.time()) <= before:
                time.sleep(0.05)
            now = time.time()
            os.utime(library, (now, now))  # the time asked for: the kernel's own clock can lag a little
        except OSError:
            pass

    @staticmethod
    def _in_library(ask, name):
        found = ask("VideoLibrary.GetMusicVideos", {"filter": {"field": "filename", "operator": "is", "value": name},
                                                    "limits": {"start": 0, "end": 1}}) or {}
        return bool(found.get("musicvideos")) or (found.get("limits") or {}).get("total", 0) > 0


class _RpcKodi(object):
    """mvtag's Kodi, through Kodi's own JSON-RPC (no web server, no password)"""

    adds_new = False  # the saver sees to that itself, in its "library" step

    def __init__(self, mvtag, rpc):
        self.mvtag = mvtag
        self.rpc = rpc

    @staticmethod
    def ask(rpc, method, params=None):
        answer = json.loads(rpc(json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}})))
        if answer.get("error"):
            raise RuntimeError("%s: %s" % (method, answer["error"].get("message", answer["error"])))
        return answer.get("result")

    def call(self, method, params=None, timeout=60):
        try:
            return self.ask(self.rpc, method, params)
        except (RuntimeError, ValueError) as e:
            raise self.mvtag.KodiError(str(e))

    def scanning(self):
        r = self.call("XBMC.GetInfoBooleans", {"booleans": ["Library.IsScanningVideo"]}) or {}
        return bool(r.get("Library.IsScanningVideo"))

    def wait_scan(self, limit=1800):
        started = time.monotonic()
        while time.monotonic() - started < 15 and not self.scanning():
            time.sleep(1)
        while time.monotonic() - started < limit and self.scanning():
            time.sleep(2)

    def wait_idle(self, limit=1800):
        """See mvtag's Kodi.wait_idle: no scan is asked for while Kodi scans or cleans"""
        started = time.monotonic()
        while time.monotonic() - started < limit and self.scanning():
            time.sleep(1)
