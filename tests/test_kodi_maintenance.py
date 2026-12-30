"""Tests for one-off Kodi library clean/scan and episode-slot copy matching."""
from __future__ import annotations

import itertools
import unittest

from src.config import Config, ConfigError, load_config
from src.kodi_client import KodiUnavailable
from src.main import (
    KODI_IDLE_TIMEOUT,
    MAINTENANCE_META_KEY,
    SyncService,
    wait_until_idle,
)
from src.matcher import build_pairs
from src.models import JELLYFIN, KODI, MEDIA_EPISODE, LibraryMapping, MatchPair, MediaItem
from src.state_store import StateStore

BASE_ENV = {
    "KODI_URL": "http://kodi.local:8080",
    "JELLYFIN_URL": "http://jellyfin.local:8096",
    "JELLYFIN_API_KEY": "token",
    "JELLYFIN_USER": "matt",
}

MAPPINGS = (
    LibraryMapping(
        "Shows",
        "/media/Multimedia/Videos/Downloaded TV",
        "nfs://192.168.234.10/Multimedia/Videos/Downloaded TV",
    ),
)


def make_episode(
    source: str,
    item_id: str,
    *,
    show: str,
    season: int,
    number: int,
    title: str,
    keys: tuple[str, ...],
    path: str,
) -> MediaItem:
    return MediaItem(
        source=source,
        item_id=item_id,
        media_type=MEDIA_EPISODE,
        title=title,
        keys=keys,
        played=False,
        position_sec=0.0,
        total_sec=1800.0,
        path=path,
        show_title=show,
        season=season,
        episode=number,
    )


class EpisodeSlotCopyTests(unittest.TestCase):
    """Kodi copies scraped under an earlier folder still follow Jellyfin."""

    def _items(self, copy_title: str = "Stick or Twist"):
        prefix = "nfs://192.168.234.10/Multimedia/Videos/Downloaded TV"
        jf_prefix = "/media/Multimedia/Videos/Downloaded TV"
        primary = make_episode(
            KODI,
            "10",
            show="MobLand",
            season=1,
            number=1,
            title="Stick or Twist",
            keys=("tvdb:episode:10987393", "tmdb:show:446831:S01E01"),
            path=f"{prefix}/MobLand (2025)/Season 1/MobLand - S01E01 - Stick or Twist.mkv",
        )
        copy = make_episode(
            KODI,
            "11",
            show="MobLand",
            season=1,
            number=1,
            title=copy_title,
            keys=("tmdb:show:446831:S01E01",),
            path=f"{prefix}/MobLand/MobLand - S01E01 - Stick or Twist.mkv",
        )
        jellyfin = make_episode(
            JELLYFIN,
            "jf-ep1",
            show="MobLand",
            season=1,
            number=1,
            title="Stick or Twist",
            keys=("tvdb:episode:10987393",),
            path=f"{jf_prefix}/MobLand (2025)/Season 1/MobLand - S01E01 - Stick or Twist.mkv",
        )
        return primary, copy, jellyfin

    def test_copy_with_only_show_ids_follows_the_matched_slot(self) -> None:
        primary, copy, jellyfin = self._items()

        pairs, stats = build_pairs([primary, copy], [jellyfin], mappings=MAPPINGS)

        self.assertEqual(stats.matched, 2)
        self.assertEqual(stats.matched_duplicates, 1)
        self.assertEqual(stats.unmatched_kodi, 0)
        duplicated = [pair for pair in pairs if pair.duplicate]
        self.assertEqual(len(duplicated), 1)
        self.assertEqual(duplicated[0].kodi.item_id, "11")
        self.assertEqual(duplicated[0].jellyfin.item_id, "jf-ep1")
        self.assertEqual(
            duplicated[0].key,
            "title:episode:mobland:S01E01:stick or twist#kodi:episode:11",
        )

    def test_copy_with_a_different_episode_title_stays_unmatched(self) -> None:
        primary, copy, jellyfin = self._items(copy_title="Jigsaw Puzzle")

        pairs, stats = build_pairs([primary, copy], [jellyfin], mappings=MAPPINGS)

        self.assertEqual(stats.matched, 1)
        self.assertEqual(stats.matched_duplicates, 0)
        self.assertEqual(stats.unmatched_kodi, 1)
        self.assertEqual([pair.kodi.item_id for pair in pairs], ["10"])


