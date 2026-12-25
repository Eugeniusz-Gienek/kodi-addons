# SPDX-License-Identifier: MIT
# Copyright 2026 Eugeniusz-Gienek
"""
Runs along with Kodi: offers to use the provider for the music video folders, puts names right that Kodi cut, and has Kodi
look for new videos now and then. Remote apps can ask it about a folder and have it used there (see the README)
"""
import collections
import json
import os
import re
import sys
import threading
import time

import xbmc
import xbmcaddon
import xbmcgui
import xbmcvfs

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "resources", "lib"))
from filenames import answers, names  # noqa: E402
from filenames.folders import LOCAL, OURS, OURS_ALREADY, Folders, Unavailable  # noqa: E402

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
        self.asking = None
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
        elif method in ("Other.filenames.about", "Other.filenames.use"):
            # From a remote app, which has asked the person itself
            self.todo.append(("tell" if method.endswith("about") else "use_for", json.loads(data)))
        elif sender == OURS and method.endswith(".use"):
            self.todo.append(("use", None))
        elif sender == OURS and method.endswith(".stop"):
            self.todo.append(("stop", None))

    # ---- What to do about it

    def run(self):
        self.home("version", self.addon.getAddonInfo("version"))
        if not self.addon.getSettingBool("offered"):
            self.todo.append(("offer", None))
        # Kodi tells things (onNotification) only while this waits
        while not self.waitForAbort(0.5):
            while self.todo and not self.abortRequested():
                self.do(*self.todo.popleft())
            self.do("look")
        self.home("version", None)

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

    # ---- Asking on the TV: on a thread of its own, so that the rest goes on meanwhile

    def ask_on_tv(self, text, then, afterwards=None):
        def ask_it():
            yes = xbmcgui.Dialog().yesno(self.addon.getAddonInfo("name"), text)
            self.asking = None
            if yes:
                self.todo.append((then, None))
            if afterwards:
                self.todo.append((afterwards, None))

        if not self.asking:
            self.asking = threading.Thread(target=ask_it, daemon=True)
            self.asking.start()

    def tell_on_tv(self, text):
        threading.Thread(target=lambda: xbmcgui.Dialog().ok(self.addon.getAddonInfo("name"), text), daemon=True).start()

    def in_use(self, provider):
        try:
            return self.folders().of(provider)
        except Unavailable:
            return []

    def offer(self):
        """Once, after it was installed"""
        paths = self.in_use(LOCAL)
        if paths:
            self.ask_on_tv(self.t(32022) % self.short(paths), "switch", "offered")
        else:
            self.offered()

    def offered(self):
        self.addon.setSettingBool("offered", True)

    def use(self):
        paths, already = self.in_use(LOCAL), self.in_use(OURS)
        if paths:
            self.ask_on_tv(self.t(32022) % self.short(paths), "switch")
        else:
            self.tell_on_tv(self.t(32021) % self.short(already) if already else self.t(32020))

    def switch(self):
        self.when_quiet()
        log("Used from now on for %s" % self.folders().switch(LOCAL, OURS))
        self.scan()

    def stop(self):
        paths = self.in_use(OURS)
        if paths:
            self.ask_on_tv(self.t(32023) % self.short(paths), "switch_back")
        else:
            self.tell_on_tv(self.t(32024))

    def switch_back(self):
        self.when_quiet()
        log("Not used any more for %s" % self.folders().switch(OURS, LOCAL))

    # ---- Remote apps

    @staticmethod
    def home(what, value):
        window = xbmcgui.Window(10000)
        if value is None:
            window.clearProperty("filenames." + what)
        else:
            window.setProperty("filenames." + what, value)

    def tell(self, asked):
        """What Kodi has a folder as, in Window(Home).Property(filenames.answer)"""
        try:
            state, path = self.folders().about(asked["folder"])
        except Unavailable:
            state, path = "unavailable", asked["folder"]
        self.home("answer", json.dumps({"id": asked.get("id"), "state": state, "folder": path}))

    def use_for(self, asked):
        """The app updates the library itself afterwards, and shows how it goes"""
        self.when_quiet()
        try:
            state, path = self.folders().use_for(asked["folder"])
            log("Used from now on for %s: %s" % (path, state))
        except Unavailable:
            state, path = "unavailable", asked["folder"]
        self.home("answer", json.dumps({"id": asked.get("id"), "state": state, "folder": path}))
        if self.asking and state == OURS_ALREADY and not self.in_use(LOCAL):
            # The same question is still open on the TV
            xbmc.executebuiltin("Dialog.Close(yesnodialog,true)")

    def when_quiet(self):
        while xbmc.getCondVisibility("Library.IsScanningVideo") and not self.waitForAbort(0.5):
            pass

    @staticmethod
    def short(paths):
        # No passwords of network folders on the TV
        return "[CR]".join(re.sub(r"//[^/@]*@", "//", p) for p in paths[:6]) + ("[CR]…" if len(paths) > 6 else "")


if __name__ == "__main__":
    Service().run()
