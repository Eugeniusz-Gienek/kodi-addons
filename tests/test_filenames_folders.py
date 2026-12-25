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
                       " strHash text, strSettings text, scanRecursive integer, useFolderNames bool, noUpdate bool,"
                       " exclude bool, idParentPath integer)")
            if version == 131:
                db.executemany("INSERT INTO path (idPath, strPath, strContent, strScraper, strHash, strSettings) VALUES (?, ?, ?, ?, ?, ?)", ROWS)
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

    def test_what_a_folder_is(self):
        folders = Folders(self.dir.name)
        self.assertEqual(("local", "/clips/"), folders.about("/clips/Band/"))
        self.assertEqual(("other", "/clips_2/"), folders.about("/clips_2/"))
        self.assertEqual(("films", "/films/"), folders.about("/films/Old ones/"))
        self.assertEqual(("none", "/holidays/2019/"), folders.about("/holidays/2019/"))

    def test_used_for_one_folder(self):
        folders = Folders(self.dir.name)
        # The one it's in decides
        self.assertEqual(("ours", "/clips/"), folders.use_for("/clips/Band/"))
        self.assertEqual(["smb://nas/100%/"], folders.of(LOCAL))
        self.assertEqual(("ours", "/clips_2/"), folders.use_for("/clips_2/"))
        # Not music videos so far
        self.assertEqual(("ours", "/holidays/2019/"), folders.use_for("/holidays/2019/"))
        self.assertEqual(("ours", "/holidays/2019/"), folders.about("/holidays/2019/Day 1/"))
        self.assertEqual(("none", "/holidays/"), folders.about("/holidays/"))
        # Films stay films
        self.assertEqual(("films", "/films/"), folders.use_for("/films/"))
        self.assertEqual((4, LOCAL, "jkl"), self.rows()[3])
        self.assertEqual([(1, OURS, None), (2, None, None), (3, OURS, None)], self.rows()[:3])

    def test_a_folder_kodi_was_told_to_leave_out(self):
        db = sqlite3.connect(os.path.join(self.dir.name, "MyVideos131.db"))
        db.execute("INSERT INTO path (idPath, strPath, exclude) VALUES (9, '/clips/Not these/', 1)")
        db.commit()
        db.close()
        folders = Folders(self.dir.name)
        self.assertEqual(("none", "/clips/Not these/"), folders.about("/clips/Not these/"))
        self.assertEqual(("ours", "/clips/Not these/"), folders.use_for("/clips/Not these/"))
        self.assertEqual(("ours", "/clips/Not these/"), folders.about("/clips/Not these/"))
        self.assertEqual(("local", "/clips/"), folders.about("/clips/"))

    def test_not_on_a_database_server(self):
        with self.assertRaises(Unavailable):
            Folders(self.dir.name, "<advancedsettings><videodatabase>\n <type>mysql</type></videodatabase></advancedsettings>")
        # Music on a server, videos not
        Folders(self.dir.name, "<advancedsettings><musicdatabase><type>mysql</type></musicdatabase></advancedsettings>")
        with tempfile.TemporaryDirectory() as empty, self.assertRaises(Unavailable):
            Folders(empty)


if __name__ == "__main__":
    unittest.main()
