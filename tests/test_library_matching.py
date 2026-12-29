"""Tests for library-folder mapping driven disambiguation of duplicate provider IDs."""
from __future__ import annotations

import unittest

from src.matcher import build_pairs
from src.models import JELLYFIN, KODI, LibraryMapping
from tests.helpers import make_item

MOVIES_3D = LibraryMapping("Movies", "/media/QNAP/Downloaded 3D Movies",
                           "nfs://192.168.234.10/Multimedia/Videos/Downloaded 3D Movies")
MOVIES = LibraryMapping("Movies", "/media/QNAP/Movies",
                        "nfs://192.168.234.11/Media/Movies")
MAPPINGS = (MOVIES_3D, MOVIES)

KODI_3D_PATH = (
    "nfs://192.168.234.10/Multimedia/Videos/Downloaded 3D Movies/"
    "Aquaman (2018)/Aquaman 3D.mkv"
)
KODI_FLAT_PATH = "nfs://192.168.234.11/Media/Movies/Aquaman (2018)/Aquaman.mkv"


class AmbiguousMatchTests(unittest.TestCase):
    def make_twins(self):
        return (
            make_item(JELLYFIN, item_id="jf-3d", keys=("tmdb:movie:297802",),
                      path="/media/QNAP/Downloaded 3D Movies/Aquaman (2018)/Aquaman 3D.mkv"),
            make_item(JELLYFIN, item_id="jf-flat", keys=("tmdb:movie:297802",),
                      path="/media/QNAP/Movies/Aquaman (2018)/Aquaman.mkv"),
        )

    def test_library_folder_picks_the_3d_copy(self) -> None:
        jellyfin_3d, jellyfin_flat = self.make_twins()
        kodi = make_item(KODI, item_id="10", keys=("tmdb:movie:297802",), path=KODI_3D_PATH)
        pairs, stats = build_pairs([kodi], [jellyfin_3d, jellyfin_flat], mappings=MAPPINGS)
        self.assertEqual(len(pairs), 1)
        self.assertEqual(pairs[0].jellyfin.item_id, "jf-3d")
        self.assertEqual(pairs[0].key, "tmdb:movie:297802")
        self.assertEqual(stats.unmatched_jellyfin, 1)

    def test_each_kodi_copy_gets_its_own_jellyfin_copy(self) -> None:
        jellyfin_3d, jellyfin_flat = self.make_twins()
        kodi_3d = make_item(KODI, item_id="10", keys=("tmdb:movie:297802",), path=KODI_3D_PATH)
        kodi_flat = make_item(KODI, item_id="11", keys=("tmdb:movie:297802",), path=KODI_FLAT_PATH)
        pairs, stats = build_pairs(
            [kodi_3d, kodi_flat], [jellyfin_3d, jellyfin_flat], mappings=MAPPINGS
        )
        self.assertEqual(
            {(p.kodi.item_id, p.jellyfin.item_id) for p in pairs},
            {("10", "jf-3d"), ("11", "jf-flat")},
        )
        self.assertEqual(stats.unmatched_kodi, 0)
        self.assertEqual(stats.unmatched_jellyfin, 0)

    def test_same_folder_ambiguity_is_resolved_by_file_name(self) -> None:
        jellyfin_a = make_item(JELLYFIN, item_id="jf-a", keys=("tmdb:movie:1",),
                               path="/media/QNAP/Movies/Film (2020)/Film (2020) - 1080p.mkv")
        jellyfin_b = make_item(JELLYFIN, item_id="jf-b", keys=("tmdb:movie:1",),
                               path="/media/QNAP/Movies/Film (2020)/Film (2020) - 2160p.mkv")
        kodi = make_item(
            KODI, item_id="5", keys=("tmdb:movie:1",),
            path="nfs://192.168.234.11/Media/Movies/Film (2020)/Film (2020) - 2160p.mkv",
        )
        pairs, _stats = build_pairs([kodi], [jellyfin_a, jellyfin_b], mappings=MAPPINGS)
        self.assertEqual(len(pairs), 1)
        self.assertEqual(pairs[0].jellyfin.item_id, "jf-b")

    def test_identical_names_stay_ambiguous(self) -> None:
        jellyfin_a = make_item(JELLYFIN, item_id="jf-a", keys=("tmdb:movie:1",),
                               path="/media/QNAP/Movies/Film (2020)/Film.mkv")
        jellyfin_b = make_item(JELLYFIN, item_id="jf-b", keys=("tmdb:movie:1",),
                               path="/media/QNAP/Movies/Film (2020)/Film.mkv")
        kodi = make_item(
            KODI, item_id="5", keys=("tmdb:movie:1",),
            path="nfs://192.168.234.11/Media/Movies/Film (2020)/Film.mkv",
        )
        pairs, stats = build_pairs([kodi], [jellyfin_a, jellyfin_b], mappings=MAPPINGS)
        self.assertEqual(pairs, [])
        self.assertEqual(stats.unmatched_kodi, 1)

    def test_without_mappings_duplicates_are_still_skipped(self) -> None:
        jellyfin_3d, jellyfin_flat = self.make_twins()
        kodi = make_item(KODI, item_id="10", keys=("tmdb:movie:297802",), path=KODI_3D_PATH)
        pairs, _stats = build_pairs([kodi], [jellyfin_3d, jellyfin_flat])
        self.assertEqual(pairs, [])


if __name__ == "__main__":
    unittest.main()
