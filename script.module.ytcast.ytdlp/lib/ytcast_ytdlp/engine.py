# Copyright 2026 Eugeniusz-Gienek
# Licensed under the MIT License, see LICENSE.txt
"""yt-dlp and a JavaScript runtime for it, kept up to date in the add-on's data folder, and the lookup of a
YouTube video into what Kodi plays.

yt-dlp (Unlicense) is fetched as its own release file, a Python zip it runs from, and runs inside Kodi's Python.
For YouTube it needs a JavaScript runtime to solve the puzzle in YouTube's player script: Deno (MIT) where Deno
has a build for the system, otherwise QuickJS (quickjs-ng, MIT), which works but takes several times longer.
Both come from their GitHub releases, are checked against the checksums published beside them (quickjs-ng
publishes none) and are tried once before they're used. Nothing of theirs ships in the add-on itself.

Plain Python, no Kodi: what Kodi provides (folders, log, whether it's Android) comes from the caller.
"""

import contextlib
import hashlib
import json
import os
import platform
import shutil
import stat
import struct
import subprocess
import sys
import threading
import time
import urllib.request
import zipfile
from urllib.parse import quote, urlencode

from . import manifest, safe_source

YTDLP_URL = "https://github.com/yt-dlp/yt-dlp/releases/latest/download/"
DENO_URL = "https://github.com/denoland/deno/releases/latest/download/"
QUICKJS_URL = "https://github.com/quickjs-ng/quickjs/releases/latest/download/"
YTDLP_EVERY = 6 * 3600  # how often a newer yt-dlp is looked for: YouTube changes things, yt-dlp follows within days
RUNTIME_EVERY = 30 * 24 * 3600  # the JavaScript runtime rarely matters
SAFE_COPY = "kodi3"  # the rewritten copy's mark; a new one when the rewriting changes
USER_AGENT = "YouTube Cast Receiver for Kodi"
CHUNK = 256 * 1024
TIMEOUT = 30


class EngineError(Exception):
    """kind: "unsupported" (nothing runs here), "download" (couldn't fetch what's missing), "lookup" (yt-dlp
    couldn't get the video)"""

    def __init__(self, kind, message):
        Exception.__init__(self, message)
        self.kind = kind


def runtime_choices(system, machine, bits):
    """[(runtime, file to download, executable)] to try in this order on this system"""
    machine = (machine or "").lower()
    x64 = machine in ("x86_64", "amd64") and bits == 64
    arm64 = machine in ("aarch64", "arm64") and bits == 64
    arm32 = machine.startswith("arm") and bits == 32 or machine in ("aarch64", "arm64") and bits == 32
    x86 = machine in ("i386", "i686", "x86") or machine in ("x86_64", "amd64") and bits == 32
    choices = []
    if system == "Linux":
        if x64:
            choices.append(("deno", "deno-x86_64-unknown-linux-gnu.zip", "deno"))
        elif arm64:
            choices.append(("deno", "deno-aarch64-unknown-linux-gnu.zip", "deno"))
        quickjs = ("x86_64" if x64 else "aarch64" if arm64 else "armv7" if arm32 else "x86" if x86
                   else "riscv64" if machine == "riscv64" else None)
        if quickjs:
            choices.append(("quickjs", "qjs-linux-" + quickjs, "qjs"))
    elif system == "Windows" and x64:
        choices.append(("deno", "deno-x86_64-pc-windows-msvc.zip", "deno.exe"))
    elif system == "Darwin":
        if x64:
            choices.append(("deno", "deno-x86_64-apple-darwin.zip", "deno"))
        elif arm64:
            choices.append(("deno", "deno-aarch64-apple-darwin.zip", "deno"))
    return choices


