# SPDX-License-Identifier: MIT
# Copyright 2026 Eugeniusz-Gienek
"""Music Videos by File Name: the folders it's used for, in Kodi's video database"""
import os
import sqlite3
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                                "metadata.musicvideos.filenames", "resources", "lib"))
from filenames.folders import LOCAL, OURS, Folders, Unavailable  # noqa: E402

ROWS = (
    (1, "/clips/", "musicvideos", LOCAL, "abc", "<settings/>"),
    (2, "/clips/Band/", None, None, "def", None),
    (3, "/clips_2/", "musicvideos", "metadata.musicvideos.theaudiodb.com", "ghi", None),
    (4, "/films/", "movies", LOCAL, "jkl", None),
    (5, "smb://nas/100%/", "musicvideos", LOCAL, "mno", None),
)


class InKodisDatabase(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        for version in (99, 131):
            db = sqlite3.connect(os.path.join(self.dir.name, "MyVideos%d.db" % version))
            db.execute("CREATE TABLE path (idPath integer primary key, strPath text, strContent text, strScraper text,"
                       " strHash text, strSettings text)")
            if version == 131:
                db.executemany("INSERT INTO path VALUES (?, ?, ?, ?, ?, ?)", ROWS)
            db.commit()
            db.close()

    def tearDown(self):
        self.dir.cleanup()

    def rows(self):
        db = sqlite3.connect(os.path.join(self.dir.name, "MyVideos131.db"))
        try:
            return db.execute("SELECT idPath, strScraper, strHash FROM path ORDER BY idPath").fetchall()
        finally:
            db.close()

    def test_there_and_back(self):
        folders = Folders(self.dir.name)
        self.assertEqual(["/clips/", "smb://nas/100%/"], folders.of(LOCAL))
        self.assertEqual(["/clips/", "smb://nas/100%/"], folders.switch(LOCAL, OURS))
        # Only those, and Kodi looks at them and what's below again
        self.assertEqual([(1, OURS, None), (2, None, None), (3, "metadata.musicvideos.theaudiodb.com", "ghi"),
                          (4, LOCAL, "jkl"), (5, OURS, None)], self.rows())
        self.assertEqual([], folders.of(LOCAL))
        folders.switch(OURS, LOCAL)
        self.assertEqual(["/clips/", "smb://nas/100%/"], folders.of(LOCAL))
        self.assertEqual([], folders.switch(OURS, LOCAL))

    def test_not_on_a_database_server(self):
        with self.assertRaises(Unavailable):
            Folders(self.dir.name, "<advancedsettings><videodatabase>\n <type>mysql</type></videodatabase></advancedsettings>")
        # Music on a server, videos not
        Folders(self.dir.name, "<advancedsettings><musicdatabase><type>mysql</type></musicdatabase></advancedsettings>")
        with tempfile.TemporaryDirectory() as empty, self.assertRaises(Unavailable):
            Folders(empty)


if __name__ == "__main__":
    unittest.main()
