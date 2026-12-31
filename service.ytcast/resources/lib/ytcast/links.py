# Copyright 2026 Eugeniusz-Gienek
# Licensed under the MIT License, see LICENSE.txt
"""YouTube links: which video one is, and what that's called.

Plain Python, no Kodi.
"""

import json
import re
import urllib.parse
import urllib.request

VIDEO_ID = re.compile(r"[A-Za-z0-9_-]{11}")
HOSTS = {"youtube.com", "youtube-nocookie.com"}  # and what's under them: www., m., music.
TITLE_LENGTH = 200


def video_id(link):
    """The video a link (or a bare video id) is, or None: youtube.com/watch?v=, youtu.be/, /shorts/, /live/,
    /embed/, on YouTube Music and the mobile site too"""
    link = link.strip() if isinstance(link, str) else ""
    if VIDEO_ID.fullmatch(link):
        return link
    if "://" not in link:
        link = "https://" + link
    try:
        parts = urllib.parse.urlsplit(link)
        host = (parts.hostname or "").lower()
    except ValueError:
        return None
    if parts.scheme not in ("http", "https"):
        return None
    path = [p for p in parts.path.split("/") if p]
    found = None
    if host in ("youtu.be", "www.youtu.be"):
        found = path[0] if path else None
    elif any(host == h or host.endswith("." + h) for h in HOSTS):
        if path[:1] == ["watch"]:
            found = (urllib.parse.parse_qs(parts.query).get("v") or [None])[0]
        elif len(path) > 1 and path[0] in ("shorts", "live", "embed", "v"):
            found = path[1]
    return found if found and VIDEO_ID.fullmatch(found) else None


def clean_title(title):
    """A title someone sent, for showing: one line, not endless, and no Kodi formatting"""
    if not isinstance(title, str):
        return ""
    title = re.sub(r"\[/?(B|I|CR|COLOR|UPPERCASE|LOWERCASE|CAPITALIZE|LIGHT|TABS)\b[^\]]*\]", " ", title, flags=re.I)
    title = " ".join("".join(c if c.isprintable() else " " for c in title).split())
    return title if len(title) <= TITLE_LENGTH else title[:TITLE_LENGTH - 1].rstrip() + "…"


def look_up_title(video, opener=urllib.request.urlopen, timeout=6):
    """What YouTube calls a video (its oEmbed), or "" when it doesn't say"""
    link = "https://www.youtube.com/oembed?" + urllib.parse.urlencode(
        {"format": "json", "url": "https://www.youtube.com/watch?v=" + video})
    try:
        with opener(link, timeout=timeout) as response:
            return clean_title(json.loads(response.read(65536)).get("title"))
    except Exception:  # private, not embeddable, no network: the save itself says what's wrong
        return ""
