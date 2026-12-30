"""End-to-end tests of SyncService using fake Kodi/Jellyfin clients."""
from __future__ import annotations

import unittest

from src.config import Config
from src.kodi_client import KodiUnavailable
from src.main import SyncService
from src.state_store import StateStore
from src.timeutil import TICKS_PER_SECOND


def make_config(**overrides) -> Config:
    defaults = dict(
        kodi_url="http://kodi.local:8080",
        jellyfin_url="http://jellyfin.local:8096",
        jellyfin_api_key="token",
        jellyfin_user="matt",
        timezone="Pacific/Auckland",
        state_db_path=":memory:",
    )
    defaults.update(overrides)
    return Config(**defaults)


class FakeKodi:
    def __init__(
        self, movies=(), tvshows=(), episodes=(), active=(), error=None, sources=()
    ):
        self.movies = list(movies)
        self.tvshows = list(tvshows)
        self.episodes = list(episodes)
        self.active = list(active)
        self.error = error
        self.sources = list(sources)
        self.writes: list[tuple] = []

    def _guard(self):
        if self.error is not None:
            raise self.error

    def get_movies(self):
        self._guard()
        return list(self.movies)

    def get_tvshows(self):
        self._guard()
        return list(self.tvshows)

    def get_episodes(self):
        self._guard()
        return list(self.episodes)

    def get_active_playback(self):
        self._guard()
        return list(self.active)

    def get_sources(self, media="video"):
        self._guard()
        return list(self.sources)

    def get_songs(self):
        self._guard()
        return []

    def set_movie_details(self, movieid, *, playcount, lastplayed=None, resume=None):
        self.writes.append(("movie", movieid, playcount, lastplayed, resume))

    def set_episode_details(self, episodeid, *, playcount, lastplayed=None, resume=None):
        self.writes.append(("episode", episodeid, playcount, lastplayed, resume))


class FakeJellyfin:
    def __init__(
        self, movies=(), episodes=(), series=(), active=(), users=None, folders=()
    ):
        self.movies = list(movies)
        self.episodes = list(episodes)
        self.series = list(series)
        self.folders = list(folders)
        self.active = set(active)
        self.users = users or [{"Name": "matt", "Id": "user-1"}]
        self.writes: list[tuple] = []

    def get_user_id(self, username):
        for user in self.users:
            if user["Name"].casefold() == username.casefold():
                return user["Id"]
        raise AssertionError(f"unknown user {username}")

    def get_movies(self, user_id):
        return list(self.movies)

    def get_episodes(self, user_id):
        return list(self.episodes)

    def get_series(self, user_id):
        return list(self.series)

    def get_active_item_ids(self):
        return set(self.active)

    def get_library_folders(self):
        return list(self.folders)

    def get_audio(self, user_id):
        return []

    def mark_played(self, user_id, item_id, date_played=None):
        self.writes.append(("mark_played", item_id, date_played))

    def mark_unplayed(self, user_id, item_id):
        self.writes.append(("mark_unplayed", item_id))

    def update_user_data(self, user_id, item_id, *, played, position_ticks):
        self.writes.append(("user_data", item_id, played, position_ticks))


def kodi_movie(movieid=42, playcount=0, lastplayed="", position=0.0, tmdb="603", file=""):
    return {
        "movieid": movieid,
        "title": "The Matrix",
        "playcount": playcount,
        "lastplayed": lastplayed,
        "resume": {"position": position, "total": 7200.0},
        "uniqueid": {"tmdb": tmdb},
        "runtime": 120,
        "file": file,
    }


def jellyfin_movie(
    item_id="jf-603",
    played=False,
    position_ticks=0,
    last_played=None,
    tmdb="603",
    path="",
):
    return {
        "Id": item_id,
        "Name": "The Matrix",
        "ProviderIds": {"Tmdb": tmdb},
        "RunTimeTicks": 7200 * TICKS_PER_SECOND,
        "Path": path,
        "UserData": {
            "Played": played,
            "PlaybackPositionTicks": position_ticks,
            "LastPlayedDate": last_played,
        },
    }


