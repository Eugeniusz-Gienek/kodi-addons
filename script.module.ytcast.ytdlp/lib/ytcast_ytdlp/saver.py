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


def convert_cmd(ffmpeg, src, out, a, meta, mode, device=None):
    """mode: copy (repack), vaapi-hw (decoded and encoded on the chip), vaapi (decoded by the processor)"""
    cmd = [ffmpeg, "-hide_banner", "-nostdin", "-y", "-loglevel", "error", "-progress", "pipe:1", "-nostats"]
    if mode != "copy":
        cmd += ["-init_hw_device", "vaapi=va:%s" % device, "-filter_hw_device", "va"]
        if mode == "vaapi-hw":
            cmd += ["-hwaccel", "vaapi", "-hwaccel_output_format", "vaapi"]
    cmd += ["-i", str(src), "-map", "0:%d" % a["vidx"], "-map", "0:a?"]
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


def pick_name(info, fallback="video"):
    """('ARTIST - Title' to start with, MKV tags) from YouTube's details, as mvget; mvtag polishes both"""
    title = (info.get("title") or "").strip()
    artists = info.get("artists") or ([info["artist"]] if info.get("artist") else [])
    artist = artists[0] if artists else ""
    track = (info.get("track") or "").strip()
    channel = clean_channel(info.get("channel") or info.get("uploader") or "")
    if artist and track:
        base, t_artist, t_title = "%s - %s" % (artist, track), artist, track
        extra = DASH_RE.split(title, 1)[-1] if DASH_RE.search(title) else title
        for group in re.findall(r"[(\[][^)\]]*[)\]]", extra):  # keeps "(Metal Version)" and such
            if group.lower().strip("()[]") not in track.lower() and not re.search(
                    r"official|video|lyric|visuali[sz]er|audio|hd|4k|uhd", group, re.I):
                base += " " + group
    elif title and _parse_title(title)[0]:
        # mvtag's reading of it: "ARTIST - Title", also "ARTIST 'Title' - Official Video" as labels name them
        t_artist, t_title = _parse_title(title)
        base = "%s - %s" % (t_artist, t_title)
    elif title and channel:
        base, t_artist, t_title = "%s - %s" % (channel, title), channel, title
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
        convert, repack, tagging, library. Returns mvtag's word on it (file, title, artists, sure, ...) and
        in_library: True once Kodi has it, False when Kodi's scan didn't take it (the folder isn't a music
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
            out = os.path.join(work, "out.mkv")
            base, tags = pick_name(info)
            kept = self._make_mkv(media, out, tags, tools, hevc, status, cancelled)
            name = self._place(out, library, base)
            self._thumbnail(thumb, library, name, tools)
            result = self._tag(library, name, tools, work, status, cancelled)
            result["kept"] = kept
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

    def _make_mkv(self, media, out, tags, tools, hevc, status, cancelled):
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
            code, error = self._ffmpeg(convert_cmd(tools[0], media, out, a, tags, mode, device), a,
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
                code, error = self._ffmpeg(convert_cmd(tools[0], media, out, a, tags, "copy"), a, "repack", status,
                                           cancelled)
                if code == 0:
                    modes = ["copy"]
            if not os.path.exists(out) or code != 0:
                raise SaveError("convert", error[-300:] or "ffmpeg couldn't make the MKV")
        b = analyze(ffprobe(tools[1], out))
        if b["n_audio"] != a["n_audio"]:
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

    def _tag(self, library, name, tools, work, status, cancelled):
        status("tagging")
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
        return {"file": mine["after"], "title": mine.get("title") or "", "artists": mine.get("artists") or [],
                "status": mine["status"], "sure": mine["status"] in SURE, "note": mine.get("note") or ""}

    def _into_library(self, library, name, status, limit=600):
        """Kodi's library scan of the folder, followed until Kodi has the clip (mvtag only scans when it renamed
        it). True when it's in, False when Kodi's scan ended without it, None when Kodi couldn't be asked."""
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
            if not self._in_library(ask, name):
                ask("VideoLibrary.Scan", {"directory": library.rstrip("/\\") + os.sep, "showdialogs": False})
            started, seen = time.monotonic(), False
            while True:
                if self._in_library(ask, name):
                    self.log("  in Kodi's library")
                    return True
                scanning = busy()
                seen = seen or scanning
                waited = time.monotonic() - started
                if not scanning and (seen or waited > LIBRARY_START):
                    self.log("  Kodi's library scan didn't take it: is the folder a music video source in Kodi?")
                    return False
                if waited > limit:
                    return None
                time.sleep(1)
        except Exception as e:
            self.log("  Kodi's library: %s" % e)
            return None

    @staticmethod
    def _in_library(ask, name):
        found = ask("VideoLibrary.GetMusicVideos", {"filter": {"field": "filename", "operator": "is", "value": name},
                                                    "limits": {"start": 0, "end": 1}}) or {}
        return bool(found.get("musicvideos")) or (found.get("limits") or {}).get("total", 0) > 0


class _RpcKodi(object):
    """mvtag's Kodi, through Kodi's own JSON-RPC (no web server, no password)"""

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