class FakeMaintenanceKodi:
    def __init__(
        self,
        *,
        error: Exception | None = None,
        stuck: bool = False,
        frozen: bool = False,
    ) -> None:
        self.calls: list[str] = []
        self.error = error
        self.stuck = stuck
        self.frozen = frozen
        self._ticks = 0

    def clean_video_library(self, **kwargs) -> str:
        if self.error is not None:
            raise self.error
        self.calls.append("clean")
        return "OK"

    def scan_video_library(self, directory: str | None = None, **kwargs) -> str:
        if self.error is not None:
            raise self.error
        self.calls.append(f"scan:{directory}" if directory else "scan")
        return "OK"

    def library_totals(self) -> tuple[int, int]:
        """Kodi's (movies, episodes); cleans drop one entry, scans add one."""
        if self.error is not None:
            raise self.error
        if self.frozen:
            return (10, 100)
        if self.stuck:
            self._ticks += 1
            return (10, 100 + self._ticks)
        cleans = sum(1 for call in self.calls if call == "clean")
        scans = sum(1 for call in self.calls if call.startswith("scan"))
        return (10, 100 + scans - cleans)


class KodiMaintenanceTests(unittest.TestCase):
    def setUp(self) -> None:
        self.store = StateStore(":memory:")
        self.addCleanup(self.store.close)

    def _service(
        self,
        kodi: FakeMaintenanceKodi,
        *,
        maintenance: str = "clean_and_scan",
        dry_run: bool = False,
        idle_timeout: float = KODI_IDLE_TIMEOUT,
    ) -> SyncService:
        config = Config(
            kodi_url="http://kodi.local:8080",
            jellyfin_url="http://jellyfin.local:8096",
            jellyfin_api_key="token",
            jellyfin_user="matt",
            dry_run=dry_run,
            kodi_maintenance=maintenance,
        )
        return SyncService(
            config, kodi=kodi, store=self.store, idle_timeout=idle_timeout, idle_poll=0.0, sleep=lambda _seconds: None
        )

    def test_clean_and_scan_runs_once(self) -> None:
        kodi = FakeMaintenanceKodi()
        service = self._service(kodi)

        service._maybe_run_kodi_maintenance()
        service._maybe_run_kodi_maintenance()

        self.assertEqual(kodi.calls, ["clean", "scan"])
        self.assertEqual(self.store.get_meta(MAINTENANCE_META_KEY), "clean_and_scan")

    def test_changing_the_option_runs_it_again(self) -> None:
        kodi = FakeMaintenanceKodi()

        self._service(kodi, maintenance="clean")._maybe_run_kodi_maintenance()
        self._service(kodi, maintenance="scan")._maybe_run_kodi_maintenance()

        self.assertEqual(kodi.calls, ["clean", "scan"])

    def test_none_never_touches_kodi(self) -> None:
        kodi = FakeMaintenanceKodi()

        self._service(kodi, maintenance="none")._maybe_run_kodi_maintenance()

        self.assertEqual(kodi.calls, [])
        self.assertIsNone(self.store.get_meta(MAINTENANCE_META_KEY))

    def test_dry_run_skips_kodi_and_allows_a_later_real_run(self) -> None:
        kodi = FakeMaintenanceKodi()

        self._service(kodi, dry_run=True)._maybe_run_kodi_maintenance()
        self.assertEqual(kodi.calls, [])

        self._service(kodi)._maybe_run_kodi_maintenance()
        self.assertEqual(kodi.calls, ["clean", "scan"])

    def test_failure_is_retried_on_the_next_cycle_then_given_up(self) -> None:
        kodi = FakeMaintenanceKodi(error=KodiUnavailable("kodi is down"))
        service = self._service(kodi)

        with self.assertLogs("kodi-jellyfin-sync", level="WARNING") as logs:
            service._maybe_run_kodi_maintenance()
            self.assertIsNone(self.store.get_meta(MAINTENANCE_META_KEY))
            service._maybe_run_kodi_maintenance()
            self.assertIsNone(self.store.get_meta(MAINTENANCE_META_KEY))
            service._maybe_run_kodi_maintenance()

        joined = "\n".join(logs.output)
        self.assertIn("library maintenance 'clean_and_scan' failed (kodi is down)", joined)
        self.assertIn("retrying on the next cycle (1/3)", joined)
        self.assertIn("failed 3 times", joined)
        self.assertEqual(self.store.get_meta(MAINTENANCE_META_KEY), "clean_and_scan")

    def test_a_second_cycle_after_a_failure_finishes_the_job(self) -> None:
        kodi = FakeMaintenanceKodi(error=KodiUnavailable("kodi is down"))
        service = self._service(kodi)
        service._maybe_run_kodi_maintenance()

        kodi.error = None
        service._maybe_run_kodi_maintenance()

        self.assertEqual(kodi.calls, ["clean", "scan"])
        self.assertEqual(self.store.get_meta(MAINTENANCE_META_KEY), "clean_and_scan")

    def test_an_unsettled_kodi_queue_is_retried(self) -> None:
        kodi = FakeMaintenanceKodi(stuck=True)
        service = self._service(kodi, idle_timeout=0.0)

        with self.assertLogs("kodi-jellyfin-sync", level="WARNING") as logs:
            service._maybe_run_kodi_maintenance()

        self.assertIn("still cleaning or scanning", "\n".join(logs.output))
        self.assertIsNone(self.store.get_meta(MAINTENANCE_META_KEY))


