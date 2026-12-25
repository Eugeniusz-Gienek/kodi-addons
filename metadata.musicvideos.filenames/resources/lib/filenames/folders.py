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
# What a folder is, for apps
OURS_ALREADY, LOCAL_ONLY, OTHER, FILMS, NOTHING = "ours", "local", "other", "films", "none"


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
                self._forget_below(db, path)
                db.execute("UPDATE path SET strScraper = ?, strSettings = '' WHERE strPath = ?", (after, path))
            db.execute("COMMIT")
        return changed

    @staticmethod
    def _forget_below(db, path):
        db.execute("UPDATE path SET strHash = NULL WHERE substr(strPath, 1, length(?)) = ?", (path, path))

    def about(self, folder):
        """
        What Kodi has this folder as
        @return: one of the words above, and the folder that decides it: this one or one it's in
        """
        with self._open() as db:
            row = db.execute(
                "SELECT strPath, strContent, strScraper FROM path WHERE (strContent <> '' OR exclude = 1)"
                " AND substr(?, 1, length(strPath)) = strPath ORDER BY length(strPath) DESC LIMIT 1", (folder,)).fetchone()
        if not row or not row[1]:
            return NOTHING, folder
        path, content, provider = row
        if content != "musicvideos":
            return FILMS, path
        return {OURS: OURS_ALREADY, LOCAL: LOCAL_ONLY}.get(provider, OTHER), path

    def use_for(self, folder):
        """
        This provides for the folder from now on (or for the one it's in, when Kodi has that as music videos), whatever it was
        before. A folder that Kodi has as nothing becomes one of music videos; one of films or TV shows stays what it is.
        @return: like about, how it is afterwards
        """
        state, path = self.about(folder)
        if state == FILMS:
            return state, path
        with self._open() as db:
            db.execute("BEGIN IMMEDIATE")
            if db.execute("SELECT 1 FROM path WHERE strPath = ?", (path,)).fetchone() is None:
                # Like Kodi's "Set content" does it, for this folder and what's in it
                above = db.execute("SELECT idPath FROM path WHERE substr(?, 1, length(strPath)) = strPath"
                                   " ORDER BY length(strPath) DESC LIMIT 1", (path,)).fetchone()
                db.execute("INSERT INTO path (strPath, idParentPath) VALUES (?, ?)", (path, above[0] if above else None))
            if state == NOTHING:
                db.execute("UPDATE path SET strContent = 'musicvideos', scanRecursive = 2147483647, useFolderNames = 0,"
                           " noUpdate = 0, exclude = 0 WHERE strPath = ?", (path,))
            if state != OURS_ALREADY:
                db.execute("UPDATE path SET strScraper = ?, strSettings = '' WHERE strPath = ?", (OURS, path))
            self._forget_below(db, path)
            db.execute("COMMIT")
        return OURS_ALREADY, path
