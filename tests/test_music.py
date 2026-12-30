"""Tests for the music (song play state) sync."""
from __future__ import annotations

import logging
import tempfile
import unittest
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path

from src.config import Config, load_config
from src.jellyfin_client import JellyfinError
from src.kodi_client import KodiError
from src.music import (
    MusicStateStore,
    MusicSyncer,
    TrackBaseline,
    TrackPair,
    build_track_pairs,
    decide_track,
    music_state_path,
    normalize_music_text,
    track_from_jellyfin_raw,
    track_from_kodi_raw,
    track_keys,
)
from src.main import SyncService, active_kodi_identifiers
from src.matcher import normalize_provider_ids
from src.models import JELLYFIN, KODI
from src.state_store import StateStore
from src.timeutil import format_kodi_datetime
from tests.test_sync_service import (
    FakeJellyfin,
    FakeKodi,
    jellyfin_movie as service_jellyfin_movie,
    kodi_movie as service_kodi_movie,
    make_config as make_service_config,
)

TZ = timezone.utc


def kodi_song(
    songid: int,
    *,
    artist: str = "Boards of Canada",
    album: str = "Music Has the Right to Children",
    title: str = "Roygbiv",
    playcount: int = 0,
    lastplayed: str = "",
    file: str = "",
) -> dict:
    return {
        "songid": songid,
        "title": title,
        "artist": [artist],
        "albumartist": [artist],
        "album": album,
        "track": 3,
        "duration": 160,
        "playcount": playcount,
        "lastplayed": lastplayed,
        "file": file or f"nfs://192.168.234.10/Multimedia/Music/{album}/{title}.flac",
    }


def jellyfin_song(
    item_id: str,
    *,
    artist: str = "Boards of Canada",
    album: str = "Music Has the Right to Children",
    title: str = "Roygbiv",
    played: bool = False,
    played_at: str | None = None,
    path: str = "",
) -> dict:
    user_data: dict = {"Played": played, "PlayCount": 1 if played else 0}
    if played_at:
        user_data["LastPlayedDate"] = played_at
    return {
        "Id": item_id,
        "Name": title,
        "AlbumArtist": artist,
        "Artists": [artist],
        "Album": album,
        "IndexNumber": 3,
        "RunTimeTicks": 1600000000,
        "Path": path or f"/media/QNAP/Music/{album}/{title}.flac",
        "UserData": user_data,
    }


class NormalisationTests(unittest.TestCase):
    def test_feature_tags_and_punctuation_are_ignored(self) -> None:
        self.assertEqual(
            normalize_music_text("Roygbiv (feat. Somebody) [Remastered]"),
            normalize_music_text("roygbiv"),
        )

    def test_accents_match_plain_text(self) -> None:
        self.assertEqual(normalize_music_text("Björk"), normalize_music_text("bjork"))

    def test_metadata_and_file_keys(self) -> None:
        keys = track_keys(
            artist=["Boards of Canada"],
            album="Music Has the Right to Children",
            title="Roygbiv",
            path="/media/QNAP/Music/BoC/Roygbiv.flac",
        )
        self.assertEqual(keys[0], "song:boards of canada|music has the right to children|roygbiv")
        self.assertEqual(keys[1], "file:roygbiv.flac")

    def test_nameless_track_falls_back_to_its_id(self) -> None:
        keys = track_keys(artist="", album="", title="", path="", item_id="7")
        self.assertEqual(keys, ("ref:7",))


class RawConversionTests(unittest.TestCase):
    def test_kodi_song_becomes_a_played_track(self) -> None:
        item = track_from_kodi_raw(
            kodi_song(5, playcount=2, lastplayed="2024-05-01 20:15:00"), TZ
        )
        self.assertEqual((item.source, item.item_id, item.media_type), (KODI, "5", "song"))
        self.assertTrue(item.played)
        self.assertEqual(item.last_played, datetime(2024, 5, 1, 20, 15, tzinfo=TZ))
        self.assertEqual(item.total_sec, 160.0)
        self.assertEqual(item.keys[0], "song:boards of canada|music has the right to children|roygbiv")

    def test_jellyfin_song_uses_play_count_and_user_data(self) -> None:
        raw = jellyfin_song("abc", played=True, played_at="2024-05-02T06:00:00Z")
        item = track_from_jellyfin_raw(raw)
        self.assertEqual((item.source, item.item_id), (JELLYFIN, "abc"))
        self.assertTrue(item.played)
        self.assertEqual(item.last_played, datetime(2024, 5, 2, 6, 0, tzinfo=TZ))

    def test_jellyfin_song_without_user_data_is_unplayed(self) -> None:
        raw = jellyfin_song("abc")
        raw.pop("UserData")
        self.assertFalse(track_from_jellyfin_raw(raw).played)

    def test_jellyfin_falls_back_to_the_artists_list(self) -> None:
        raw = jellyfin_song("abc")
        raw.pop("AlbumArtist")
        item = track_from_jellyfin_raw(raw)
        self.assertEqual(item.keys[0], "song:boards of canada|music has the right to children|roygbiv")



