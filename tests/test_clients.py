"""Tests for the raw API payload -> MediaItem conversions."""
from __future__ import annotations

import unittest
from zoneinfo import ZoneInfo

from src import jellyfin_client, kodi_client
from src.models import JELLYFIN, KODI
from tests.helpers import utc

AUCKLAND = ZoneInfo("Pacific/Auckland")


class KodiConversionTests(unittest.TestCase):
    def test_movie_payload(self) -> None:
        raw = {
            "movieid": 42,
            "title": "The Matrix",
            "playcount": 1,
            "lastplayed": "2026-12-29 17:00:00",
            "resume": {"position": 0.0, "total": 0.0},
            "uniqueid": {"tmdb": "603", "imdb": "tt0133093"},
            "runtime": 136,
            "file": "nfs://nas/movies/The Matrix (1999)/The Matrix.mkv",
        }
        item = kodi_client.movie_from_raw(raw, AUCKLAND)

        self.assertEqual(item.source, KODI)
        self.assertEqual(item.item_id, "42")
        self.assertEqual(item.keys, ("tmdb:movie:603", "imdb:movie:tt0133093"))
        self.assertTrue(item.played)
        self.assertEqual(item.last_played, utc(2026, 12, 29, 4, 0))
        self.assertEqual(item.total_sec, 136 * 60.0)
        self.assertTrue(item.path.startswith("nfs://"))

    def test_movie_in_progress_uses_resume_position(self) -> None:
        raw = {
            "movieid": 43,
            "title": "Inception",
            "playcount": 0,
            "lastplayed": "",
            "resume": {"position": 1800.5, "total": 8880.0},
            "uniqueid": {"tmdb": "27205"},
        }
        item = kodi_client.movie_from_raw(raw, AUCKLAND)
        self.assertFalse(item.played)
        self.assertAlmostEqual(item.position_sec, 1800.5)
        self.assertIsNone(item.last_played)

    def test_episode_payload_uses_show_provider_ids_for_composite_key(self) -> None:
        shows = [{"tvshowid": 7, "uniqueid": {"tmdb": "1399", "tvdb": "121361"}}]
        series_map = kodi_client.series_provider_map(shows)
        raw = {
            "episodeid": 501,
            "title": "Winter Is Coming",
            "playcount": 0,
            "lastplayed": "",
            "resume": {"position": 0.0, "total": 0.0},
            "uniqueid": {},
            "tvshowid": 7,
            "showtitle": "Game of Thrones",
            "season": 1,
            "episode": 1,
            "runtime": 62,
            "file": "nfs://nas/tv/Game of Thrones/S01E01.mkv",
        }
        item = kodi_client.episode_from_raw(raw, series_map["7"], AUCKLAND)

        self.assertEqual(item.media_type, "episode")
        self.assertEqual(item.item_id, "501")
        self.assertEqual(
            item.keys, ("tmdb:show:1399:S01E01", "tvdb:show:121361:S01E01")
        )
        self.assertEqual(item.display, "Game of Thrones S01E01: Winter Is Coming")


class JellyfinConversionTests(unittest.TestCase):
    def test_movie_payload(self) -> None:
        raw = {
            "Id": "b1f3a1e0",
            "Name": "The Matrix",
            "Type": "Movie",
            "ProviderIds": {"Tmdb": "603", "Imdb": "tt0133093"},
            "RunTimeTicks": 81_600_000_000,
            "Path": "/mnt/media/movies/The Matrix.mkv",
            "UserData": {
                "Played": False,
                "PlaybackPositionTicks": 18_450_000_000,
                "LastPlayedDate": "2026-12-29T04:00:00.0000000Z",
            },
        }
        item = jellyfin_client.movie_from_raw(raw)

        self.assertEqual(item.source, JELLYFIN)
        self.assertEqual(item.item_id, "b1f3a1e0")
        self.assertEqual(item.keys, ("tmdb:movie:603", "imdb:movie:tt0133093"))
        self.assertFalse(item.played)
        self.assertAlmostEqual(item.position_sec, 1845.0)
        self.assertAlmostEqual(item.total_sec, 8160.0)
        self.assertEqual(item.last_played, utc(2026, 12, 29, 4, 0))

    def test_episode_payload(self) -> None:
        series_map = jellyfin_client.series_provider_map(
            [{"Id": "series-1", "ProviderIds": {"Tmdb": "1399", "Tvdb": "121361"}}]
        )
        raw = {
            "Id": "ep-1",
            "Name": "Winter Is Coming",
            "Type": "Episode",
            "SeriesId": "series-1",
            "SeriesName": "Game of Thrones",
            "ParentIndexNumber": 1,
            "IndexNumber": 1,
            "ProviderIds": {"Tvdb": "3254641"},
            "RunTimeTicks": 37_200_000_000,
            "UserData": {"Played": True, "PlaybackPositionTicks": 0},
        }
        item = jellyfin_client.episode_from_raw(raw, series_map["series-1"])

        self.assertEqual(
            item.keys,
            (
                "tvdb:episode:3254641",
                "tmdb:show:1399:S01E01",
                "tvdb:show:121361:S01E01",
            ),
        )
        self.assertTrue(item.played)
        self.assertEqual(item.season, 1)
        self.assertEqual(item.episode, 1)
        self.assertEqual(item.show_title, "Game of Thrones")


if __name__ == "__main__":
    unittest.main()
