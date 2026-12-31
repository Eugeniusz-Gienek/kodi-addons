# Copyright 2026 Eugeniusz-Gienek
# Licensed under the MIT License, see LICENSE.txt
"""YouTube Premium's better sound for saved videos: how the login for it is, and what to do, on the TV. The login
itself is the yt-dlp add-on's business (its premium.py)."""

import importlib
import os
import sys
import time

import xbmc
import xbmcaddon
import xbmcgui
import xbmcvfs

ENGINE = "script.module.ytcast.ytdlp"
TROUBLES = {"check": 30189, "expired": 30190, "signedout": 30191, "premium": 30192}


def text(string_id):
    return xbmcaddon.Addon("service.ytcast").getLocalizedString(string_id)


def login():
    """The yt-dlp add-on's Premium, or None without that add-on (or with one that doesn't know it yet)"""
    try:
        path = xbmcaddon.Addon(ENGINE).getAddonInfo("path")
    except RuntimeError:
        return None
    lib = os.path.join(xbmcvfs.translatePath(path), "lib")
    if lib not in sys.path:
        sys.path.insert(0, lib)
    try:
        module = importlib.import_module("ytcast_ytdlp.premium")
    except ImportError:
        return None
    return module.Premium(None, xbmcvfs.translatePath("special://profile/addon_data/%s" % ENGINE))


def trouble_words(kind):
    """What's wrong, in one sentence"""
    return text(TROUBLES.get(kind, 30190))


def dialog():
    """From the settings and the program menu: how it is, and what can be done about it"""
    heading, found = text(30185), login()
    if found is None:
        xbmcgui.Dialog().ok(heading, text(30175))
        xbmc.executebuiltin("InstallAddon(%s)" % ENGINE)
        return
    state = found.state()
    how = text(30194) % ("root@%s" % (xbmc.getIPAddress() or "KODI"))
    if not state["there"]:
        xbmcgui.Dialog().ok(heading, "%s[CR]%s" % (text(30187), how))
        return
    if state["trouble"]:
        words = "%s[CR]%s" % (trouble_words(state["trouble"]), how)
    else:
        last = time.strftime("%Y-%m-%d %H:%M", time.localtime(state["last"])) if state["last"] else "-"
        words = text(30188) % (last, state["today"])
    # yes: remove; no: close; custom: once more with the same login
    if state["trouble"]:
        answer = xbmcgui.Dialog().yesnocustom(heading, words, text(30196), nolabel=text(30197), yeslabel=text(30195))
    else:
        answer = int(xbmcgui.Dialog().yesno(heading, words, nolabel=text(30197), yeslabel=text(30195)))
    if answer == 2:
        found.retry()
    elif answer == 1 and xbmcgui.Dialog().yesno(heading, text(30198)):
        found.forget()