def format_spec(max_height, av1):
    """yt-dlp's format choice: the best video-only stream up to max_height in a codec the device decodes (VP9,
    then H.264; AV1 first only where allowed), with the best sound (yt-dlp puts the original language first).
    Only plain HTTPS streams: those get a manifest of our own, with exactly these two in it. YouTube's HLS
    formats name VP9 "vp09" and come as one playlist with all the streams, where InputStream Adaptive picks the
    sound itself. A stream with both is left for live streams, which come only as HLS"""
    height = int(max_height)
    codecs = (["av01"] if av1 else []) + ["vp9", "vp09", "avc1"]
    video = "/".join("bv[height<=%d][vcodec^=%s][protocol=https]" % (height, c) for c in codecs)
    if not av1:
        video += "/bv[height<=%d][vcodec!^=av01][protocol=https]" % height
    audio = "ba[acodec^=opus][protocol=https]/ba[acodec^=mp4a][protocol=https]/ba[protocol=https]"
    return "(%s)+(%s)/b[height<=%d]/b" % (video, audio, height)


def _sha256(path):
    digest = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(CHUNK), b""):
            digest.update(block)
    return digest.hexdigest()


def _checksum(text, name):
    """The hash for name in a checksum file ("hash  name" lines, or a lone hash)"""
    for line in text.splitlines():
        parts = line.split()
        if len(parts) >= 2 and parts[-1].lstrip("*") == name:
            return parts[0].lower()
        if len(parts) == 1 and len(parts[0]) == 64:
            return parts[0].lower()
    return None


class _Logger(object):
    """yt-dlp's messages: its warnings and errors go to the log, the rest nowhere"""

    def __init__(self, log):
        self.log = log

    def debug(self, message):
        pass

    info = debug

    def warning(self, message):
        self.log("yt-dlp: %s" % message)

    def error(self, message):
        self.log("yt-dlp: %s" % message)


