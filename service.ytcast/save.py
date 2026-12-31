# Copyright 2026 Eugeniusz-Gienek
# Licensed under the MIT License, see LICENSE.txt
"""YouTube Cast Receiver under Programs: its small menu (resources/lib/ytcast/menu.py), and from the settings the
dialog about the login for YouTube Premium's sound (premium_login.py)."""

import os
import sys

import xbmcaddon
import xbmcvfs

sys.path.insert(0, os.path.join(xbmcvfs.translatePath(xbmcaddon.Addon().getAddonInfo("path")), "resources", "lib"))

from ytcast import menu, premium_login  # noqa: E402

if __name__ == "__main__":
    if sys.argv[1:] == ["premium"]:
        premium_login.dialog()
    else:
        menu.main()
