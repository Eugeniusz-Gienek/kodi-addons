# SPDX-License-Identifier: MIT
# Copyright 2026 Eugeniusz-Gienek
"""
Which folders Kodi has as music videos, and with which information provider. Kodi tells add-ons neither, and when the
provider is changed on the TV it offers to empty the folder's library first. So this reads Kodi's video database, and
changes the one field in it that says who provides the information.
"""
import glob
import os
import re
import sqlite3
from contextlib import closing

OURS = "metadata.musicvideos.filenames"
LOCAL = "metadata.local"


class Unavailable(Exception):
    """Kodi's library isn't in a file here (it's on a MySQL server, say)"""


class Folders:
    def __init__(self, database_folder, advancedsettings=""):
        """
        @param database_folder: where Kodi's databases are
        @param advancedsettings: the content of advancedsettings.xml, if there is one
        """
        if re.search(r"<videodatabase>.*?<type>\s*mysql", advancedsettings, re.IGNORECASE | re.DOTALL):
            raise Unavailable()
        found = [(int(m.group(1)), f) for f in glob.glob(os.path.join(database_folder, "MyVideos*.db"))
                 for m in [re.search(r"MyVideos(\d+)\.db$", f)] if m]
        if not found:
            raise Unavailable()
        self.file = max(found)[1]

    def _open(self):
        return closing(sqlite3.connect(self.file, timeout=20, isolation_level=None))

    def of(self, provider):
        """The music video folders with this information provider (set on the folder itself, not above it)"""
        with self._open() as db:
            return sorted(r[0] for r in db.execute(
                "SELECT strPath FROM path WHERE strContent = 'musicvideos' AND strScraper = ?", (provider,)))

    def switch(self, before, after):
        """
        Folders with one provider get the other. Kodi also forgets having seen them and what's below: files it once turned
        down get another chance. What's in the library stays as it is.
        """
        changed = self.of(before)
        with self._open() as db:
            db.execute("BEGIN IMMEDIATE")
            for path in changed:
                db.execute("UPDATE path SET strHash = NULL WHERE substr(strPath, 1, length(?)) = ?", (path, path))
                db.execute("UPDATE path SET strScraper = ?, strSettings = '' WHERE strPath = ?", (after, path))
            db.execute("COMMIT")
        return changed
