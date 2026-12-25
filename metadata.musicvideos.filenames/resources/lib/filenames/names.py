# SPDX-License-Identifier: MIT
# Copyright 2026 Eugeniusz-Gienek
"""What a music video's file name says: "Band feat. Guest - Song (Official Video) [4K].mp4" -> Band, Guest and Song"""
import re

# What's in brackets says nothing about the song when it's made of these only: "(Official Music Video HD)"
NOISE = set("""official officiel oficial music video videos audio clip videoclip lyric lyrics lyrical visualizer visualiser mv m v
    hd hq uhd fhd qhd hdr sdr 4k 8k 2k 1440p 2160p 1080p 720p 480p 360p 1080i 60fps 50fps 30fps 25fps fps full quality high
    oficjalny oficjalne teledysk klip wideo offizielles offizieller offiziell musikvideo
    офіційний офіційне відео кліп відеокліп премʼєра прем'єра premiere the and in with explicit""".split())
BRACKETS = re.compile(r"\s*[(\[{]([^()\[\]{}]*)[)\]}]")
# yt-dlp puts the video's id at the end: "Song [dQw4w9WgXcQ].mp4"
YOUTUBE_ID = re.compile(r"\s*\[([\w-]{11})\]$")
GUESTS = re.compile(r"\s*[(\[]?\s*\b(?:feat\.?|fet\.|ft\.?|featuring)\s+(.+?)[)\]]?$", re.IGNORECASE)
BETWEEN_GUESTS = re.compile(r"\s*,\s+|\s+(?:&|and|und|i|y|et|та|і|й)\s+(?!(?:the|his|her|die|das)\s)", re.IGNORECASE)
YEAR = re.compile(r"\s*\(((?:19|20)\d\d)\)$")


class Song:
    def __init__(self, artists, title, year=None):
        self.artists, self.title, self.year = artists, title, year

    def __eq__(self, other):
        return (self.artists, self.title, self.year) == (other.artists, other.title, other.year)

    def __repr__(self):
        return "Song(%r, %r, %r)" % (self.artists, self.title, self.year)


def last_part(path):
    """The file's or folder's own name, whichever way the path is written"""
    return re.split(r"[/\\]", path.rstrip("/\\"))[-1]


def folder_of(path):
    return path[:-len(last_part(path))]


def without_extension(name):
    return re.sub(r"(?<=.)\.[A-Za-z0-9]{1,5}$", "", name)


def _is_id(text):
    # "Soundtracks" has 11 letters, too, but looks like a word
    return bool(re.search(r"[\d_-]|[a-z][A-Z]", text))


def _tidy(name):
    if " " not in name:
        name = name.replace("_", " ")
    if " " not in name:
        name = name.replace(".", " ")
    m = YOUTUBE_ID.search(name)
    if m and _is_id(m.group(1)):
        name = name[:m.start()]

    def noise(m):
        words = re.split(r"[\s/,.|:+-]+", m.group(1).lower().strip())
        return "" if all(not w or w in NOISE for w in words) else m.group(0)

    return re.sub(r"\s{2,}", " ", BRACKETS.sub(noise, name)).strip(" -–—_")


def _split(name):
    """(artist, title), artist None when the name doesn't have one"""
    parts = [p.strip() for p in re.split(r"\s+[-–—‒]\s+", name) if p.strip()]
    # "03 - Band - Song"
    if len(parts) > 1 and re.fullmatch(r"\d{1,3}\.?", parts[0]):
        parts = parts[1:]
    if len(parts) > 1:
        return parts[0], " - ".join(parts[1:])
    # The space before the dash forgotten: "Band- Song"
    m = re.match(r"(\S.*?\S)[-–—]\s+(\S.*)$", parts[0] if parts else name)
    if m:
        return m.group(1), m.group(2)
    # "BAND-Song": after capitals only, so that "Anti-Hero" stays one title
    m = re.match(r"([^-a-z]*[^\W\d_a-z][^-a-z]*[^\W\d_a-z][^-a-z]*)-(\S.*)$", parts[0] if parts else name)
    if m and m.group(1).isupper():
        return m.group(1).strip(), m.group(2)
    return None, re.sub(r"^\d{1,2}\.\s+", "", parts[0] if parts else name)


def artists_in(text):
    """"Band feat. A & B" -> Band, A, B. Bands with "&" in their name stay whole"""
    m = GUESTS.search(text)
    if not m or not m.start():
        return [text]
    return [text[:m.start()].strip()] + [g.strip() for g in BETWEEN_GUESTS.split(m.group(1)) if g.strip()]


def parse(name):
    """What a file's name (without the extension) says"""
    name = _tidy(name) or name.strip()
    artist, title = _split(name)
    year = YEAR.search(title)
    if year and year.start():
        title = title[:year.start()]
    return Song(artists_in(artist) if artist else [], title.strip() or name, int(year.group(1)) if year and year.start() else None)


def of_file(path, artist_folder=False):
    """
    @param artist_folder: whether the folder it's in may stand in for a missing artist: "Band/Song.mp4"
    """
    song = parse(without_extension(last_part(path)))
    if not song.artists and artist_folder:
        folder = last_part(folder_of(path))
        if folder and not re.fullmatch(r"[\d\s.-]+", folder):
            song.artists = artists_in(folder)
    return song
