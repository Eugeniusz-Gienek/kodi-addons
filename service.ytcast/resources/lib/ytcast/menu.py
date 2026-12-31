# Copyright 2026 Eugeniusz-Gienek
# Licensed under the MIT License, see LICENSE.txt
"""YouTube Cast Receiver under Programs: a small menu. While a cast plays, Save "..." to the library (the receiver's
service does it: it gets ytcast.save through JSONRPC.NotifyAll, as from Kinopilot); the saves running and waiting,
each of which can be stopped or taken off the queue (ytcast.save_cancel); and the settings."""

import json

import xbmc
import xbmcaddon
import xbmcgui

from . import premium_login


def notify(addon, message, data):
    xbmc.executeJSONRPC(json.dumps({"jsonrpc": "2.0", "id": 1, "method": "JSONRPC.NotifyAll", "params": {
        "sender": addon.getAddonInfo("id"), "message": message, "data": data}}))


def main():
    addon = xbmcaddon.Addon()
    text = addon.getLocalizedString
    home = xbmcgui.Window(10000)
    try:
        jobs = json.loads(home.getProperty("ytcast.save.queue") or "{}").get("jobs") or []
    except ValueError:
        jobs = []
    choices = []
    video_id = home.getProperty("ytcast.video_id")
    if video_id and not any(j.get("video_id") == video_id for j in jobs):
        choices.append(("save", None, text(30146) % home.getProperty("ytcast.title")))
    for job in jobs:
        if job.get("state") == "saving":
            label = text(30179) % job.get("title")
            if job.get("percent", -1) >= 0 and job.get("where") != "mvget":
                label += " (%d%%)" % job["percent"]
        else:
            label = text(30180) % job.get("title")
        choices.append(("job", job, label))
    state = {}
    try:
        state = json.loads(home.getProperty("ytcast.save.queue") or "{}")
    except ValueError:
        pass
    if state.get("login"):
        choices.append(("login", None, premium_login.trouble_words(state["login"].get("trouble"))))
    choices.append(("settings", None, text(30147)))
    picked = xbmcgui.Dialog().select(addon.getAddonInfo("name"), [label for _, _, label in choices])
    if picked < 0:
        return
    what, job, _ = choices[picked]
    if what == "save":  # chosen here, so the TV doesn't ask again
        notify(addon, "ytcast.save", {"confirmed": True})
    elif what == "job":
        question = text(30181 if job.get("state") == "saving" else 30182) % job.get("title")
        if xbmcgui.Dialog().yesno(addon.getAddonInfo("name"), question):
            notify(addon, "ytcast.save_cancel", {"id": job["id"]})
    elif what == "login":
        premium_login.dialog()
    else:
        addon.openSettings()