class SyncServiceTests(unittest.TestCase):
    def build(self, *, kodi, jellyfin, **config_overrides):
        config = make_config(**config_overrides)
        store = StateStore(":memory:")
        self.addCleanup(store.close)
        return SyncService(config, kodi=kodi, jellyfin=jellyfin, store=store), store

    def test_kodi_offline_skips_cycle_without_touching_state(self) -> None:
        kodi = FakeKodi(error=KodiUnavailable("connection refused"))
        jellyfin = FakeJellyfin(movies=[jellyfin_movie()])
        service, store = self.build(kodi=kodi, jellyfin=jellyfin)

        stats = service.run_cycle()

        self.assertEqual(stats.matched, 0)
        self.assertEqual(stats.failures, 0)
        self.assertEqual(store.count(), 0)
        self.assertEqual(jellyfin.writes, [])

    def test_watched_in_kodi_is_pushed_to_jellyfin(self) -> None:
        kodi = FakeKodi(movies=[kodi_movie(playcount=1, lastplayed="2026-12-29 17:00:00")])
        jellyfin = FakeJellyfin(movies=[jellyfin_movie()])
        service, store = self.build(kodi=kodi, jellyfin=jellyfin)

        stats = service.run_cycle()

        self.assertEqual(stats.pushed_to_jellyfin, 1)
        self.assertEqual(stats.pushed_to_kodi, 0)
        self.assertEqual(
            jellyfin.writes,
            [
                ("mark_played", "jf-603", "2026-12-29T04:00:00Z"),
                ("user_data", "jf-603", True, 0),
            ],
        )
        state = store.get("tmdb:movie:603")
        assert state is not None
        self.assertTrue(state.played)
        self.assertEqual(state.position_sec, 0.0)

    def test_second_cycle_after_push_is_a_noop(self) -> None:
        kodi = FakeKodi(movies=[kodi_movie(playcount=1, lastplayed="2026-12-29 17:00:00")])
        jellyfin = FakeJellyfin(movies=[jellyfin_movie()])
        service, _store = self.build(kodi=kodi, jellyfin=jellyfin)

        service.run_cycle()
        jellyfin.writes.clear()
        # simulate the state Jellyfin now reports after the push
        jellyfin.movies = [
            jellyfin_movie(played=True, last_played="2026-12-29T04:00:00.0000000Z")
        ]
        stats = service.run_cycle()

        self.assertEqual(stats.unchanged, 1)
        self.assertEqual(stats.pushed_to_kodi, 0)
        self.assertEqual(stats.pushed_to_jellyfin, 0)
        self.assertEqual(jellyfin.writes, [])

    def test_jellyfin_progress_is_pushed_to_kodi(self) -> None:
        kodi = FakeKodi(movies=[kodi_movie(position=0.0)])
        jellyfin = FakeJellyfin(movies=[jellyfin_movie(position_ticks=600 * TICKS_PER_SECOND)])
        service, store = self.build(kodi=kodi, jellyfin=jellyfin)

        stats = service.run_cycle()

        self.assertEqual(stats.pushed_to_kodi, 1)
        self.assertEqual(
            kodi.writes,
            [("movie", 42, 0, None, {"position": 600, "total": 7200})],
        )
        state = store.get("tmdb:movie:603")
        assert state is not None
        self.assertEqual(state.position_sec, 600.0)

    def test_active_playback_is_never_overwritten(self) -> None:
        kodi = FakeKodi(
            movies=[kodi_movie(playcount=1, lastplayed="2026-12-29 17:00:00")],
        )
        jellyfin = FakeJellyfin(
            movies=[jellyfin_movie()], active={"jf-603"}
        )
        service, store = self.build(kodi=kodi, jellyfin=jellyfin)

        stats = service.run_cycle()

        self.assertEqual(stats.skipped_active, 1)
        self.assertEqual(kodi.writes, [])
        self.assertEqual(jellyfin.writes, [])
        self.assertEqual(store.count(), 0)

    def test_dry_run_never_writes_but_reports_intent(self) -> None:
        kodi = FakeKodi(movies=[kodi_movie(playcount=1, lastplayed="2026-12-29 17:00:00")])
        jellyfin = FakeJellyfin(movies=[jellyfin_movie()])
        service, store = self.build(kodi=kodi, jellyfin=jellyfin, dry_run=True)

        with self.assertLogs("kodi-jellyfin-sync", level="INFO") as captured:
            stats = service.run_cycle()

        self.assertEqual(stats.pushed_to_jellyfin, 1)
        self.assertEqual(kodi.writes, [])
        self.assertEqual(jellyfin.writes, [])
        self.assertEqual(store.count(), 0)
        self.assertTrue(any("[dry-run]" in line for line in captured.output))

    def test_enforce_library_mapping_skips_unmapped_items(self) -> None:
        from src.config import LibraryMapping

        kodi = FakeKodi(
            movies=[kodi_movie(playcount=1, lastplayed="2026-12-29 17:00:00", file="/other/movie.mkv")]
        )
        jellyfin = FakeJellyfin(movies=[jellyfin_movie(path="/mnt/movies/The Matrix.mkv")])
        service, _store = self.build(
            kodi=kodi,
            jellyfin=jellyfin,
            libraries=(
                LibraryMapping(
                    jellyfin_library="Movies",
                    jellyfin_path="/mnt/movies",
                    kodi_source="nfs://nas/movies",
                ),
            ),
            enforce_library_mapping=True,
        )

        with self.assertLogs("kodi-jellyfin-sync", level="WARNING") as captured:
            stats = service.run_cycle()

        self.assertEqual(stats.skipped_unmapped, 1)
        self.assertEqual(jellyfin.writes, [])
        self.assertTrue(any("looks wrong" in line for line in captured.output))


if __name__ == "__main__":
    unittest.main()
