"""Tests for provider-ID normalization and matching."""
from __future__ import annotations

import unittest

from src.matcher import (
    build_pairs,
    candidate_keys,
    episode_keys,
    movie_keys,
    normalize_provider_id,
    normalize_provider_ids,
)
from src.models import JELLYFIN, KODI, MEDIA_EPISODE
from tests.helpers import make_item, make_pair


class NormalizationTests(unittest.TestCase):
    def test_provider_id_formats(self) -> None:
        self.assertEqual(normalize_provider_id(" 01234 "), "1234")
        self.assertEqual(normalize_provider_id("tt1234567"), "tt1234567")
        self.assertEqual(normalize_provider_id("TT1234567"), "tt1234567")
        self.assertEqual(normalize_provider_id("tt-1234567"), "tt1234567")
        self.assertIsNone(normalize_provider_id(""))
        self.assertIsNone(normalize_provider_id("   "))
        self.assertIsNone(normalize_provider_id(None))

    def test_kodi_and_jellyfin_provider_maps_line_up(self) -> None:
        kodi = normalize_provider_ids({"tmdb": "603", "imdb": "tt0133093"})
        jellyfin = normalize_provider_ids(
            {"Tmdb": " 603 ", "Imdb": "TT0133093", "Tvdb": "", "AniDB": "1"}
        )
        self.assertEqual(kodi, {"tmdb": "603", "imdb": "tt0133093"})
        self.assertEqual(jellyfin, {"tmdb": "603", "imdb": "tt0133093", "anidb": "1"})
        self.assertEqual(movie_keys(kodi), ("tmdb:movie:603", "imdb:movie:tt0133093"))


class EpisodeKeyTests(unittest.TestCase):
    def test_episode_ids_take_priority_over_composite_keys(self) -> None:
        keys = episode_keys({"tvdb": "555", "tmdb": "777"}, {"tmdb": "1399", "tvdb": "121361"}, 1, 2)
        self.assertEqual(
            keys,
            (
                "tvdb:episode:555",
                "tmdb:episode:777",
                "tmdb:show:1399:S01E02",
                "tvdb:show:121361:S01E02",
            ),
        )

    def test_composite_keys_when_episode_has_no_ids(self) -> None:
        keys = episode_keys({}, {"tmdb": "1399"}, 12, 3)
        self.assertEqual(keys, ("tmdb:show:1399:S12E03",))

    def test_no_keys_without_ids_or_numbers(self) -> None:
        self.assertEqual(episode_keys({}, {"tmdb": "1399"}, None, 3), ())
        self.assertEqual(episode_keys({}, {}, 1, 1), ())

    def test_candidate_keys_deduplicates(self) -> None:
        pair = make_pair(key="tmdb:movie:603")
        keys = candidate_keys(pair)
        self.assertEqual(keys, ("tmdb:movie:603",))


