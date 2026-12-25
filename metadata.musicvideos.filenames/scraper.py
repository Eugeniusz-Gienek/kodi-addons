# SPDX-License-Identifier: MIT
# Copyright 2026 Eugeniusz-Gienek
"""
What Kodi asks about a music video it has no .nfo for: "find" with the file's name, then "getdetails" for what was found.
Nothing is looked up anywhere, the name says it all.
"""
import os
import sys
from urllib.parse import parse_qsl

import xbmcgui
import xbmcplugin

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "resources", "lib"))
from filenames import answers, names  # noqa: E402


def details(name):
    song = names.parse(name)
    if not song.artists:
        # "Prince - 1999" arrives here as Prince, year 1999: no year then, the service finds the right one
        song.year = None
    item = xbmcgui.ListItem(song.title, offscreen=True)
    if hasattr(item.getVideoInfoTag(), "setArtists"):
        tag = item.getVideoInfoTag()
        tag.setMediaType("musicvideo")
        tag.setTitle(song.title)
        tag.setArtists(song.artists)
        if song.year:
            tag.setYear(song.year)
    else:
        # Kodi 19
        info = {"mediatype": "musicvideo", "title": song.title, "artist": song.artists}
        if song.year:
            info["year"] = song.year
        item.setInfo("video", info)
    return song, item


def main(handle, query):
    asked = dict(parse_qsl(query.lstrip("?"), keep_blank_values=True))
    action = asked.get("action")
    if action == "find":
        name = asked.get("title", "")
        if name:
            # Kodi cuts a year off the name
            url = "%s (%s)" % (name, asked["year"]) if asked.get("year") else name
            xbmcplugin.addDirectoryItem(handle, url, details(name)[1], True)
        xbmcplugin.endOfDirectory(handle, bool(name))
    elif action == "getdetails":
        song, item = details(asked.get("url", ""))
        # Kodi also cuts names at words it takes for a rip's quality, so "AC-DC - Thunderstruck" arrives here as "AC" ("DC" is
        # its director's cut). The service knows the whole name and puts that right a moment later
        answers.remember(song)
        xbmcplugin.setResolvedUrl(handle, True, item)
    else:
        xbmcplugin.endOfDirectory(handle, False)


if __name__ == "__main__":
    main(int(sys.argv[1]), sys.argv[2])