class KodiMirrorTests(unittest.TestCase):
    """``kodi_maintenance: mirror`` - Jellyfin decides what Kodi should hold."""

    def setUp(self) -> None:
        self.store = StateStore(":memory:")
        self.addCleanup(self.store.close)

    def _service(self, kodi: FakeMaintenanceKodi) -> SyncService:
        config = Config(
            kodi_url="http://kodi.local:8080",
            jellyfin_url="http://jellyfin.local:8096",
            jellyfin_api_key="token",
            jellyfin_user="matt",
            kodi_maintenance="mirror",
            libraries=(
                MAPPINGS[0],
                LibraryMapping("Shows", "/media/QNAP/TV", "nfs://192.168.234.11/Media/TV"),
            ),
        )
        return SyncService(
            config, kodi=kodi, store=self.store, idle_poll=0.0, sleep=lambda _seconds: None
        )

    def _jellyfin_episode(self, item_id: str = "jf-ep1") -> MediaItem:
        return make_episode(
            JELLYFIN,
            item_id,
            show="Powerpuff Girls Z",
            season=1,
            number=1,
            title="Bubblevicious",
            keys=("tvdb:episode:4242",),
            path="/media/QNAP/TV/Powerpuff Girls Z/Season 1/Powerpuff Girls Z - S01E01.mkv",
        )

    def test_missing_jellyfin_items_clean_and_rescan_their_source(self) -> None:
        kodi = FakeMaintenanceKodi()
        service = self._service(kodi)
        jellyfin = [self._jellyfin_episode()]

        service._maybe_mirror_kodi_library([], jellyfin, [])

        self.assertEqual(kodi.calls, ["clean", "scan:nfs://192.168.234.11/Media/TV"])
        self.assertEqual(self.store.get_meta(MAINTENANCE_META_KEY), "mirror")

        service._maybe_mirror_kodi_library([], jellyfin, [])
        self.assertEqual(kodi.calls, ["clean", "scan:nfs://192.168.234.11/Media/TV"])

    def test_paired_items_need_no_maintenance(self) -> None:
        kodi = FakeMaintenanceKodi()
        service = self._service(kodi)
        jellyfin = self._jellyfin_episode()
        pair = MatchPair(
            key="tvdb:episode:4242",
            kodi=make_episode(
                KODI,
                "70",
                show="Powerpuff Girls Z",
                season=1,
                number=1,
                title="Bubblevicious",
                keys=("tvdb:episode:4242",),
                path="nfs://192.168.234.11/Media/TV/Powerpuff Girls Z/Season 1/x.mkv",
            ),
            jellyfin=jellyfin,
        )

        service._maybe_mirror_kodi_library([], [jellyfin], [pair])

        self.assertEqual(kodi.calls, [])
        self.assertEqual(self.store.get_meta(MAINTENANCE_META_KEY), "mirror")

    def test_mirror_is_not_run_before_matching(self) -> None:
        kodi = FakeMaintenanceKodi()

        self._service(kodi)._maybe_run_kodi_maintenance()

        self.assertEqual(kodi.calls, [])
        self.assertIsNone(self.store.get_meta(MAINTENANCE_META_KEY))