class PairingTests(unittest.TestCase):
    def test_songs_pair_on_metadata_even_between_different_roots(self) -> None:
        pairs, stats = build_track_pairs(
            [track_from_kodi_raw(kodi_song(1), TZ)],
            [track_from_jellyfin_raw(jellyfin_song("a"))],
        )
        self.assertEqual(stats.matched, 1)
        self.assertEqual(stats.matched_by_filename, 0)
        self.assertEqual(pairs[0].key, "song:boards of canada|music has the right to children|roygbiv")

    def test_differing_tags_fall_back_to_the_file_name(self) -> None:
        kodi = kodi_song(1, album="Music Has the Right to Children (Deluxe)")
        pairs, stats = build_track_pairs(
            [track_from_kodi_raw(kodi, TZ)],
            [track_from_jellyfin_raw(jellyfin_song("a"))],
        )
        self.assertEqual(stats.matched, 1)
        self.assertEqual(stats.matched_by_filename, 1)
        self.assertEqual(pairs[0].key, "file:roygbiv.flac")

    def test_two_copies_of_a_track_pair_in_a_stable_order(self) -> None:
        kodi_rows = [
            kodi_song(1, file="/music/BoC/Roygbiv.flac"),
            kodi_song(2, file="/music/BoC/Roygbiv.mp3"),
        ]
        jellyfin_rows = [
            jellyfin_song("b", path="/media/Music/BoC/Roygbiv.mp3"),
            jellyfin_song("a", path="/media/Music/BoC/Roygbiv.flac"),
        ]
        pairs, stats = build_track_pairs(
            [track_from_kodi_raw(row, TZ) for row in kodi_rows],
            [track_from_jellyfin_raw(row) for row in jellyfin_rows],
        )
        self.assertEqual(stats.matched, 2)
        self.assertEqual(
            [(pair.kodi.item_id, pair.jellyfin.item_id) for pair in pairs],
            [("1", "a"), ("2", "b")],
        )
        self.assertTrue(pairs[1].key.endswith("#2"))
        self.assertNotEqual(pairs[0].key, pairs[1].key)

    def test_leftovers_are_counted_per_side(self) -> None:
        pairs, stats = build_track_pairs(
            [
                track_from_kodi_raw(kodi_song(1), TZ),
                track_from_kodi_raw(kodi_song(2, title="Olson", file="/music/olson.flac"), TZ),
            ],
            [
                track_from_jellyfin_raw(jellyfin_song("a")),
                track_from_jellyfin_raw(
                    jellyfin_song("b", artist="Autechre", title="Amber", path="/media/amber.flac")
                ),
            ],
        )
        self.assertEqual(len(pairs), 1)
        self.assertEqual((stats.unmatched_kodi, stats.unmatched_jellyfin), (1, 1))



