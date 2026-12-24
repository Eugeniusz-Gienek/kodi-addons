# Copyright 2026 Eugeniusz-Gienek
# Licensed under the MIT License, see LICENSE.txt
"""Tells from Kodi's log when the stream of a cast broke.

When YouTube stops sending a video partway (it refuses the rest with 403 Forbidden, for one), neither the YouTube
add-on (nor Tubed) nor InputStream Adaptive, which both play through, tells other add-ons: the player runs dry, and
the picture freezes or breaks up into coloured blocks, the sound stutters. They write it to Kodi's log, though, so
that's where the service looks, and only while one of its own videos plays.

InputStream Adaptive tries a piece of the stream up to 6 times (10 for a live stream): after a failed try it waits
half a second (a second, live) and logs the next attempt. A failure with no next attempt after it means it gave up,
and that stream has ended: the picture or the sound breaks once the player gets there, seconds later. That's the
sign looked for. Should a version of it log otherwise, the player's own trouble after failed pieces counts too:
the stream stalled, or the sound keeps drifting out of step.

It also sees a cast that doesn't start: Kodi logs the address it couldn't open (the YouTube add-on's own little
server didn't hand InputStream Adaptive the video in time, for one), and then shows its "Playback failed" box; or
the YouTube add-on logs that it didn't run at all, which Kodi doesn't log anything about.
"""

import os
import re
import time

PIECE = re.compile(r"inputstream\.adaptive: .*?\[AS-(\d+)\] (?:(Download failed)|Segment download failed, attempt)")
STALLED = re.compile(r"CVideoPlayer(?:Audio|Video)::Process - stream stalled")
AUDIO_ADRIFT = re.compile(r"ActiveAE - large audio sync error")
OPEN_FAILED = re.compile(r"(?:OpenInputStream - error opening|skipping unplayable item: \d+, path) \[(.*)\]")
# The YouTube add-on (version 7) refusing to run at all while Kodi is still busy with an earlier try
ADDON_REFUSED = re.compile(r"\[plugin\.video\.youtube\] .*Plugin call ended")
# The YouTube add-on (version 7) logs YouTube's reasons for refusing a client, this one among them
SIGN_IN_ASKED = re.compile(r"'Please sign in'")
GAVE_UP_AFTER = 3  # seconds with no next attempt after a failed one: well past InputStream Adaptive's wait
ADRIFT_LINES = 20  # it logs that about 50 times a second while it lasts
MAX_READ = 1 << 20


class LogTail(object):
    """The lines written to a log file since start()"""

    def __init__(self, path):
        self.path = path
        self.offset = None
        self.file_id = None
        self.rest = b""

    def _stat(self):
        try:
            st = os.stat(self.path)
            return st.st_ino, st.st_size
        except (OSError, TypeError):
            return None, 0

    def start(self):
        self.file_id, self.offset = self._stat()
        self.rest = b""

    def lines(self):
        if self.offset is None:
            return []
        file_id, size = self._stat()
        if file_id != self.file_id or size < self.offset:  # a new log: Kodi started again
            self.file_id, self.offset, self.rest = file_id, 0, b""
        if size == self.offset:
            return []
        try:
            with open(self.path, "rb") as f:
                f.seek(self.offset)
                data = f.read(min(size - self.offset, MAX_READ))
        except OSError:
            return []
        self.offset += len(data)
        found = (self.rest + data).split(b"\n")
        self.rest = found.pop()
        if len(self.rest) > MAX_READ:
            self.rest = b""
        return [line.decode("utf-8", "replace") for line in found]


class StreamWatch(object):
    """Follows one video from start(): poll() says True once its stream broke"""

    def __init__(self, tail, clock=time.monotonic):
        self.tail = tail
        self.clock = clock
        self.watching = False
        self.failed = 0
        self.waiting = {}  # stream -> when its last failed try was seen, no next attempt since
        self.adrift = 0
        self.broke = False
        self.sign_in_asked = False
        self.url = None
        self.start_failed = False

    def start(self, url=None, again=False):
        """url: what Kodi was asked to play. again: the same video asked for anew, what YouTube said about it
        before still holds"""
        self.tail.start()
        self.watching = True
        self.url = url
        self.start_failed = False
        self.failed = 0
        self.waiting = {}
        self.adrift = 0
        self.broke = False
        if not again:
            self.sign_in_asked = False

    def stop(self):
        self.watching = False

    def poll(self):
        if not self.watching:
            return False
        now = self.clock()
        for line in self.tail.lines():
            piece = PIECE.search(line)
            if piece:
                if piece.group(2):
                    self.failed += 1
                    self.waiting[piece.group(1)] = now
                else:
                    self.waiting.pop(piece.group(1), None)
            elif SIGN_IN_ASKED.search(line):
                self.sign_in_asked = True
            elif OPEN_FAILED.search(line):
                self.start_failed = self.start_failed or OPEN_FAILED.search(line).group(1) == self.url
            elif ADDON_REFUSED.search(line):
                self.start_failed = True
            elif self.failed and STALLED.search(line):
                # Ran dry after pieces didn't come: a stall alone is just a slow network catching up
                self.broke = True
            elif self.failed and AUDIO_ADRIFT.search(line):
                self.adrift += 1
                self.broke = self.broke or self.adrift >= ADRIFT_LINES
        if any(now - seen >= GAVE_UP_AFTER for seen in self.waiting.values()):
            self.broke = True  # InputStream Adaptive gave up on a piece
        return self.broke