class StaleKodiCopyTests(unittest.TestCase):
    """The mirror has to clean Kodi even when nothing is missing from it."""

    def setUp(self) -> None:
        self.store = StateStore(":memory:")
        self.addCleanup(self.store.close)

    def _service(self, kodi: FakeMaintenanceKodi) -> SyncService:
        config = Config(
            kodi_url="http://kodi.local:8080",
            jellyfin_url="http://jellyfin.local:8096",
            jellyfin_api_key="token",
            jellyfin_user="matt",
            kodi_maintenance="mirror",
            libraries=(LibraryMapping("Shows", "/media/QNAP/TV", "nfs://192.168.234.11/Media/TV"),),
        )
        return SyncService(
            config,
            kodi=kodi,
            store=self.store,
            idle_poll=0.0,
            sleep=lambda _seconds: None,
        )

    def _episode(self, source: str, item_id: str):
        return make_episode(
            source,
            item_id,
            show="MobLand",
            season=1,
            number=1,
            title="Pilot",
            keys=("tvdb:episode:9001",),
            path=(
                "nfs://192.168.234.11/Media/TV/MobLand/Season 1/MobLand S01E01.mkv"
                if source == KODI
                else "/media/QNAP/TV/MobLand/Season 1/MobLand S01E01.mkv"
            ),
        )

    def test_a_duplicate_kodi_copy_is_cleaned_without_any_missing_item(self) -> None:
        kodi = FakeMaintenanceKodi()
        service = self._service(kodi)
        jellyfin = self._episode(JELLYFIN, "jf-ep1")
        first = self._episode(KODI, "70")
        duplicate = self._episode(KODI, "71")
        pairs = [
            MatchPair(key="tvdb:episode:9001", kodi=first, jellyfin=jellyfin),
            MatchPair(key="tvdb:episode:9001#kodi:episode:71", kodi=duplicate, jellyfin=jellyfin),
        ]

        service._maybe_mirror_kodi_library([first, duplicate], [jellyfin], pairs)

        self.assertEqual(kodi.calls, ["clean"])
        self.assertEqual(self.store.get_meta(MAINTENANCE_META_KEY), "mirror")

    def test_a_mirror_that_changes_nothing_is_retried_not_recorded(self) -> None:
        kodi = FakeMaintenanceKodi(frozen=True)
        service = self._service(kodi)
        jellyfin = self._episode(JELLYFIN, "jf-ep1")

        with self.assertLogs("kodi-jellyfin-sync", level="WARNING") as logs:
            service._maybe_mirror_kodi_library([], [jellyfin], [])

        self.assertIn("did not move at all", "\n".join(logs.output))
        self.assertIsNone(self.store.get_meta(MAINTENANCE_META_KEY))


