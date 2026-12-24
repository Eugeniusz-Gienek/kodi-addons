# Copyright 2026 Eugeniusz-Gienek
# Licensed under the MIT License, see LICENSE.txt
"""YouTube Cast Receiver under Programs: its small menu (resources/lib/ytcast/menu.py)."""

import os
import sys

import xbmcaddon
import xbmcvfs

sys.path.insert(0, os.path.join(xbmcvfs.translatePath(xbmcaddon.Addon().getAddonInfo("path")), "resources", "lib"))

from ytcast.menu import main  # noqa: E402

if __name__ == "__main__":
    main()
