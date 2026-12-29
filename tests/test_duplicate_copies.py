"""Tests for extra Kodi copies sharing a Jellyfin item (fan-out)."""
from __future__ import annotations

import unittest

from src.matcher import build_pairs, candidate_keys
from src.models import JELLYFIN, KODI, LibraryMapping
from src.state_store import decide
from tests.helpers import make_item, utc

MAPPINGS = (
    LibraryMapping(
        "Movies", "/media/Multimedia/Videos/Downloaded Movies",
        "nfs://192.168.234.10/Multimedia/Videos/Downloaded Movies",
    ),
    LibraryMapping(
        "Movies", "/media/QNAP/Movies", "nfs://192.168.234.11/Media/Movies"
    ),
)

JELLYFIN_MOVIE = make_item(
    JELLYFIN, item_id="jf-603", keys=("tmdb:movie:603",), played=True,
    last_played=utc(2026, 12, 29, 4, 0),
    path="/media/QNAP/Movies/The Matrix (1999)/The Matrix.mkv",
)
KODI_PRIMARY = make_item(
    KODI, item_id="41", keys=("tmdb:movie:603",), played=True,
    path="nfs://192.168.234.11/Media/Movies/The Matrix (1999)/The Matrix.mkv",
)
KODI_COPY = make_item(
    KODI, item_id="42", keys=("tmdb:movie:603",), played=False,
    path="nfs://192.168.234.10/Multimedia/Videos/Downloaded Movies/The Matrix (1999)/The Matrix (1999).mkv",
)


class DuplicateCopyTests(unittest.TestCase):
    def test_extra_kodi_copy_shares_the_jellyfin_item(self) -> None:
        pairs, stats = build_pairs(
            [KODI_PRIMARY, KODI_COPY], [JELLYFIN_MOVIE], mappings=MAPPINGS
        )
        self.assertEqual(len(pairs), 2)
        primary = next(p for p in pairs if not p.duplicate)
        duplicate = next(p for p in pairs if p.duplicate)
        self.assertEqual(primary.kodi.item_id, "41")
        self.assertEqual(duplicate.kodi.item_id, "42")
        self.assertEqual(duplicate.jellyfin.item_id, "jf-603")
        self.assertEqual(duplicate.key, "tmdb:movie:603#kodi:movie:42")
        self.assertEqual(stats.matched_duplicates, 1)
        self.assertEqual(stats.unmatched_kodi, 0)
        self.assertEqual(stats.unmatched_jellyfin, 0)

    def test_duplicate_pair_has_its_own_state_key(self) -> None:
        pairs, _stats = build_pairs(
            [KODI_PRIMARY, KODI_COPY], [JELLYFIN_MOVIE], mappings=MAPPINGS
        )
        duplicate = next(p for p in pairs if p.duplicate)
        self.assertEqual(candidate_keys(duplicate), (duplicate.key,))
        primary = next(p for p in pairs if not p.duplicate)
        self.assertIn("tmdb:movie:603", candidate_keys(primary))

    def test_watched_in_jellyfin_is_pushed_to_the_copy(self) -> None:
        pairs, _stats = build_pairs(
            [KODI_PRIMARY, KODI_COPY], [JELLYFIN_MOVIE], mappings=MAPPINGS
        )
        duplicate = next(p for p in pairs if p.duplicate)
        decision = decide(duplicate, None)
        self.assertEqual(decision.targets, (KODI,))
        self.assertTrue(decision.played)
        self.assertEqual(decision.position_sec, 0.0)

    def test_duplicates_can_be_disabled(self) -> None:
        pairs, stats = build_pairs(
            [KODI_PRIMARY, KODI_COPY], [JELLYFIN_MOVIE], mappings=MAPPINGS,
            duplicate_copies=False,
        )
        self.assertEqual(len(pairs), 1)
        self.assertEqual(stats.matched_duplicates, 0)
        self.assertEqual(stats.unmatched_kodi, 1)

    def test_stacked_multi_part_copy_is_attached(self) -> None:
        stacked = make_item(
            KODI, item_id="44", keys=("tmdb:movie:603",),
            path=(
                "stack://nfs://192.168.234.11/Media/Movies/The Matrix (1999)/Disc1.mkv , "
                "nfs://192.168.234.11/Media/Movies/The Matrix (1999)/Disc2.mkv"
            ),
        )
        pairs, stats = build_pairs(
            [KODI_PRIMARY, stacked], [JELLYFIN_MOVIE], mappings=MAPPINGS
        )
        self.assertEqual(sum(1 for p in pairs if p.duplicate), 1)
        self.assertEqual(stats.matched_duplicates, 1)

    def test_copy_outside_the_mapped_sources_is_not_attached(self) -> None:
        stray = make_item(
            KODI, item_id="43", keys=("tmdb:movie:603",),
            path="/media/usb/The Matrix.mkv",
        )
        pairs, stats = build_pairs(
            [KODI_PRIMARY, stray], [JELLYFIN_MOVIE], mappings=MAPPINGS
        )
        self.assertEqual(len(pairs), 1)
        self.assertEqual(stats.matched_duplicates, 0)
        self.assertEqual(stats.unmatched_kodi, 1)

    def test_sole_kodi_copy_becomes_the_primary_pair(self) -> None:
        other = make_item(
            KODI, item_id="41", keys=("tmdb:movie:999",),
            path="nfs://192.168.234.11/Media/Movies/Other (2001)/Other.mkv",
        )
        pairs, stats = build_pairs([other, KODI_COPY], [JELLYFIN_MOVIE], mappings=MAPPINGS)
        self.assertEqual(len(pairs), 1)
        self.assertFalse(pairs[0].duplicate)
        self.assertEqual(stats.matched_duplicates, 0)


if __name__ == "__main__":
    unittest.main()
