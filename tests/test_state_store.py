"""Tests for the SQLite state store."""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from src.state_store import StateStore
from tests.helpers import utc


class StateStoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self.store = StateStore(":memory:")
        self.addCleanup(self.store.close)

    def test_record_and_get_round_trip(self) -> None:
        self.store.record(
            "tmdb:movie:603",
            media_type="movie",
            kodi_id="42",
            jellyfin_id="jf-603",
            played=True,
            position_sec=0.0,
            last_played=utc(2026, 12, 29, 4, 0),
        )
        state = self.store.get("tmdb:movie:603")
        self.assertIsNotNone(state)
        assert state is not None  # for type checkers
        self.assertTrue(state.played)
        self.assertEqual(state.position_sec, 0.0)
        self.assertEqual(state.last_played, utc(2026, 12, 29, 4, 0))
        self.assertIsNotNone(state.updated_at)

    def test_record_upserts_existing_key(self) -> None:
        kwargs = dict(
            media_type="movie",
            kodi_id="42",
            jellyfin_id="jf-603",
            last_played=None,
        )
        self.store.record("k", played=False, position_sec=0.0, **kwargs)
        self.store.record("k", played=False, position_sec=120.0, **kwargs)
        state = self.store.get("k")
        assert state is not None
        self.assertEqual(state.position_sec, 120.0)
        self.assertEqual(self.store.count(), 1)

    def test_find_returns_first_matching_alias(self) -> None:
        self.store.record(
            "imdb:movie:tt0133093",
            media_type="movie",
            kodi_id="42",
            jellyfin_id="jf-603",
            played=True,
            position_sec=0.0,
            last_played=None,
        )
        found = self.store.find(("tmdb:movie:603", "imdb:movie:tt0133093"))
        self.assertIsNotNone(found)
        assert found is not None
        self.assertEqual(found[0], "imdb:movie:tt0133093")
        self.assertIsNone(self.store.find(("tmdb:movie:999",)))

    def test_migrate_from_removes_old_key(self) -> None:
        self.store.record(
            "imdb:movie:tt0133093",
            media_type="movie",
            kodi_id="42",
            jellyfin_id="jf-603",
            played=True,
            position_sec=0.0,
            last_played=None,
        )
        self.store.record(
            "tmdb:movie:603",
            media_type="movie",
            kodi_id="42",
            jellyfin_id="jf-603",
            played=True,
            position_sec=0.0,
            last_played=None,
            migrate_from="imdb:movie:tt0133093",
        )
        self.assertIsNone(self.store.get("imdb:movie:tt0133093"))
        self.assertIsNotNone(self.store.get("tmdb:movie:603"))
        self.assertEqual(self.store.count(), 1)

    def test_file_backed_store_creates_parent_directory(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "nested" / "sync_state.db"
            with StateStore(db_path) as store:
                store.record(
                    "k",
                    media_type="movie",
                    kodi_id="1",
                    jellyfin_id="jf",
                    played=False,
                    position_sec=0.0,
                    last_played=None,
                )
                self.assertEqual(store.count(), 1)
            self.assertTrue(db_path.is_file())


if __name__ == "__main__":
    unittest.main()
