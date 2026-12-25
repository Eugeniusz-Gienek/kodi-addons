# SPDX-License-Identifier: MIT
# Copyright 2026 Eugeniusz-Gienek
"""Music Videos by File Name: what file names say"""
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                                "metadata.musicvideos.filenames", "resources", "lib"))
from filenames.names import Song, artists_in, of_file, parse  # noqa: E402


class Names(unittest.TestCase):
    def test_artist_and_title(self):
        for name, artists, title in (
                ("Band - Song", ["Band"], "Song"),
                ("AC-DC - Thunderstruck", ["AC-DC"], "Thunderstruck"),
                ("Prince - 1999", ["Prince"], "1999"),
                ("Band – Song – Live", ["Band"], "Song - Live"),
                ("03 - Band - Song", ["Band"], "Song"),
                ("Band- Song", ["Band"], "Song"),
                ("ABBA-Waterloo", ["ABBA"], "Waterloo"),
                ("Гурт - Пісня", ["Гурт"], "Пісня"),
                ("Band_-_The_Song", ["Band"], "The Song"),
                ("Simon & Garfunkel - The Boxer", ["Simon & Garfunkel"], "The Boxer"),
                ("Anti-Hero", [], "Anti-Hero"),
                ("Emptiness", [], "Emptiness"),
                ("07. Emptiness", [], "Emptiness"),
                ("99 Luftballons", [], "99 Luftballons")):
            self.assertEqual(Song(artists, title), parse(name), name)

    def test_noise_goes_and_the_rest_stays(self):
        for name, title in (
                ("Band - Song (Official Music Video)", "Song"),
                ("Band - Song [4K HDR] (Official Video) [dQw4w9WgXcQ]", "Song"),
                ("Band - Song (Official Video HD 1080p)", "Song"),
                ("Band - Song (Live in Wacken)", "Song (Live in Wacken)"),
                ("Band - Song (Official Live Video)", "Song (Official Live Video)"),
                ("Band - Song [Soundtracks]", "Song [Soundtracks]"),
                ("Band - Highway To Hell (AC-DC Cover)", "Highway To Hell (AC-DC Cover)"),
                ("Band - (Official Video)", "Band")):
            self.assertEqual(title, parse(name).title, name)

    def test_year(self):
        self.assertEqual(Song(["Band"], "Song", 1985), parse("Band - Song (1985)"))
        self.assertEqual(Song(["Band"], "(2012)"), parse("Band - (2012)"))

    def test_guests(self):
        self.assertEqual(["Kamelot", "Alissa White-Gluz"], artists_in("Kamelot feat. Alissa White-Gluz"))
        self.assertEqual(["Band", "A", "B", "C"], artists_in("Band (ft. A, B & C)"))
        self.assertEqual(["Daft Punk"], artists_in("Daft Punk"))
        self.assertEqual(Song(["Within Temptation", "Tarja"], "Paradise (What About Us)"),
                         parse("Within Temptation feat. Tarja - Paradise (What About Us)"))

    def test_folder_stands_in_for_the_artist(self):
        self.assertEqual(Song(["Band"], "Song"), of_file("smb://nas/clips/Band/Song.mp4", True))
        self.assertEqual(Song(["Band"], "Song"), of_file("D:\\clips\\Band\\Song.mp4", True))
        self.assertEqual(Song([], "Song"), of_file("/clips/Band/Song.mp4", False))
        self.assertEqual(Song([], "Song"), of_file("/clips/2019/Song.mp4", True))
        self.assertEqual(Song(["Other"], "Song"), of_file("/clips/Band/Other - Song.mp4", True))
        self.assertEqual("Mr. Brightside", of_file("/clips/Mr. Brightside.mkv").title)


if __name__ == "__main__":
    unittest.main()