class DecisionTests(unittest.TestCase):
    def pair(
        self,
        *,
        kodi_played: bool,
        jellyfin_played: bool,
        kodi_time: datetime | None = None,
        jellyfin_time: datetime | None = None,
    ) -> TrackPair:
        kodi_item = track_from_kodi_raw(
            kodi_song(1, playcount=1 if kodi_played else 0), TZ
        )
        jellyfin_item = track_from_jellyfin_raw(
            jellyfin_song("a", played=jellyfin_played)
        )
        kodi_item = replace(kodi_item, last_played=kodi_time)
        jellyfin_item = replace(jellyfin_item, last_played=jellyfin_time)
        return TrackPair(key="song:x", kodi=kodi_item, jellyfin=jellyfin_item)

    def test_agreeing_sides_need_no_push(self) -> None:
        decision = decide_track(self.pair(kodi_played=True, jellyfin_played=True), None)
        self.assertIsNone(decision.target)
        self.assertTrue(decision.played)

    def test_first_sync_merges_a_play_in_either_direction(self) -> None:
        played_in_kodi = self.pair(
            kodi_played=True,
            jellyfin_played=False,
            kodi_time=datetime(2024, 5, 1, tzinfo=TZ),
        )
        decision = decide_track(played_in_kodi, None)
        self.assertEqual((decision.target, decision.played), (JELLYFIN, True))

        played_in_jellyfin = self.pair(
            kodi_played=False,
            jellyfin_played=True,
            jellyfin_time=datetime(2024, 5, 1, tzinfo=TZ),
        )
        decision = decide_track(played_in_jellyfin, None)
        self.assertEqual((decision.target, decision.played), (KODI, True))

    def test_a_kodi_play_is_pushed_to_jellyfin(self) -> None:
        pair = self.pair(kodi_played=True, jellyfin_played=False)
        decision = decide_track(pair, TrackBaseline(played=False))
        self.assertEqual((decision.target, decision.played), (JELLYFIN, True))

    def test_a_jellyfin_play_is_pushed_to_kodi(self) -> None:
        pair = self.pair(kodi_played=False, jellyfin_played=True)
        decision = decide_track(pair, TrackBaseline(played=False))
        self.assertEqual((decision.target, decision.played), (KODI, True))

    def test_an_unplay_is_pushed_in_both_directions(self) -> None:
        from_kodi = decide_track(
            self.pair(kodi_played=False, jellyfin_played=True),
            TrackBaseline(played=True),
        )
        self.assertEqual((from_kodi.target, from_kodi.played), (JELLYFIN, False))
        from_jellyfin = decide_track(
            self.pair(kodi_played=True, jellyfin_played=False),
            TrackBaseline(played=True),
        )
        self.assertEqual((from_jellyfin.target, from_jellyfin.played), (KODI, False))

    def test_a_track_played_on_both_sides_keeps_the_newest_timestamp(self) -> None:
        pair = self.pair(
            kodi_played=True,
            jellyfin_played=True,
            kodi_time=datetime(2023, 1, 1, tzinfo=TZ),
            jellyfin_time=datetime(2024, 5, 1, tzinfo=TZ),
        )
        decision = decide_track(pair, None)
        self.assertIsNone(decision.target)
        self.assertEqual(decision.last_played, datetime(2024, 5, 1, tzinfo=TZ))



class MusicStateStoreTests(unittest.TestCase):
    def test_baseline_round_trip_and_upsert(self) -> None:
        store = MusicStateStore(":memory:")
        self.assertIsNone(store.get("song:x"))
        played_at = datetime(2024, 5, 1, 20, 15, tzinfo=TZ)
        store.record(
            "song:x", kodi_id="1", jellyfin_id="a", played=True, last_played=played_at
        )
        baseline = store.get("song:x")
        self.assertTrue(baseline.played)
        self.assertEqual(baseline.last_played, played_at)

        store.record(
            "song:x", kodi_id="1", jellyfin_id="a", played=False, last_played=None
        )
        self.assertFalse(store.get("song:x").played)
        self.assertEqual(store.count(), 1)

    def test_music_state_sits_next_to_the_video_state(self) -> None:
        self.assertEqual(
            music_state_path("/data/sync_state.db"), Path("/data/music_state.db")
        )


class FakeKodiSongs:
    def __init__(self, songs: list[dict]) -> None:
        self.songs = songs
        self.updates: list[dict] = []
        self.fail_ids: set[int] = set()

    def get_songs(self) -> list[dict]:
        return list(self.songs)

    def set_song_details(
        self, songid: int, *, playcount: int, lastplayed: str | None = None
    ) -> None:
        if int(songid) in self.fail_ids:
            raise KodiError("kodi refused the update")
        self.updates.append(
            {"songid": songid, "playcount": playcount, "lastplayed": lastplayed}
        )
        for song in self.songs:
            if int(song["songid"]) == int(songid):
                song["playcount"] = playcount
                song["lastplayed"] = lastplayed or ""


class FakeJellyfinAudio:
    def __init__(self, items: list[dict]) -> None:
        self.items = items
        self.played: list[tuple[str, str | None]] = []
        self.unplayed: list[str] = []
        self.fail_ids: set[str] = set()

    def get_audio(self, user_id: str) -> list[dict]:
        self.user_id = user_id
        return list(self.items)

    def mark_played(
        self, user_id: str, item_id: str, date_played: str | None = None
    ) -> None:
        if item_id in self.fail_ids:
            raise JellyfinError("boom")
        self.played.append((item_id, date_played))
        self._set_user_data(item_id, played=True, played_at=date_played)

    def mark_unplayed(self, user_id: str, item_id: str) -> None:
        self.unplayed.append(item_id)
        self._set_user_data(item_id, played=False)

    def _set_user_data(
        self, item_id: str, *, played: bool, played_at: str | None = None
    ) -> None:
        for item in self.items:
            if item["Id"] != item_id:
                continue
            user_data: dict = {"Played": played, "PlayCount": 1 if played else 0}
            if played and played_at:
                user_data["LastPlayedDate"] = played_at
            item["UserData"] = user_data



class MusicSyncerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def make_syncer(self, kodi_songs: list[dict], jellyfin_items: list[dict], **overrides):
        cfg = Config(
            kodi_url="http://kodi:8080/jsonrpc",
            jellyfin_url="http://jellyfin:8096",
            jellyfin_api_key="key",
            jellyfin_user="matt",
            state_db_path=str(Path(self.tmp.name) / "sync_state.db"),
            timezone="UTC",
            sync_music=True,
            **overrides,
        )
        kodi = FakeKodiSongs(kodi_songs)
        jellyfin = FakeJellyfinAudio(jellyfin_items)
        syncer = MusicSyncer(cfg, kodi, jellyfin, logger=logging.getLogger("test-music"))
        self.addCleanup(syncer.close)
        return syncer, kodi, jellyfin

    def test_a_kodi_play_is_marked_played_in_jellyfin_once(self) -> None:
        syncer, kodi, jellyfin = self.make_syncer(
            [kodi_song(1, playcount=1, lastplayed="2024-05-01 20:15:00")],
            [jellyfin_song("a")],
        )
        stats = syncer.sync("matt")
        self.assertEqual((stats.matched, stats.pushed_to_jellyfin, stats.pushed_to_kodi), (1, 1, 0))
        self.assertEqual(jellyfin.played, [("a", "2024-05-01T20:15:00Z")])
        self.assertEqual(kodi.updates, [])

        again = syncer.sync("matt")
        self.assertEqual((again.pushed_to_jellyfin, again.pushed_to_kodi), (0, 0))
        self.assertEqual(again.unchanged, 1)
        self.assertEqual(len(jellyfin.played), 1)

    def test_a_jellyfin_play_marks_the_song_played_in_kodi(self) -> None:
        syncer, kodi, jellyfin = self.make_syncer(
            [kodi_song(1)],
            [jellyfin_song("a", played=True, played_at="2024-05-02T06:00:00Z")],
        )
        stats = syncer.sync("matt")
        self.assertEqual(stats.pushed_to_kodi, 1)
        self.assertEqual(
            kodi.updates,
            [
                {
                    "songid": 1,
                    "playcount": 1,
                    "lastplayed": format_kodi_datetime(
                        datetime(2024, 5, 2, 6, 0, tzinfo=TZ), timezone.utc
                    ),
                }
            ],
        )
        self.assertEqual(jellyfin.played, [])

    def test_dry_run_writes_nothing(self) -> None:
        syncer, kodi, jellyfin = self.make_syncer(
            [kodi_song(1, playcount=1, lastplayed="2024-05-01 20:15:00")],
            [jellyfin_song("a")],
            dry_run=True,
        )
        stats = syncer.sync("matt")
        self.assertEqual((kodi.updates, jellyfin.played), ([], []))
        self.assertEqual((stats.pushed_to_jellyfin, stats.unchanged), (0, 0))



    def test_an_actively_playing_song_is_left_alone_until_it_stops(self) -> None:
        syncer, kodi, jellyfin = self.make_syncer(
            [kodi_song(1)],
            [jellyfin_song("a", played=True, played_at="2024-05-02T06:00:00Z")],
        )
        first = syncer.sync("matt", active_kodi_song_ids={"1"})
        self.assertEqual((first.skipped_active, first.pushed_to_kodi), (1, 0))
        self.assertEqual(kodi.updates, [])

        second = syncer.sync("matt")
        self.assertEqual(second.pushed_to_kodi, 1)
        self.assertEqual(len(kodi.updates), 1)

    def test_a_failed_push_is_counted_and_retried_next_cycle(self) -> None:
        syncer, kodi, jellyfin = self.make_syncer(
            [kodi_song(1)],
            [jellyfin_song("a", played=True, played_at="2024-05-02T06:00:00Z")],
        )
        kodi.fail_ids.add(1)
        first = syncer.sync("matt")
        self.assertEqual((first.failures, first.pushed_to_kodi), (1, 0))

        kodi.fail_ids.clear()
        second = syncer.sync("matt")
        self.assertEqual(second.pushed_to_kodi, 1)
        self.assertEqual(second.failures, 0)

    def test_a_jellyfin_failure_is_counted_and_retried_next_cycle(self) -> None:
        syncer, kodi, jellyfin = self.make_syncer(
            [kodi_song(1, playcount=1, lastplayed="2024-05-01 20:15:00")],
            [jellyfin_song("a")],
        )
        jellyfin.fail_ids.add("a")
        first = syncer.sync("matt")
        self.assertEqual((first.failures, first.pushed_to_jellyfin), (1, 0))

        jellyfin.fail_ids.clear()
        second = syncer.sync("matt")
        self.assertEqual(second.pushed_to_jellyfin, 1)
        self.assertEqual(jellyfin.played, [("a", "2024-05-01T20:15:00Z")])

    def test_unplaying_in_kodi_reaches_jellyfin(self) -> None:
        syncer, kodi, jellyfin = self.make_syncer(
            [kodi_song(1, playcount=1, lastplayed="2024-05-01 20:15:00")],
            [jellyfin_song("a")],
        )
        syncer.sync("matt")
        self.assertEqual(len(jellyfin.played), 1)

        kodi.songs[0]["playcount"] = 0
        kodi.songs[0]["lastplayed"] = ""
        stats = syncer.sync("matt")
        self.assertEqual(stats.pushed_to_jellyfin, 1)
        self.assertEqual(jellyfin.unplayed, ["a"])

    def test_unmatched_songs_are_reported(self) -> None:
        syncer, _kodi, _jellyfin = self.make_syncer(
            [
                kodi_song(1),
                kodi_song(2, title="Olson", file="/music/olson.flac"),
            ],
            [jellyfin_song("a")],
        )
        stats = syncer.sync("matt")
        self.assertEqual((stats.matched, stats.unmatched_kodi), (1, 1))

    def test_the_baseline_lives_next_to_the_video_state_db(self) -> None:
        syncer, _kodi, _jellyfin = self.make_syncer([kodi_song(1)], [jellyfin_song("a")])
        syncer.sync("matt")
        self.assertTrue((Path(self.tmp.name) / "music_state.db").exists())
        self.assertEqual(syncer.store.count(), 1)