class Engine(object):
    """status(what, fraction) while fetching: what is "ytdlp" or "runtime", fraction 0..1 or None"""

    def __init__(self, data_dir, log=None, android=False, system=None, machine=None, bits=None, opener=None,
                 clock=time.time, python=None):
        self.dir = data_dir
        self.python = tuple(python or sys.version_info[:2])  # the Python yt-dlp's copy is rewritten for
        self.log = log or (lambda message: None)
        self.android = android
        self.system = system or platform.system()
        self.machine = machine or platform.machine()
        self.bits = bits or struct.calcsize("P") * 8
        self.urlopen = opener or (lambda request, timeout: urllib.request.urlopen(request, timeout=timeout))
        self.clock = clock
        self.lock = threading.RLock()
        self.module = None
        self.module_file = None
        self.saving = 0  # saves using the loaded yt-dlp: a newer one waits until they're done
        for sub in ("bin", "cache", "manifests"):
            os.makedirs(os.path.join(self.dir, sub), exist_ok=True)
        self.state = self._load()

    # State

    def _load(self):
        try:
            with open(os.path.join(self.dir, "state.json"), encoding="utf-8") as f:
                data = json.load(f)
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}

    def refresh(self):
        """What the receiver may have fetched meanwhile, for a run that goes on for days: it takes older ones away"""
        with self.lock:
            self.state = self._load() or self.state

    def _save(self):
        path = os.path.join(self.dir, "state.json")
        with open(path + ".tmp", "w", encoding="utf-8") as f:
            json.dump(self.state, f)
        os.replace(path + ".tmp", path)

    def _ytdlp_path(self):
        name = self.state.get("ytdlp_file")
        path = os.path.join(self.dir, name) if name else None
        return path if path and os.path.isfile(path) else None

    def _runtime_path(self):
        name = self.state.get("runtime_exe")
        path = os.path.join(self.dir, "bin", name) if name else None
        return path if path and os.path.isfile(path) else None

    def ready(self):
        return bool(self._ytdlp_path() and self._runtime_path())

    def runtime(self):
        return self.state.get("runtime") if self._runtime_path() else None

    # Fetching

    def _request(self, url):
        return urllib.request.Request(url, headers={"User-Agent": USER_AGENT})

    def _text(self, url):
        with self.urlopen(self._request(url), TIMEOUT) as response:
            return response.read(1024 * 1024).decode("utf-8", "replace")

    def _download(self, url, path, status=None, what=None):
        """To path (via a .part file); returns its sha256"""
        digest = hashlib.sha256()
        with self.urlopen(self._request(url), TIMEOUT) as response, open(path + ".part", "wb") as f:
            total = int(response.headers.get("Content-Length") or 0) if hasattr(response, "headers") else 0
            done = 0
            for block in iter(lambda: response.read(CHUNK), b""):
                f.write(block)
                digest.update(block)
                done += len(block)
                if status:
                    status(what, min(1.0, done / total) if total else None)
        os.replace(path + ".part", path)
        return digest.hexdigest()

    def prepare(self, status=None, force=False):
        """Fetches yt-dlp and a JavaScript runtime when they're missing, and newer ones when it's time to look.
        Raises EngineError when it can't get what it doesn't have; failing to update what it has only logs."""
        status = status or (lambda what, fraction: None)
        with self.lock:
            if self.android:
                raise EngineError("unsupported", "Android doesn't let add-ons run programs they download")
            if not runtime_choices(self.system, self.machine, self.bits):
                raise EngineError("unsupported", "no JavaScript runtime for %s %s" % (self.system, self.machine))
            now = self.clock()
            if force or not self._ytdlp_path() or now - self.state.get("ytdlp_checked", 0) >= YTDLP_EVERY:
                try:
                    self._update_ytdlp(status)
                except Exception as e:
                    if not self._ytdlp_path():
                        raise EngineError("download", "can't fetch yt-dlp: %s" % e)
                    self.log("checking for a newer yt-dlp failed: %s" % e)
            if force or not self._runtime_path() or now - self.state.get("runtime_checked", 0) >= RUNTIME_EVERY:
                try:
                    self._update_runtime(status)
                except Exception as e:
                    if not self._runtime_path():
                        if isinstance(e, EngineError):
                            raise
                        raise EngineError("download", "can't fetch a JavaScript runtime: %s" % e)
                    self.log("checking for a newer JavaScript runtime failed: %s" % e)
            status(None, None)

    def _update_ytdlp(self, status):
        wanted = _checksum(self._text(YTDLP_URL + "SHA2-256SUMS"), "yt-dlp")
        if not wanted:
            raise EngineError("download", "no checksum for yt-dlp")
        self.state["ytdlp_checked"] = self.clock()
        if self._ytdlp_path() and self.state.get("ytdlp_sha256") == wanted:
            self._save()
            return False
        name = "yt-dlp-%s.zip" % wanted[:12]
        path = os.path.join(self.dir, name)
        got = self._download(YTDLP_URL + "yt-dlp", path, status, "ytdlp")
        if got != wanted:
            os.remove(path)
            raise EngineError("download", "yt-dlp's checksum doesn't match")
        self.state.update(ytdlp_file=name, ytdlp_sha256=wanted)
        self._save()
        self.log("yt-dlp %s fetched" % wanted[:12])
        return True

    def _update_runtime(self, status):
        self.state["runtime_checked"] = self.clock()
        problems, kind = [], "unsupported"
        for runtime, asset, exe in runtime_choices(self.system, self.machine, self.bits):
            try:
                if self._fetch_runtime(runtime, asset, exe, status):
                    return
            except Exception as e:
                problems.append("%s: %s" % (runtime, e))
                if getattr(e, "kind", None) != "unsupported":
                    kind = "download"
                self.log("%s: %s" % (runtime, e))
        self._save()
        if not self._runtime_path():
            raise EngineError(kind, "no JavaScript runtime (%s)" % "; ".join(problems))

    def _fetch_runtime(self, runtime, asset, exe, status):
        """True when this runtime is in place and works"""
        base = DENO_URL if runtime == "deno" else QUICKJS_URL
        wanted = _checksum(self._text(base + asset + ".sha256sum"), asset) if runtime == "deno" else None
        current = self._runtime_path()
        if current and self.state.get("runtime_asset") == asset and (wanted is None or
                                                                     self.state.get("runtime_sha256") == wanted):
            self._save()
            return True
        download = os.path.join(self.dir, "bin", asset + ".download")
        got = self._download(base + asset, download, status, "runtime")
        try:
            if wanted and got != wanted:
                raise EngineError("download", "%s's checksum doesn't match" % runtime)
            new = os.path.join(self.dir, "bin", exe + ".new")
            if asset.endswith(".zip"):
                with zipfile.ZipFile(download) as z, z.open(exe) as src, open(new, "wb") as dst:
                    shutil.copyfileobj(src, dst)
            else:
                shutil.copyfile(download, new)
            os.chmod(new, os.stat(new).st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
            self._try_runtime(runtime, new)
            os.replace(new, os.path.join(self.dir, "bin", exe))
        finally:
            if os.path.exists(download):
                os.remove(download)
        self.state.update(runtime=runtime, runtime_asset=asset, runtime_exe=exe, runtime_sha256=wanted or got)
        self._save()
        self.log("%s fetched (%s)" % (runtime, asset))
        return True

    def _try_runtime(self, runtime, path):
        args = [path, "--version"] if runtime == "deno" else [path, "-e", "1"]
        result = subprocess.run(args, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=60)
        if result.returncode != 0:
            raise EngineError("unsupported", (result.stderr or result.stdout).decode("utf-8", "replace")[:200])

    # yt-dlp

    def _ytdlp(self):
        """yt-dlp, imported from its zip; again after a newer one was fetched"""
        path = self._ytdlp_path()
        if not path:
            raise EngineError("download", "yt-dlp isn't there yet")
        if self.module is not None and (self.module_file == path or self.saving):
            return self.module
        safe = self._kodi_copy(path)
        for name in list(sys.modules):
            if name in ("yt_dlp", "yt_dlp_ejs") or name.startswith(("yt_dlp.", "yt_dlp_ejs.")):
                del sys.modules[name]
        sys.path[:] = [p for p in sys.path if not (isinstance(p, str) and os.path.basename(p).startswith("yt-dlp-")
                                                   and os.path.dirname(p) == self.dir)]
        sys.path.insert(0, safe)
        import importlib
        importlib.invalidate_caches()
        self.module = importlib.import_module("yt_dlp")
        self.module_file = path
        for name in os.listdir(self.dir):  # older ones, no longer in use
            if (name.startswith("yt-dlp-") and name.endswith((".zip", ".part"))
                    and os.path.join(self.dir, name) not in (path, safe)):
                try:
                    os.remove(os.path.join(self.dir, name))
                except OSError:
                    pass
        return self.module

    def _kodi_copy(self, path):
        """yt-dlp's zip with its source rewritten for Kodi's Python (see safe_source), made once per version"""
        # Named for the Python too: what needs rewriting depends on it, and Kodi may come with a newer one
        safe = path[:-len(".zip")] + "-%s-py%d%d.zip" % ((SAFE_COPY,) + self.python)
        strptime = self.python < (3, 12)
        if os.path.isfile(safe):
            return safe
        try:
            with zipfile.ZipFile(path) as source, zipfile.ZipFile(safe + ".part", "w", zipfile.ZIP_DEFLATED,
                                                                  compresslevel=1) as copy:
                for info in source.infolist():
                    data = source.read(info)
                    if info.filename.endswith(".py"):
                        data = safe_source.rewrite(data, strptime)
                    copy.writestr(info, data, compress_type=zipfile.ZIP_DEFLATED, compresslevel=1)
            os.replace(safe + ".part", safe)
        except Exception as e:
            # Importing it as it is could take Kodi down: no yt-dlp rather than that
            raise EngineError("lookup", "can't prepare yt-dlp for Kodi's Python: %s" % e)
        return safe

    def options(self, **more):
        """yt-dlp's options for this engine (its cache, JavaScript runtime and log), with more"""
        options = {"quiet": True, "no_warnings": False, "noprogress": True, "noplaylist": True,
                   "cachedir": os.path.join(self.dir, "cache"),
                   "js_runtimes": {self.state["runtime"]: {"path": self._runtime_path()}},
                   "logger": _Logger(self.log)}
        options.update(more)
        return options

    @contextlib.contextmanager
    def using_ytdlp(self):
        """yt-dlp for something long (a save): lookups go on meanwhile, and a newer yt-dlp is loaded after"""
        with self.lock:
            module = self._ytdlp()
            self.saving += 1
        try:
            yield module
        finally:
            with self.lock:
                self.saving -= 1

    def lookup(self, video_id, max_height=1080, av1=False):
        """What Kodi plays for a YouTube video: {"path", "mimetype", "headers", "title", "artist", "thumbnail",
        "duration", "live"}. Raises EngineError."""
        with self.lock:
            module = self._ytdlp()
            options = self.options(skip_download=True, format=format_spec(max_height, av1))
            try:
                with module.YoutubeDL(options) as ydl:
                    info = ydl.extract_info("https://www.youtube.com/watch?v=" + video_id, download=False)
            except Exception as e:
                message = str(e).replace("ERROR: ", "").split("\n")[0]
                raise EngineError("lookup", message[:300])
            return self._playable(video_id, info)

    def _playable(self, video_id, info):
        formats = info.get("requested_formats") or [info]
        headers = dict(formats[0].get("http_headers") or {})
        result = {"title": info.get("title") or "", "artist": info.get("artist") or info.get("uploader") or "",
                  "thumbnail": info.get("thumbnail") or "", "duration": info.get("duration") or 0,
                  "live": bool(info.get("is_live")), "headers": urlencode(headers, quote_via=quote)}
        hls = [f for f in formats if str(f.get("protocol", "")).startswith("m3u8")]
        if hls:
            # A live stream: YouTube's whole playlist, so InputStream Adaptive can follow the connection. Anything
            # else that only came as HLS: that one stream's own playlist, so it plays what yt-dlp chose
            live = result["live"] or info.get("live_status") == "is_live"
            fmt = hls[0]
            path = (fmt.get("manifest_url") or fmt["url"]) if live or len(formats) > 1 else fmt["url"]
            result.update(path=path, mimetype="application/vnd.apple.mpegurl", live=live)
            return result
        video = next((f for f in formats if f.get("vcodec") not in (None, "none")), formats[0])
        audio = next((f for f in formats if f is not video and f.get("acodec") not in (None, "none")), None)
        parts = []
        for fmt in (video, audio):
            if fmt is None:
                parts.append(None)
                continue
            try:
                init, index = manifest.ranges(fmt, self._range_reader(fmt))
            except Exception as e:
                raise EngineError("lookup", "can't read the stream's index: %s" % e)
            parts.append((fmt, init, index))
        path = os.path.join(self.dir, "manifests", "%s.mpd" % video_id)
        with open(path, "w", encoding="utf-8") as f:
            f.write(manifest.build(info.get("duration"), parts[0], parts[1]))
        self._tidy_manifests(keep=path)
        result.update(path=path, mimetype="application/dash+xml")
        return result

    def _range_reader(self, fmt):
        headers = dict(fmt.get("http_headers") or {})

        def read(offset, length):
            request = urllib.request.Request(fmt["url"], headers=dict(
                headers, Range="bytes=%d-%d" % (offset, offset + length - 1)))
            with self.urlopen(request, TIMEOUT) as response:
                return response.read(length)
        return read

    def _tidy_manifests(self, keep):
        folder = os.path.join(self.dir, "manifests")
        now = self.clock()
        for name in os.listdir(folder):
            path = os.path.join(folder, name)
            try:
                if path != keep and now - os.path.getmtime(path) > 24 * 3600:
                    os.remove(path)
            except OSError:
                pass
