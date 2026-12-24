# Copyright 2026 Eugeniusz-Gienek
# Licensed under the MIT License, see LICENSE.txt
"""mvtag's reading of names: file names and YouTube titles"""

import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "script.module.ytcast.ytdlp", "lib"))
from ytcast_ytdlp import mvtag  # noqa: E402

NAMES = [
    # as labels name their videos: the quoted part is the title
    ("TARJA 'Last Christmas' - Official Video", ("TARJA", "Last Christmas")),
    ("TARJA \u2018Frosttide\u2019 (Official Video)", ("TARJA", "Frosttide")),
    ('Lindsey Stirling "Crystallize" (Official Video)', ("Lindsey Stirling", "Crystallize")),
    ("NIGHTWISH 'Élan' [OFFICIAL VIDEO]", ("NIGHTWISH", "Élan")),
    ("TARJA 'Don't Stop Believin'' - Official Video", ("TARJA", "Don't Stop Believin'")),
    ("TARJA 'Railroads' - Live", ("TARJA", "Railroads (Live)")),
    ("TARJA 'Railroads' - Live at Wacken 2023", ("TARJA", "Railroads (Live at Wacken 2023)")),
    ('Tarja "Until My Last Breath" feat. Someone - Official Video', ("Tarja", "Until My Last Breath feat. Someone")),
    ("Epica 'Cry for the Moon' - Our Second Single from the Album", ("Epica", "Cry for the Moon")),
    ('Ayreon - "The Day That The World Breaks Down" (Official Video)',
     ("Ayreon", "The Day That The World Breaks Down (Official Video)")),
    # quotes that aren't a title: as before
    ("Johnny 'Guitar' Watson - Song", ("Johnny 'Guitar' Watson", "Song")),
    ("Guns N' Roses - Patience", ("Guns N' Roses", "Patience")),
    ("Dio - Rock 'n' Roll Children", ("Dio", "Rock 'n' Roll Children")),
    ("Rock 'n' Roll Children", (None, "Rock 'n' Roll Children")),
    # the usual: as before
    ("BEYOND THE BLACK - Reincarnation (OFFICIAL VIDEO)", ("BEYOND THE BLACK", "Reincarnation (OFFICIAL VIDEO)")),
    ("Theatre of Tragedy - Image", ("Theatre of Tragedy", "Image")),
    ("Beyond The Black feat. Elize Ryd - Hallelujah (Live)", ("Beyond The Black feat. Elize Ryd", "Hallelujah (Live)")),
    ("tarja - Frosttide [dlrQFzLneY4]", ("tarja", "Frosttide")),
]


class ParseTest(unittest.TestCase):
    def test_names(self):
        for name, expected in NAMES:
            self.assertEqual(mvtag.parse_stem(name), expected, name)

    def test_hint_for_a_label_title(self):
        """What mvtag searches MusicBrainz with for a video named like that"""
        artist, title = mvtag.parse_stem("TARJA 'Last Christmas' - Official Video")
        hint = mvtag.make_hint(artist, title)
        self.assertEqual((hint["mains"], hint["base"]), (["TARJA"], "Last Christmas"))


if __name__ == "__main__":
    unittest.main()
