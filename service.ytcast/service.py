# Copyright 2026 Eugeniusz-Gienek
# Licensed under the MIT License, see LICENSE.txt
"""YouTube Cast Receiver: Kodi shows up in the YouTube app's cast list, and plays what's cast to it.

Runs while Kodi runs: SSDP and DIAL so the app finds Kodi and can pair, one lounge session each for the YouTube
and YouTube Music apps, and the receiver in between, which plays through the YouTube add-on or Tubed.
"""

import os
import sys

import xbmcaddon
import xbmcvfs

sys.path.insert(0, os.path.join(xbmcvfs.translatePath(xbmcaddon.Addon().getAddonInfo("path")), "resources", "lib"))

from ytcast.kodi_service import Service  # noqa: E402

if __name__ == "__main__":
    Service().run()
