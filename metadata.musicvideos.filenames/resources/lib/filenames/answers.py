# SPDX-License-Identifier: MIT
# Copyright 2026 Eugeniusz-Gienek
"""
What the scraper told Kodi during this scan, for the service to know which new music videos are its doing: the ones with an
.nfo, or edited by someone, are none of its business
"""
import json
import os

import xbmcvfs

ID = "metadata.musicvideos.filenames"


def _file():
    folder = xbmcvfs.translatePath("special://profile/addon_data/%s/" % ID)
    os.makedirs(folder, exist_ok=True)
    return os.path.join(folder, "answers.txt")


def _line(artists, title):
    return json.dumps([artists, title], ensure_ascii=False)


def remember(song):
    with open(_file(), "a", encoding="utf-8") as f:
        f.write(_line(song.artists, song.title) + "\n")


def gave(artists, title):
    try:
        with open(_file(), encoding="utf-8") as f:
            return _line(artists, title) in f.read().split("\n")
    except OSError:
        return False


def forget():
    try:
        os.remove(_file())
    except OSError:
        pass