class BuildPairsTests(unittest.TestCase):
    def test_matches_movie_on_tmdb(self) -> None:
        kodi = make_item(KODI, item_id="42", keys=movie_keys({"tmdb": "603"}))
        jellyfin = make_item(JELLYFIN, item_id="jf-603", keys=movie_keys({"tmdb": "603"}))
        pairs, stats = build_pairs([kodi], [jellyfin])
        self.assertEqual(len(pairs), 1)
        self.assertEqual(pairs[0].key, "tmdb:movie:603")
        self.assertEqual(stats.matched, 1)
        self.assertEqual(stats.unmatched_kodi, 0)
        self.assertEqual(stats.unmatched_jellyfin, 0)

    def test_falls_back_to_imdb_when_tmdb_differs(self) -> None:
        kodi = make_item(
            KODI, item_id="42", keys=movie_keys({"tmdb": "999", "imdb": "tt0133093"})
        )
        jellyfin = make_item(
            JELLYFIN,
            item_id="jf-603",
            keys=movie_keys({"tmdb": "603", "imdb": "tt0133093"}),
        )
        pairs, _ = build_pairs([kodi], [jellyfin])
        self.assertEqual(len(pairs), 1)
        self.assertEqual(pairs[0].key, "imdb:movie:tt0133093")

    def test_ambiguous_key_is_skipped_and_next_key_used(self) -> None:
        kodi = make_item(
            KODI, item_id="42", keys=movie_keys({"tmdb": "603", "imdb": "tt0133093"})
        )
        duplicate_a = make_item(
            JELLYFIN,
            item_id="jf-a",
            keys=movie_keys({"tmdb": "603", "imdb": "tt0133093"}),
        )
        duplicate_b = make_item(
            JELLYFIN, item_id="jf-b", keys=movie_keys({"tmdb": "603"})
        )
        # tmdb is ambiguous (two Jellyfin items), imdb uniquely identifies jf-a
        pairs, stats = build_pairs([kodi], [duplicate_a, duplicate_b])
        self.assertEqual(len(pairs), 1)
        self.assertEqual(pairs[0].jellyfin.item_id, "jf-a")
        self.assertEqual(pairs[0].key, "imdb:movie:tt0133093")
        self.assertEqual(stats.unmatched_jellyfin, 1)

    def test_no_match_when_every_key_is_ambiguous(self) -> None:
        kodi = make_item(KODI, item_id="42", keys=("tmdb:movie:603",))
        jellyfin_a = make_item(JELLYFIN, item_id="jf-a", keys=("tmdb:movie:603",))
        jellyfin_b = make_item(JELLYFIN, item_id="jf-b", keys=("tmdb:movie:603",))
        pairs, stats = build_pairs([kodi], [jellyfin_a, jellyfin_b])
        self.assertEqual(pairs, [])
        self.assertEqual(stats.unmatched_kodi, 1)

    def test_unmatched_items_are_counted(self) -> None:
        kodi_matched = make_item(KODI, item_id="42", keys=("tmdb:movie:603",))
        kodi_unmatched = make_item(KODI, item_id="43", keys=("tmdb:movie:999",))
        jellyfin = make_item(JELLYFIN, item_id="jf-603", keys=("tmdb:movie:603",))
        pairs, stats = build_pairs([kodi_matched, kodi_unmatched], [jellyfin])
        self.assertEqual(len(pairs), 1)
        self.assertEqual(stats.unmatched_kodi, 1)
        self.assertEqual(stats.unmatched_jellyfin, 0)

    def test_second_kodi_copy_is_a_duplicate_of_the_paired_item(self) -> None:
        kodi_a = make_item(KODI, item_id="42", keys=("tmdb:movie:603",))
        kodi_b = make_item(KODI, item_id="43", keys=("tmdb:movie:603",))
        jellyfin = make_item(JELLYFIN, item_id="jf-603", keys=("tmdb:movie:603",))
        pairs, stats = build_pairs([kodi_a, kodi_b], [jellyfin])
        self.assertEqual(len(pairs), 2)
        self.assertEqual(sum(1 for p in pairs if p.duplicate), 1)
        self.assertEqual({p.jellyfin.item_id for p in pairs}, {"jf-603"})
        self.assertEqual(stats.unmatched_kodi, 0)
        self.assertEqual(stats.matched_duplicates, 1)

    def test_episode_composite_match(self) -> None:
        kodi = make_item(
            KODI,
            item_id="77",
            media_type=MEDIA_EPISODE,
            keys=episode_keys({}, {"tmdb": "1399"}, 1, 1),
        )
        jellyfin = make_item(
            JELLYFIN,
            item_id="ep-1-1",
            media_type=MEDIA_EPISODE,
            keys=episode_keys({}, {"tmdb": "1399"}, 1, 1),
        )
        pairs, _ = build_pairs([kodi], [jellyfin])
        self.assertEqual(len(pairs), 1)
        self.assertEqual(pairs[0].key, "tmdb:show:1399:S01E01")


if __name__ == "__main__":
    unittest.main()
