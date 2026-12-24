# Copyright 2026 Eugeniusz-Gienek
# Licensed under the MIT License, see LICENSE.txt
"""A static DASH manifest for InputStream Adaptive from yt-dlp's video and audio formats.

InputStream Adaptive plays a YouTube stream from byte ranges: where the stream's setup (initialization) ends and
where its index of pieces is. YouTube's own stream list has them, yt-dlp keeps them to itself, so they're read
from the start of each stream: the boxes of an MP4 (ftyp and moov, then the sidx index) or the elements of a
WebM (the SeekHead tells where Cues, the index, begins). Plain Python, no Kodi.
"""

from xml.sax.saxutils import escape, quoteattr

HEAD = 64 * 1024  # what's read of a stream's start; the index is fetched separately if it starts later
CHANNELS = "urn:mpeg:dash:23003:3:audio_channel_configuration:2011"

EBML, SEGMENT, SEEK_HEAD, SEEK, SEEK_ID, SEEK_POSITION, CUES, CLUSTER = (
    0x1A45DFA3, 0x18538067, 0x114D9B74, 0x4DBB, 0x53AB, 0x53AC, 0x1C53BB6B, 0x1F43B675)


class ManifestError(Exception):
    pass


class Reader(object):
    """Bytes of a stream by offset, from read(offset, length), with its start kept"""

    def __init__(self, read):
        self.read = read
        self.head = b""

    def get(self, offset, length):
        if offset + length <= len(self.head):
            return self.head[offset:offset + length]
        if offset == 0:
            self.head = self.read(0, max(length, HEAD))
            return self.head[:length]
        return self.read(offset, length)


def mp4_ranges(reader):
    """(init start, init end), (index start, index end): everything before the sidx box, and the sidx box"""
    pos = 0
    while True:
        header = reader.get(pos, 16)
        if len(header) < 8:
            break
        size, kind = int.from_bytes(header[:4], "big"), header[4:8]
        if size == 1 and len(header) >= 16:
            size = int.from_bytes(header[8:16], "big")
        if size < 8:
            break
        if kind == b"sidx":
            return (0, pos - 1), (pos, pos + size - 1)
        if kind in (b"moof", b"mdat"):
            break
        pos += size
    raise ManifestError("no sidx index in the MP4 stream")


def _vint(data, pos, keep_marker):
    """An EBML variable-length number at pos: (value, position after it)"""
    if pos >= len(data):
        raise ManifestError("WebM stream ends early")
    first = data[pos]
    length = 1
    while length <= 8 and not first & (0x80 >> (length - 1)):
        length += 1
    if length > 8 or pos + length > len(data):
        raise ManifestError("bad WebM element")
    value = first if keep_marker else first & (0xFF >> length)
    for b in data[pos + 1:pos + length]:
        value = (value << 8) | b
    return value, pos + length


def _element(data, pos):
    """(id, size, position of the data, position after the element)"""
    element_id, pos = _vint(data, pos, True)
    size, pos = _vint(data, pos, False)
    return element_id, size, pos, pos + size


def webm_ranges(reader):
    """(init start, init end), (index start, index end): everything before Cues, and Cues"""
    data = reader.get(0, HEAD)
    element_id, _, _, pos = _element(data, 0)
    if element_id != EBML:
        raise ManifestError("not a WebM stream")
    element_id, _, segment, _ = _element(data, pos)
    if element_id != SEGMENT:
        raise ManifestError("no WebM segment")
    cues, pos = None, segment
    while pos < len(data) and cues is None:
        element_id, size, inside, after = _element(data, pos)
        if element_id == CUES:
            cues = pos
        elif element_id == CLUSTER:
            break
        elif element_id == SEEK_HEAD:
            p = inside
            while p < min(after, len(data)):
                seek_id, _, seek_inside, seek_after = _element(data, p)
                if seek_id == SEEK:
                    target, position, q = None, None, seek_inside
                    while q < seek_after:
                        child, child_size, child_inside, child_after = _element(data, q)
                        value = data[child_inside:child_after]
                        if child == SEEK_ID:
                            target = int.from_bytes(value, "big")
                        elif child == SEEK_POSITION:
                            position = int.from_bytes(value, "big")
                        q = child_after
                    if target == CUES and position is not None:
                        cues = segment + position
                p = seek_after
        pos = after
    if cues is None:
        raise ManifestError("no Cues index in the WebM stream")
    header = reader.get(cues, 16)
    element_id, size, inside, _ = _element(header, 0)
    if element_id != CUES:
        raise ManifestError("Cues not where the SeekHead says")
    return (0, cues - 1), (cues, cues + inside + size - 1)


