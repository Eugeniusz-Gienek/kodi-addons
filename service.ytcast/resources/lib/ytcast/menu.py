# Copyright 2026 Eugeniusz-Gienek
# Licensed under the MIT License, see LICENSE.txt
"""YouTube Cast Receiver under Programs: a small menu. While a cast plays, Save "..." to the library (the receiver's
service does it: it gets ytcast.save through JSONRPC.NotifyAll, as from Kinopilot); and the settings."""

import json

import xbmc
import xbmcaddon
import xbmcgui


def main():
    addon = xbmcaddon.Addon()
    home = xbmcgui.Window(10000)
    choices = []
    if home.getProperty("ytcast.video_id"):
        choices.append(("save", addon.getLocalizedString(30146) % home.getProperty("ytcast.title")))
    choices.append(("settings", addon.getLocalizedString(30147)))
    picked = xbmcgui.Dialog().select(addon.getAddonInfo("name"), [label for _, label in choices])
    if picked < 0:
        return
    if choices[picked][0] == "save":  # chosen here, so the TV doesn't ask again
        xbmc.executeJSONRPC(json.dumps({"jsonrpc": "2.0", "id": 1, "method": "JSONRPC.NotifyAll", "params": {
            "sender": addon.getAddonInfo("id"), "message": "ytcast.save", "data": {"confirmed": True}}}))
    else:
        addon.openSettings()