class SyncMusicConfigTests(unittest.TestCase):
    def write_config(self, tmp: str, extra: str) -> str:
        path = Path(tmp) / "config.yaml"
        path.write_text(
            "kodi_url: http://kodi:8080/jsonrpc\n"
            "kodi_user: kodi\n"
            "kodi_password: secret\n"
            "jellyfin_url: http://jellyfin:8096\n"
            "jellyfin_api_key: key\n"
            "jellyfin_user: matt\n" + extra
        )
        return str(path)

    def test_sync_music_can_be_enabled(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            config = load_config(self.write_config(tmp, "sync_music: true\n"), env={})
        self.assertTrue(config.sync_music)

    def test_sync_music_defaults_to_off(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            config = load_config(self.write_config(tmp, ""), env={})
        self.assertFalse(config.sync_music)



class PlayingSongTests(unittest.TestCase):
    """Kodi reports a song's ``uniqueid`` as a plain number - never crash on it."""

    def test_normalize_provider_ids_ignores_a_number(self) -> None:
        self.assertEqual(normalize_provider_ids(7), {})

    def test_active_kodi_identifiers_skips_songs(self) -> None:
        keys, ids = active_kodi_identifiers(
            [{"type": "song", "id": 3, "uniqueid": 7, "title": "Roygbiv"}], {}
        )
        self.assertEqual((keys, ids), (set(), set()))

    def test_a_cycle_while_music_plays_still_syncs_video(self) -> None:
        kodi = FakeKodi(
            movies=[service_kodi_movie(playcount=1, lastplayed="2026-12-29 17:00:00")],
            active=[{"type": "song", "id": 3, "uniqueid": 7, "title": "Roygbiv"}],
        )
        jellyfin = FakeJellyfin(
            movies=[service_jellyfin_movie(path="/mnt/movies/The Matrix.mkv")]
        )
        store = StateStore(":memory:")
        self.addCleanup(store.close)
        service = SyncService(
            make_service_config(state_db_path=":memory:"),
            kodi=kodi,
            jellyfin=jellyfin,
            store=store,
        )
        self.addCleanup(service.close)

        stats = service.run_cycle()

        self.assertEqual(stats.matched, 1)
        self.assertEqual(stats.skipped_active, 0)