class IdleWaitTests(unittest.TestCase):
    def test_returns_true_once_the_counter_stops_moving(self) -> None:
        values = itertools.chain([(10, 100)], itertools.repeat((10, 101)))
        sleeps: list[float] = []
        ticks = itertools.count()

        settled = wait_until_idle(
            lambda: next(values),
            timeout=100.0,
            poll_interval=5.0,
            stable_polls=3,
            sleep=sleeps.append,
            clock=lambda: next(ticks) * 1.0,
        )

        self.assertTrue(settled)
        self.assertEqual(sleeps, [5.0, 5.0, 5.0, 5.0])

    def test_returns_false_when_the_counter_never_settles(self) -> None:
        counter = itertools.count()

        settled = wait_until_idle(
            lambda: (10, next(counter)),
            timeout=0.0,
            poll_interval=1.0,
            sleep=lambda _seconds: None,
        )

        self.assertFalse(settled)


class MappingCoverageTests(unittest.TestCase):
    """Libraries without a mapping are called out so the gap gets noticed."""

    def _service(self) -> SyncService:
        config = Config(
            kodi_url="http://kodi.local:8080",
            jellyfin_url="http://jellyfin.local:8096",
            jellyfin_api_key="token",
            jellyfin_user="matt",
            libraries=MAPPINGS,
        )
        store = StateStore(":memory:")
        self.addCleanup(store.close)
        return SyncService(
            config,
            kodi=FakeMaintenanceKodi(),
            store=store,
            idle_poll=0.0,
            sleep=lambda _seconds: None,
        )

    def test_items_in_an_unmapped_jellyfin_path_are_reported(self) -> None:
        service = self._service()
        outside = make_episode(
            JELLYFIN,
            "jf-3d",
            show="Abominable",
            season=1,
            number=1,
            title="Abominable",
            keys=("tmdb:movie:1",),
            path="/media/Multimedia/Videos/Downloaded 3D Movies/Abominable (2019)/a.iso",
        )
        inside = make_episode(
            JELLYFIN,
            "jf-in",
            show="MobLand",
            season=1,
            number=1,
            title="Stick or Twist",
            keys=("tvdb:episode:1",),
            path="/media/Multimedia/Videos/Downloaded TV/MobLand/x.mkv",
        )
        virtual = make_episode(
            JELLYFIN,
            "jf-virtual",
            show="The Last of Us",
            season=0,
            number=1,
            title="Inside the Episode",
            keys=("tvdb:episode:2",),
            path="",
        )

        with self.assertLogs("kodi-jellyfin-sync", level="WARNING") as logs:
            service._log_mapping_coverage([], [outside, inside, virtual])

        output = "\n".join(logs.output)
        self.assertIn("1 Jellyfin items sit in a path no mapping covers", output)
        self.assertIn("Downloaded 3D Movies", output)
        self.assertNotIn("MobLand", output)

    def test_fully_mapped_libraries_stay_quiet(self) -> None:
        service = self._service()
        inside = make_episode(
            JELLYFIN,
            "jf-in",
            show="MobLand",
            season=1,
            number=1,
            title="Stick or Twist",
            keys=("tvdb:episode:1",),
            path="/media/Multimedia/Videos/Downloaded TV/MobLand/x.mkv",
        )
        kodi = make_episode(
            KODI,
            "20",
            show="MobLand",
            season=1,
            number=1,
            title="Stick or Twist",
            keys=("tvdb:episode:1",),
            path="nfs://192.168.234.10/Multimedia/Videos/Downloaded TV/MobLand/x.mkv",
        )

        with self.assertNoLogs("kodi-jellyfin-sync", level="WARNING"):
            service._log_mapping_coverage([kodi], [inside])


class KodiMaintenanceConfigTests(unittest.TestCase):
    def test_option_is_validated(self) -> None:
        config = load_config(None, env={**BASE_ENV, "KODI_MAINTENANCE": "scan"})
        self.assertEqual(config.kodi_maintenance, "scan")

        with self.assertRaises(ConfigError):
            load_config(None, env={**BASE_ENV, "KODI_MAINTENANCE": "vacuum"})

    def test_default_is_none(self) -> None:
        config = load_config(None, env=dict(BASE_ENV))
        self.assertEqual(config.kodi_maintenance, "none")