def ranges(fmt, read):
    """The format's (init, index) byte ranges, from read(offset, length) on its stream"""
    reader = Reader(read)
    if fmt.get("ext") in ("webm", "weba"):
        return webm_ranges(reader)
    return mp4_ranges(reader)


def mime(fmt, kind):
    return "%s/%s" % (kind, "webm" if fmt.get("ext") in ("webm", "weba") else "mp4")


def bandwidth(fmt, duration):
    rate = fmt.get("tbr") or fmt.get("vbr") or fmt.get("abr")
    if rate:
        return int(rate * 1000)
    size = fmt.get("filesize") or fmt.get("filesize_approx")
    return int(size * 8 / duration) if size and duration else 1


def _representation(fmt, codecs, init, index, duration, extra=""):
    attrs = ['id=%s' % quoteattr(str(fmt.get("format_id") or "1")), "codecs=%s" % quoteattr(codecs),
             'bandwidth="%d"' % bandwidth(fmt, duration)]
    if fmt.get("width") and fmt.get("height"):
        attrs.append('width="%d" height="%d"' % (fmt["width"], fmt["height"]))
    if fmt.get("fps"):
        attrs.append('frameRate="%s"' % int(round(fmt["fps"])))
    if fmt.get("asr"):
        attrs.append('audioSamplingRate="%d"' % fmt["asr"])
    lines = ["      <Representation %s>" % " ".join(attrs)]
    if extra:
        lines.append(extra)
    lines += ["        <BaseURL>%s</BaseURL>" % escape(fmt["url"]),
              '        <SegmentBase indexRange="%d-%d">' % index,
              '          <Initialization range="%d-%d"/>' % init,
              "        </SegmentBase>",
              "      </Representation>"]
    return lines


def build(duration, video, audio):
    """The manifest's text. video and audio: (yt-dlp format, (init range), (index range)); audio may be None."""
    duration = float(duration or 0)
    lines = ['<?xml version="1.0" encoding="UTF-8"?>',
             '<MPD xmlns="urn:mpeg:dash:schema:mpd:2011" profiles="urn:mpeg:dash:profile:isoff-on-demand:2011" '
             'type="static" minBufferTime="PT1.5S" mediaPresentationDuration="PT%.3fS">' % duration,
             "  <Period>"]
    fmt, init, index = video
    lines.append('    <AdaptationSet id="1" contentType="video" mimeType="%s" subsegmentAlignment="true" '
                 'startWithSAP="1">' % mime(fmt, "video"))
    lines += _representation(fmt, fmt.get("vcodec") or "", init, index, duration)
    lines.append("    </AdaptationSet>")
    if audio:
        fmt, init, index = audio
        lang = (fmt.get("language") or "und").split("-")[0] or "und"
        lines.append('    <AdaptationSet id="2" contentType="audio" mimeType="%s" lang=%s default="true" '
                     'original="true" subsegmentAlignment="true" startWithSAP="1">'
                     % (mime(fmt, "audio"), quoteattr(lang)))
        extra = '        <AudioChannelConfiguration schemeIdUri="%s" value="%d"/>' % (
            CHANNELS, fmt.get("audio_channels") or 2)
        lines += _representation(fmt, fmt.get("acodec") or "", init, index, duration, extra)
        lines.append("    </AdaptationSet>")
    lines += ["  </Period>", "</MPD>", ""]
    return "\n".join(lines)
