# SPDX-License-Identifier: MIT
# Copyright 2026 Eugeniusz-Gienek
"""
Runs along with Kodi: offers to use the provider for the music video folders, puts names right that Kodi cut, and has Kodi
look for new videos now and then
"""
import collections
import json
import os
import re
import sys
import time

import xbmc
import xbmcaddon
import xbmcgui
import xbmcvfs

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "resources", "lib"))
from filenames import answers, names  # noqa: E402
from filenames.folders import LOCAL, OURS, Folders, Unavailable  # noqa: E402

FIRST_LOOK_S = 120


def log(text, level=xbmc.LOGINFO):
    xbmc.log("[%s] %s" % (OURS, text), level)


def ask(method, **params):
    answer = json.loads(xbmc.executeJSONRPC(json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params})))
    if "error" in answer:
        raise ValueError("%s: %s" % (method, answer["error"].get("message")))
    return answer["result"]


class Service(xbmc.Monitor):
    def __init__(self):
        super().__init__()
        self.addon = xbmcaddon.Addon(OURS)
        self.todo = collections.deque()
        self.last_look = time.time() - self.minutes() * 60 + FIRST_LOOK_S

    def t(self, number):
        return self.addon.getLocalizedString(number)

    def minutes(self):
        return int(xbmcaddon.Addon(OURS).getSettingInt("look_every"))

    def folders(self):
        try:
            with open(xbmcvfs.translatePath("special://profile/advancedsettings.xml"), encoding="utf-8", errors="replace") as f:
                advanced = f.read()
        except OSError:
            advanced = ""
        return Folders(xbmcvfs.translatePath("special://database/"), advanced)

    # ---- What Kodi tells: only noted here

    def onNotification(self, sender, method, data):
        if method == "VideoLibrary.OnUpdate":
            it = json.loads(data)
            item = it.get("item") or it
            if item.get("type") == "musicvideo":
                self.todo.append(("check", item.get("id")))
        elif method == "VideoLibrary.OnScanFinished":
            self.todo.append(("scanned", None))
        elif sender == OURS and method.endswith(".use"):
            self.todo.append(("use", None))
        elif sender == OURS and method.endswith(".stop"):
            self.todo.append(("stop", None))

    # ---- What to do about it

    def run(self):
        if not self.addon.getSettingBool("offered"):
            self.todo.append(("offer", None))
        # Kodi tells things (onNotification) only while this waits
        while not self.waitForAbort(0.5):
            while self.todo and not self.abortRequested():
                self.do(*self.todo.popleft())
            self.do("look")

    def do(self, what, about=None):
        try:
            getattr(self, what)(*([about] if about is not None else []))
        except Exception as e:  # noqa: BLE001 - whatever it is, the next one still has to be done
            log("%s: %r" % (what, e), xbmc.LOGERROR)

    def check(self, number):
        """A music video came in with what the scraper made of a cut name: the whole name says more"""
        video = ask("VideoLibrary.GetMusicVideoDetails", musicvideoid=number, properties=["title", "artist", "file"])["musicvideodetails"]
        if not answers.gave(video["artist"], video["title"]):
            return
        in_root = names.folder_of(video["file"]) in self.folders().of(OURS)
        song = names.of_file(video["file"], xbmcaddon.Addon(OURS).getSettingBool("artist_from_folder") and not in_root)
        if (song.artists, song.title) == (video["artist"], video["title"]):
            return
        change = {"title": song.title, "artist": song.artists}
        if song.year:
            change["year"] = song.year
        ask("VideoLibrary.SetMusicVideoDetails", musicvideoid=number, **change)
        log("%s: %s - %s" % (video["file"], ", ".join(song.artists), song.title))

    def scanned(self):
        # Everything it added was announced before this
        answers.forget()

    def look(self):
        """New files since the last time? Only in the folders this provides for, and not while something plays"""
        minutes = self.minutes()
        if not minutes or time.time() - self.last_look < minutes * 60:
            return
        if xbmc.Player().isPlaying() or xbmc.getCondVisibility("Library.IsScanningVideo"):
            return
        self.last_look = time.time()
        self.scan()

    def scan(self):
        try:
            paths = self.folders().of(OURS)
        except Unavailable:
            return
        for path in paths:
            ask("VideoLibrary.Scan", directory=path, showdialogs=False)
            # One after the other: asked again while it scans, Kodi stops instead
            self.waitForAbort(1)
            while xbmc.getCondVisibility("Library.IsScanningVideo") and not self.waitForAbort(0.5):
                pass

    def offer(self):
        """Once, after it was installed"""
        try:
            paths = self.folders().of(LOCAL)
        except Unavailable:
            paths = []
        if paths:
            self.use()
        self.addon.setSettingBool("offered", True)

    def use(self):
        try:
            folders = self.folders()
        except Unavailable:
            xbmcgui.Dialog().ok(self.addon.getAddonInfo("name"), self.t(32020))
            return
        paths = folders.of(LOCAL)
        if not paths:
            already = folders.of(OURS)
            xbmcgui.Dialog().ok(self.addon.getAddonInfo("name"),
                                self.t(32021) % self.short(already) if already else self.t(32020))
            return
        if xbmcgui.Dialog().yesno(self.addon.getAddonInfo("name"), self.t(32022) % self.short(paths)):
            self.when_quiet()
            log("Used from now on for %s" % folders.switch(LOCAL, OURS))
            self.scan()

    def stop(self):
        try:
            folders = self.folders()
            paths = folders.of(OURS)
        except Unavailable:
            paths = []
        if not paths:
            xbmcgui.Dialog().ok(self.addon.getAddonInfo("name"), self.t(32024))
        elif xbmcgui.Dialog().yesno(self.addon.getAddonInfo("name"), self.t(32023) % self.short(paths)):
            self.when_quiet()
            log("Not used any more for %s" % folders.switch(OURS, LOCAL))

    def when_quiet(self):
        while xbmc.getCondVisibility("Library.IsScanningVideo") and not self.waitForAbort(0.5):
            pass

    @staticmethod
    def short(paths):
        # No passwords of network folders on the TV
        return "[CR]".join(re.sub(r"//[^/@]*@", "//", p) for p in paths[:6]) + ("[CR]…" if len(paths) > 6 else "")


if __name__ == "__main__":
    Service().run()
