# Copyright 2026 Eugeniusz-Gienek
# Licensed under the MIT License, see LICENSE.txt
"""Which of Kodi's audio streams to play for a cast. Plain Python, so it can be tested without Kodi.

The YouTube add-on marks YouTube's original track in its manifests (original="true"), which Kodi reports as
"isoriginal"; Tubed marks none, so with it the audio stays as it starts. YouTube's track ids are "<language>.<kind>", kind 4 being the original and 3 or 10 a
dub (10 the automatic one), as the YouTube add-on reads them.
"""

import re

ORIGINAL_KIND = "4"
TRACK_ID = re.compile(r"^([a-zA-Z]{2,3}(?:-[a-zA-Z0-9]+)?)\.(\d+)$")


def original_stream(streams, current):
    """The stream to switch to so the original plays, or None when it already does or none is marked"""
    if len(streams or []) < 2 or (current or {}).get("isoriginal"):
        return None
    marked = [s for s in streams if s.get("isoriginal")]
    if not marked:
        return None
    # The same track can come in several codecs: the one in the current stream's codec, if there is one
    same_codec = [s for s in marked if s.get("codec") == (current or {}).get("codec")]
    return (same_codec or marked)[0]


def track_id_in(payload):
    """A YouTube audio track id ("en.4") anywhere in a message's values"""
    values = payload.values() if isinstance(payload, dict) else [payload]
    for value in values:
        if isinstance(value, str) and TRACK_ID.match(value.strip()):
            return value.strip()
    return None


def stream_for_track(streams, track_id, iso639_2=None):
    """The stream for a YouTube track id. iso639_2 turns "en" into Kodi's "eng" (xbmc.convertLanguage)."""
    m = TRACK_ID.match(track_id or "")
    if not m or not streams:
        return None
    lang, kind = m.group(1).lower(), m.group(2)
    if kind == ORIGINAL_KIND:
        marked = [s for s in streams if s.get("isoriginal")]
        if marked:
            return marked[0]
    wanted = {lang, lang.split("-")[0]}
    if iso639_2:
        try:
            wanted.add((iso639_2(lang.split("-")[0]) or "").lower())
        except Exception:
            pass
    matching = [s for s in streams if (s.get("language") or "").lower() in wanted]
    if kind != ORIGINAL_KIND:
        # A dub: not the original one in that language, when there are both
        dubs = [s for s in matching if not s.get("isoriginal")]
        matching = dubs or matching
    return matching[0] if matching else None
