"""Tests for the last-resort file-name matching of items without provider IDs."""
from __future__ import annotations

import unittest

from src.matcher import build_pairs
from src.models import JELLYFIN, KODI, LibraryMapping
from tests.helpers import make_item

MAPPINGS = (
    LibraryMapping(
        "Movies",
        "/media/QNAP/Downloaded 3D Movies",
        "nfs://192.168.234.10/Multimedia/Videos/Downloaded 3D Movies",
    ),
    LibraryMapping(
        "Movies", "/media/QNAP/Movies", "nfs://192.168.234.11/Media/Movies"
    ),
)


class FilenameFallbackTests(unittest.TestCase):
    def test_items_without_provider_ids_match_by_relative_path(self) -> None:
        kodi = make_item(
            KODI, item_id="7", keys=(), title="Home Video",
            path="nfs://192.168.234.11/Media/Movies/Home Video (2015)/Home Video.mkv",
        )
        jellyfin = make_item(
            JELLYFIN, item_id="jf-7", keys=(), title="Home Video",
            path="/media/QNAP/Movies/Home Video (2015)/Home Video.mkv",
        )
        pairs, stats = build_pairs([kodi], [jellyfin], mappings=MAPPINGS)
        self.assertEqual(len(pairs), 1)
        self.assertEqual(pairs[0].key, "file:movie:home video (2015)/home video.mkv")
        self.assertEqual(stats.matched_by_filename, 1)
        self.assertEqual(stats.unmatched_kodi, 0)

    def test_fallback_matches_by_basename_when_folders_differ(self) -> None:
        kodi = make_item(
            KODI, item_id="8", keys=(),
            path="nfs://192.168.234.11/Media/Movies/Odd Folder/Home Video.mkv",
        )
        jellyfin = make_item(
            JELLYFIN, item_id="jf-8", keys=(),
            path="/media/QNAP/Movies/Home Video (2015)/Home Video.mkv",
        )
        pairs, stats = build_pairs([kodi], [jellyfin], mappings=MAPPINGS)
        self.assertEqual(len(pairs), 1)
        self.assertEqual(pairs[0].key, "file:movie:home video.mkv")
        self.assertEqual(stats.matched_by_filename, 1)

    def test_fallback_needs_a_library_mapping(self) -> None:
        kodi = make_item(KODI, item_id="7", keys=(), path="nfs://host/x/A.mkv")
        jellyfin = make_item(JELLYFIN, item_id="jf-7", keys=(), path="/mnt/x/A.mkv")
        pairs, stats = build_pairs([kodi], [jellyfin])
        self.assertEqual(pairs, [])
        self.assertEqual(stats.matched_by_filename, 0)

    def test_fallback_can_be_disabled(self) -> None:
        kodi = make_item(
            KODI, item_id="7", keys=(),
            path="nfs://192.168.234.11/Media/Movies/A (2020)/A.mkv",
        )
        jellyfin = make_item(
            JELLYFIN, item_id="jf-7", keys=(), path="/media/QNAP/Movies/A (2020)/A.mkv"
        )
        pairs, _stats = build_pairs(
            [kodi], [jellyfin], mappings=MAPPINGS, filename_fallback=False
        )
        self.assertEqual(pairs, [])

    def test_duplicate_names_are_not_force_matched(self) -> None:
        kodi = make_item(
            KODI, item_id="7", keys=(),
            path="nfs://192.168.234.11/Media/Movies/Different Folder/A.mkv",
        )
        jellyfin_a = make_item(
            JELLYFIN, item_id="jf-a", keys=(), path="/media/QNAP/Movies/A (2020)/A.mkv"
        )
        jellyfin_b = make_item(
            JELLYFIN, item_id="jf-b", keys=(), path="/media/QNAP/Movies/B (2021)/A.mkv"
        )
        pairs, _stats = build_pairs([kodi], [jellyfin_a, jellyfin_b], mappings=MAPPINGS)
        self.assertEqual(pairs, [])

    def test_provider_id_match_wins_over_file_name(self) -> None:
        kodi = make_item(
            KODI, item_id="9", keys=("tmdb:movie:603",),
            path="nfs://192.168.234.11/Media/Movies/Something Else.mkv",
        )
        jellyfin = make_item(
            JELLYFIN, item_id="jf-603", keys=("tmdb:movie:603",),
            path="/media/QNAP/Movies/The Matrix (1999)/The Matrix.mkv",
        )
        pairs, stats = build_pairs([kodi], [jellyfin], mappings=MAPPINGS)
        self.assertEqual(pairs[0].key, "tmdb:movie:603")
        self.assertEqual(stats.matched_by_filename, 0)


if __name__ == "__main__":
    unittest.main()
