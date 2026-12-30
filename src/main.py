"""Entry point for the Kodi <-> Jellyfin watch-state and progress sync daemon.

Usage::

    python -m src.main --config config.yaml              # continuous polling
    python -m src.main --config config.yaml --once       # one cycle (cron friendly)
    python -m src.main --config config.yaml --dry-run    # log intended changes only
"""
from __future__ import annotations

import argparse
import logging
import signal
import sys
import threading
import time
from dataclasses import dataclass
from typing import Callable, Sequence

from .config import Config, ConfigError, load_config
from .jellyfin_client import JellyfinClient, JellyfinError, JellyfinUnavailable
from .jellyfin_client import episode_from_raw as jellyfin_episode_from_raw
from .jellyfin_client import movie_from_raw as jellyfin_movie_from_raw
from .jellyfin_client import series_provider_map as jellyfin_series_provider_map
from .kodi_client import KodiClient, KodiError, KodiUnavailable
from .kodi_client import episode_from_raw as kodi_episode_from_raw
from .kodi_client import movie_from_raw as kodi_movie_from_raw
from .kodi_client import series_provider_map as kodi_series_provider_map
from .library_map import discover_mappings, format_mappings_yaml
from .matcher import (
    as_optional_int,
    build_pairs,
    candidate_keys,
    episode_keys,
    movie_keys,
    normalize_provider_ids,
    relative_to,
)
from .models import (
    JELLYFIN,
    KODI,
    MEDIA_MOVIE,
    Decision,
    LibraryMapping,
    MatchPair,
    MediaItem,
)
from .music import MusicSyncer
from .state_store import StateStore, decide
from .timeutil import format_jellyfin_datetime, format_kodi_datetime, seconds_to_ticks

LOGGER = logging.getLogger("kodi-jellyfin-sync")

#: One-off Kodi library maintenance actions (``kodi_maintenance`` option).
MAINTENANCE_CLEAN = "clean"
MAINTENANCE_SCAN = "scan"
MAINTENANCE_CLEAN_AND_SCAN = "clean_and_scan"
#: Jellyfin drives the Kodi library: clean, then rescan the mapped sources that
#: hold Jellyfin items Kodi does not have yet.
MAINTENANCE_MIRROR = "mirror"
#: Remembers which maintenance action already ran so it only happens once.
MAINTENANCE_META_KEY = "kodi_maintenance_applied"

MAINTENANCE_MAX_ATTEMPTS = 3
KODI_IDLE_TIMEOUT = 900.0
KODI_IDLE_POLL = 10.0


def wait_until_idle(
    snapshot: Callable[[], tuple[int, ...]],
    *,
    timeout: float = KODI_IDLE_TIMEOUT,
    poll_interval: float = KODI_IDLE_POLL,
    stable_polls: int = 3,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> bool:
    """Block until Kodi's library counters stop moving.

    ``VideoLibrary.Clean``/``Scan`` only queue a built-in, so the RPC returning
    is no proof that anything happened -- and Kodi drops a clean request outright
    while a scan is running ("CleanLibrary is not possible while scanning or
    cleaning").  Polling a cheap total until it has been unchanged for
    ``stable_polls`` reads tells us the queue is empty again.  ``False`` means the
    timeout expired and Kodi is still busy.
    """
    deadline = clock() + timeout
    previous = snapshot()
    stable = 0
    while clock() < deadline:
        sleep(poll_interval)
        current = snapshot()
        if current == previous:
            stable += 1
            if stable >= stable_polls:
                return True
        else:
            previous = current
            stable = 0
    return False


@dataclass
class CycleStats:
    """Counters for a single poll cycle (used for logs and tests)."""

    matched: int = 0
    matched_by_filename: int = 0
    matched_duplicates: int = 0
    pushed_to_kodi: int = 0
    pushed_to_jellyfin: int = 0
    skipped_active: int = 0
    skipped_unmapped: int = 0
    conflicts: int = 0
    unchanged: int = 0
    failures: int = 0
    unmatched_kodi: int = 0
    unmatched_jellyfin: int = 0
    music_matched: int = 0
    music_pushed_to_kodi: int = 0
    music_pushed_to_jellyfin: int = 0
    music_failures: int = 0


class SyncService:
    """Polls both libraries, matches items and applies the diff decisions."""

    def __init__(
        self,
        config: Config,
        *,
        kodi: KodiClient | None = None,
        jellyfin: JellyfinClient | None = None,
        store: StateStore | None = None,
        idle_timeout: float = KODI_IDLE_TIMEOUT,
        idle_poll: float = KODI_IDLE_POLL,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.config = config
        self.kodi = kodi or KodiClient(
            config.kodi_url,
            config.kodi_user,
            config.kodi_password,
            timeout=config.http_timeout_sec,
        )
        self.jellyfin = jellyfin or JellyfinClient(
            config.jellyfin_url,
            config.jellyfin_api_key,
            timeout=config.http_timeout_sec,
        )
        self.store = store if store is not None else StateStore(config.state_db_path)
        self._jellyfin_user_id: str | None = None
        self._library_mapping_logged = False
        self.libraries: tuple[LibraryMapping, ...] = config.libraries
        self._libraries_resolved = bool(config.libraries)
        self._maintenance_attempts: dict[str, int] = {}
        self._idle_timeout = idle_timeout
        self._idle_poll = idle_poll
        self._sleep = sleep
        self.music: MusicSyncer | None = (
            MusicSyncer(config, self.kodi, self.jellyfin) if config.sync_music else None
        )

    def close(self) -> None:
        if self.music is not None:
            self.music.close()
        self.store.close()

    def _user_id(self) -> str:
        if self._jellyfin_user_id is None:
            self._jellyfin_user_id = self.jellyfin.get_user_id(
                self.config.jellyfin_user
            )
        return self._jellyfin_user_id

    def _sync_music(
        self,
        stats: CycleStats,
        user_id: str,
        active_kodi_raw: Sequence[dict],
        active_jellyfin_ids: set[str],
    ) -> None:
        """Mirror song play state; a music failure never aborts the video cycle."""
        if self.music is None:
            return
        active_song_ids = {
            str(item.get("id"))
            for item in active_kodi_raw
            if str(item.get("type") or "") == "song" and item.get("id") is not None
        }
        try:
            music_stats = self.music.sync(
                user_id,
                active_kodi_song_ids=active_song_ids,
                active_jellyfin_ids=active_jellyfin_ids,
            )
        except (KodiUnavailable, KodiError, JellyfinUnavailable, JellyfinError) as exc:
            LOGGER.warning("music sync skipped: %s", exc)
            return
        stats.music_matched = music_stats.matched
        stats.music_pushed_to_kodi = music_stats.pushed_to_kodi
        stats.music_pushed_to_jellyfin = music_stats.pushed_to_jellyfin
        stats.music_failures = music_stats.failures

    # ------------------------------------------------------------------ cycle
    def _resolve_libraries(self) -> None:
        """Ask both libraries what they have and derive the mappings from it.

        Runs once, and only when no ``libraries`` were configured: the pair of
        listings is turned into a ready-to-paste block that is logged, and with
        ``auto_library_mapping`` it is adopted for this run as well.
        """
        if self._libraries_resolved:
            return
        self._libraries_resolved = True
        try:
            folders = self.jellyfin.get_library_folders()
            sources = self.kodi.get_sources("video")
        except (KodiError, KodiUnavailable, JellyfinError, JellyfinUnavailable) as exc:
            LOGGER.warning("library discovery skipped: %s", exc)
            return

        discovered, notes = discover_mappings(folders, sources)
        for note in notes:
            LOGGER.info("library discovery: %s", note)

        if discovered and self.libraries:
            # Mappings already configured: only report ones that are missing.
            known = {(item.jellyfin_path, item.kodi_source) for item in self.libraries}
            missing = [
                item for item in discovered if (item.jellyfin_path, item.kodi_source) not in known
            ]
            if missing:
                LOGGER.info(
                    "library discovery: %d live library mapping(s) are not configured:\n%s",
                    len(missing),
                    format_mappings_yaml(missing),
                )
            return

        if not discovered:
            LOGGER.info(
                "library discovery: no mapping could be derived "
                "(kodi_sources=%d, jellyfin_libraries=%d)",
                len(sources),
                len(folders),
            )
            return
        if self.config.auto_library_mapping:
            self.libraries = tuple(discovered)
            LOGGER.info(
                "auto library mapping: adopting %d discovered mapping(s):\n%s",
                len(discovered),
                format_mappings_yaml(discovered),
            )
            return
        LOGGER.info(
            "library discovery: suggested libraries block (paste it into the "
            "libraries option, or set auto_library_mapping: true):\n%s",
            format_mappings_yaml(discovered),
        )

    def _maybe_run_kodi_maintenance(self) -> None:
        """Clean and/or rescan the Kodi video library once per option change.

        Kodi indexes files by name, so renamed or moved files leave stale
        entries behind until the library is cleaned and scanned again.  The
        action is remembered in the state store, so selecting e.g.
        ``clean_and_scan`` runs it on the next cycle only.
        """
        action = (self.config.kodi_maintenance or "none").strip().lower()
        applied = self.store.get_meta(MAINTENANCE_META_KEY)
        if action == MAINTENANCE_MIRROR:
            # Needs the diff of both libraries: runs after matching.
            return
        if action == "none":
            if applied not in (None, action):
                self.store.set_meta(MAINTENANCE_META_KEY, action)
                LOGGER.info("kodi_maintenance is none - no library maintenance due")
            return
        if applied == action:
            return
        if self.config.dry_run:
            LOGGER.info("dry_run: would ask Kodi to run library maintenance %r", action)
            return
        try:
            self._run_kodi_maintenance(action)
        except (KodiError, KodiUnavailable) as exc:
            self._maintenance_failed(action, exc)
            return
        self.store.set_meta(MAINTENANCE_META_KEY, action)

    def _run_kodi_maintenance(self, action: str) -> None:
        if action in (MAINTENANCE_CLEAN, MAINTENANCE_CLEAN_AND_SCAN):
            LOGGER.info(
                "Kodi video library clean queued - dropping entries whose files "
                "were renamed or removed"
            )
            before = self.kodi.library_totals()
            LOGGER.info("Kodi accepted the clean: %s", self.kodi.clean_video_library())
            after, changed = self._wait_for_kodi_library(before, MAINTENANCE_CLEAN)
            if not changed:
                raise KodiError(
                    "Kodi's video library counts did not move during a clean "
                    f"(movies={after[0]} episodes={after[1]}) - Kodi drops a clean "
                    "request while it is already scanning ('CleanLibrary is not "
                    "possible while scanning or cleaning')"
                )
        if action in (MAINTENANCE_SCAN, MAINTENANCE_CLEAN_AND_SCAN):
            LOGGER.info(
                "Kodi video library scan queued - looking for new or renamed files"
            )
            before = self.kodi.library_totals()
            LOGGER.info("Kodi accepted the scan: %s", self.kodi.scan_video_library())
            after, changed = self._wait_for_kodi_library(before, MAINTENANCE_SCAN)
            if not changed:
                LOGGER.info(
                    "Kodi's video library counts did not move during the scan "
                    "(movies=%d episodes=%d) - there was nothing new to add",
                    after[0],
                    after[1],
                )

    def _wait_for_kodi_library(
        self, before: tuple[int, int], action: str
    ) -> tuple[tuple[int, int], bool]:
        """Wait for Kodi to work through the queued job.

        Returns the last totals seen and whether they ever moved away from
        ``before`` -- a clean and a scan can cancel each other out, so comparing
        only the end state would miss a job that did run.
        """
        observed: list[tuple[int, int]] = []

        def snapshot() -> tuple[int, int]:
            value = self.kodi.library_totals()
            observed.append(value)
            return value

        settled = wait_until_idle(
            snapshot,
            timeout=self._idle_timeout,
            poll_interval=self._idle_poll,
            sleep=self._sleep,
        )
        after = observed[-1] if observed else before
        if not settled:
            raise KodiError(
                "Kodi was still cleaning or scanning after "
                f"{int(self._idle_timeout)}s "
                f"(movies={before[0]}->{after[0]} episodes={before[1]}->{after[1]})"
            )
        LOGGER.info(
            "Kodi library maintenance %r settled: movies=%d->%d episodes=%d->%d",
            action,
            before[0],
            after[0],
            before[1],
            after[1],
        )
        return after, any(value != before for value in observed)

    def _maintenance_failed(self, action: str, exc: Exception) -> None:
        """Log a failure and retry on the next cycle, up to a sensible limit."""
        attempts = self._maintenance_attempts.get(action, 0) + 1
        self._maintenance_attempts[action] = attempts
        if attempts >= MAINTENANCE_MAX_ATTEMPTS:
            self.store.set_meta(MAINTENANCE_META_KEY, action)
            LOGGER.warning(
                "Kodi library maintenance %r failed %d times (%s) - giving up until "
                "kodi_maintenance is set to none and back",
                action,
                attempts,
                exc,
            )
            return
        LOGGER.warning(
            "Kodi library maintenance %r failed (%s) - retrying on the next cycle "
            "(%d/%d)",
            action,
            exc,
            attempts,
            MAINTENANCE_MAX_ATTEMPTS,
        )

    def _maybe_mirror_kodi_library(
        self,
        kodi_items: Sequence[MediaItem],
        jellyfin_items: Sequence[MediaItem],
        pairs: Sequence[MatchPair],
    ) -> None:
        """Let Jellyfin drive the Kodi library when ``kodi_maintenance`` is mirror.

        Every mapped Kodi source that holds Jellyfin items Kodi has no entry for
        is cleaned and rescanned, so Kodi picks the files up under their current
        names.  Watch state keeps syncing both ways afterwards.
        """
        action = (self.config.kodi_maintenance or "none").strip().lower()
        if action != MAINTENANCE_MIRROR:
            return
        if self.store.get_meta(MAINTENANCE_META_KEY) == action:
            return
        if self.config.dry_run:
            LOGGER.info("dry_run: would mirror the Jellyfin library into Kodi")
            return
        try:
            self._mirror_kodi_library(kodi_items, jellyfin_items, pairs)
        except (KodiError, KodiUnavailable) as exc:
            self._maintenance_failed(action, exc)
            return
        self.store.set_meta(MAINTENANCE_META_KEY, action)

    def _mirror_kodi_library(
        self,
        kodi_items: Sequence[MediaItem],
        jellyfin_items: Sequence[MediaItem],
        pairs: Sequence[MatchPair],
    ) -> None:
        counts: dict[str, int] = {}
        for pair in pairs:
            counts[pair.jellyfin.item_id] = counts.get(pair.jellyfin.item_id, 0) + 1
        paired_kodi = {pair.kodi.item_id for pair in pairs}
        stale = [item for item in kodi_items if item.item_id not in paired_kodi]
        stale += [pair.kodi for pair in pairs if counts[pair.jellyfin.item_id] > 1]
        missing = [item for item in jellyfin_items if item.item_id not in counts]

        sources: list[str] = []
        for mapping in self.libraries:
            if mapping.kodi_source in sources:
                continue
            if any(relative_to(item.path, mapping.jellyfin_path) for item in missing):
                sources.append(mapping.kodi_source)

        if not sources and not stale:
            LOGGER.info(
                "Kodi library mirror: nothing to do, Kodi matches Jellyfin "
                "(%d Jellyfin items without a Kodi entry, no stale Kodi copies)",
                len(missing),
            )
            return

        LOGGER.info(
            "Kodi library mirror: %d Jellyfin items have no Kodi entry and %d Kodi "
            "entries are stale or duplicated - cleaning and rescanning %d Kodi "
            "source(s)",
            len(missing),
            len(stale),
            len(sources),
        )
        first = self.kodi.library_totals()
        LOGGER.info("Kodi accepted the clean: %s", self.kodi.clean_video_library())
        after, changed = self._wait_for_kodi_library(first, MAINTENANCE_CLEAN)
        for source in sources:
            LOGGER.info("Kodi library mirror: scanning %s", source)
            before = self.kodi.library_totals()
            LOGGER.info(
                "Kodi accepted the scan: %s", self.kodi.scan_video_library(source)
            )
            after, scan_changed = self._wait_for_kodi_library(before, MAINTENANCE_SCAN)
            changed = changed or scan_changed
        if not changed:
            raise KodiError(
                "Kodi's video library counts did not move at all during the clean "
                f"and rescan (movies={after[0]} episodes={after[1]}) - Kodi ignores "
                "work while it is busy"
            )

    def run_cycle(self) -> CycleStats:
        stats = CycleStats()

        self._maybe_run_kodi_maintenance()
        self._resolve_libraries()

        try:
            raw_kodi_movies = self.kodi.get_movies()
            raw_kodi_tvshows = self.kodi.get_tvshows()
            raw_kodi_episodes = self.kodi.get_episodes()
            active_kodi_raw = self.kodi.get_active_playback()
        except KodiUnavailable as exc:
            LOGGER.info("Kodi unreachable (%s) - skipping cycle until it is back", exc)
            return stats
        except KodiError as exc:
            LOGGER.warning("Kodi returned an error (%s) - skipping cycle", exc)
            return stats

        try:
            user_id = self._user_id()
            raw_jellyfin_movies = self.jellyfin.get_movies(user_id)
            raw_jellyfin_episodes = self.jellyfin.get_episodes(user_id)
            raw_jellyfin_series = self.jellyfin.get_series(user_id)
            active_jellyfin_ids = self.jellyfin.get_active_item_ids()
        except JellyfinUnavailable as exc:
            LOGGER.info("Jellyfin unreachable (%s) - skipping cycle", exc)
            return stats
        except JellyfinError as exc:
            LOGGER.warning("Jellyfin returned an error (%s) - skipping cycle", exc)
            return stats

        tz = self.config.timezone_info
        kodi_series = kodi_series_provider_map(raw_kodi_tvshows)
        kodi_items: list[MediaItem] = [
            kodi_movie_from_raw(raw, tz) for raw in raw_kodi_movies
        ] + [
            kodi_episode_from_raw(raw, kodi_series.get(str(raw.get("tvshowid")), {}), tz)
            for raw in raw_kodi_episodes
        ]

        jellyfin_series = jellyfin_series_provider_map(raw_jellyfin_series)
        jellyfin_items: list[MediaItem] = [
            jellyfin_movie_from_raw(raw) for raw in raw_jellyfin_movies
        ] + [
            jellyfin_episode_from_raw(raw, jellyfin_series.get(str(raw.get("SeriesId")), {}))
            for raw in raw_jellyfin_episodes
        ]

        pairs, match_stats = build_pairs(
            kodi_items,
            jellyfin_items,
            logger=LOGGER,
            mappings=self.libraries,
            filename_fallback=self.config.filename_fallback,
            duplicate_copies=self.config.duplicate_copies,
        )
        stats.matched = match_stats.matched
        stats.matched_by_filename = match_stats.matched_by_filename
        stats.matched_duplicates = match_stats.matched_duplicates
        stats.unmatched_kodi = match_stats.unmatched_kodi
        stats.unmatched_jellyfin = match_stats.unmatched_jellyfin

        if LOGGER.isEnabledFor(logging.DEBUG):
            _log_unmatched(kodi_items, jellyfin_items, pairs)

        active_kodi_keys, active_kodi_ids = active_kodi_identifiers(
            active_kodi_raw, kodi_series
        )

        if self.libraries and not self._library_mapping_logged:
            self._log_library_mapping(kodi_items, jellyfin_items, pairs)
            self._library_mapping_logged = True

        for pair in pairs:
            self._sync_pair(
                pair,
                stats,
                active_kodi_keys=active_kodi_keys,
                active_kodi_ids=active_kodi_ids,
                active_jellyfin_ids=active_jellyfin_ids,
                user_id=user_id,
            )

        self._maybe_mirror_kodi_library(kodi_items, jellyfin_items, pairs)

        self._sync_music(stats, user_id, active_kodi_raw, active_jellyfin_ids)

        LOGGER.info(
            "cycle complete: matched=%d (by_filename=%d dupes=%d) pushed_to_kodi=%d "
            "pushed_to_jellyfin=%d conflicts=%d active_skipped=%d unmapped_skipped=%d "
            "unchanged=%d failures=%d unmatched_kodi=%d unmatched_jellyfin=%d",
            stats.matched,
            stats.matched_by_filename,
            stats.matched_duplicates,
            stats.pushed_to_kodi,
            stats.pushed_to_jellyfin,
            stats.conflicts,
            stats.skipped_active,
            stats.skipped_unmapped,
            stats.unchanged,
            stats.failures,
            stats.unmatched_kodi,
            stats.unmatched_jellyfin,
        )
        return stats

    # ------------------------------------------------------------- per item
    def _sync_pair(
        self,
        pair: MatchPair,
        stats: CycleStats,
        *,
        active_kodi_keys: set[str],
        active_kodi_ids: set[str],
        active_jellyfin_ids: set[str],
        user_id: str,
    ) -> None:
        if _is_active(pair, active_kodi_keys, active_kodi_ids, active_jellyfin_ids):
            stats.skipped_active += 1
            LOGGER.debug("skipping %s - currently being played", pair.key)
            return

        if self.config.enforce_library_mapping and not self._within_library_mapping(pair):
            stats.skipped_unmapped += 1
            LOGGER.debug("skipping %s - outside the configured library mapping", pair.key)
            return

        found = self.store.find(candidate_keys(pair))
        previous_key, previous_state = found if found else (None, None)

        decision = decide(
            pair,
            previous_state,
            resume_threshold_sec=self.config.resume_threshold_sec,
            tie_break=self.config.first_sync_tie_break,
        )
        if decision.reason.startswith("conflict"):
            stats.conflicts += 1

        if decision.is_noop:
            stats.unchanged += 1
            if previous_state is None:
                self._record_baseline(pair, decision, migrate_from=previous_key)
            return

        if self.config.dry_run:
            self._log_dry_run(pair, decision)
            stats.pushed_to_kodi += decision.targets.count(KODI)
            stats.pushed_to_jellyfin += decision.targets.count(JELLYFIN)
            return

        try:
            for target in decision.targets:
                if target == KODI:
                    self._push_to_kodi(pair, decision)
                else:
                    self._push_to_jellyfin(pair, decision, user_id)
        except (KodiUnavailable, KodiError, JellyfinUnavailable, JellyfinError) as exc:
            stats.failures += 1
            LOGGER.warning(
                "failed to sync %s (%s): %s - retrying next cycle",
                decision.key,
                pair.kodi.display,
                exc,
            )
            return

        stats.pushed_to_kodi += decision.targets.count(KODI)
        stats.pushed_to_jellyfin += decision.targets.count(JELLYFIN)
        self._record_baseline(pair, decision, migrate_from=previous_key)

    def _record_baseline(
        self, pair: MatchPair, decision: Decision, migrate_from: str | None = None
    ) -> None:
        self.store.record(
            decision.key,
            media_type=pair.kodi.media_type,
            kodi_id=pair.kodi.item_id,
            jellyfin_id=pair.jellyfin.item_id,
            played=decision.played,
            position_sec=decision.position_sec,
            last_played=decision.last_played,
            migrate_from=migrate_from if migrate_from != decision.key else None,
        )

    def _push_to_kodi(self, pair: MatchPair, decision: Decision) -> None:
        tz = self.config.timezone_info
        lastplayed = (
            format_kodi_datetime(decision.last_played, tz)
            if decision.last_played is not None
            else None
        )
        total = pair.jellyfin.total_sec or pair.kodi.total_sec
        position = decision.position_sec
        if total > 0:
            position = min(position, total)
        resume = {"position": int(round(position)), "total": int(round(total))}
        playcount = 1 if decision.played else 0

        if pair.kodi.media_type == MEDIA_MOVIE:
            self.kodi.set_movie_details(
                int(pair.kodi.item_id),
                playcount=playcount,
                lastplayed=lastplayed,
                resume=resume,
            )
        else:
            self.kodi.set_episode_details(
                int(pair.kodi.item_id),
                playcount=playcount,
                lastplayed=lastplayed,
                resume=resume,
            )

        LOGGER.info(
            "kodi <- jellyfin: %s watched=%s position=%ss (%s)",
            pair.kodi.display,
            decision.played,
            int(round(position)),
            decision.reason,
        )

    def _push_to_jellyfin(self, pair: MatchPair, decision: Decision, user_id: str) -> None:
        item_id = pair.jellyfin.item_id
        if decision.played:
            date_played = (
                format_jellyfin_datetime(decision.last_played)
                if decision.last_played is not None
                else None
            )
            self.jellyfin.mark_played(user_id, item_id, date_played)
            # Clear the resume point so finished items leave "Continue Watching".
            self.jellyfin.update_user_data(user_id, item_id, played=True, position_ticks=0)
        else:
            if pair.jellyfin.played:
                self.jellyfin.mark_unplayed(user_id, item_id)
            self.jellyfin.update_user_data(
                user_id,
                item_id,
                played=False,
                position_ticks=seconds_to_ticks(decision.position_sec),
            )

        LOGGER.info(
            "jellyfin <- kodi: %s watched=%s position=%ss (%s)",
            pair.kodi.display,
            decision.played,
            int(round(decision.position_sec)),
            decision.reason,
        )

    # -------------------------------------------------------------- reporting
    def _log_dry_run(self, pair: MatchPair, decision: Decision) -> None:
        last_played = decision.last_played.isoformat() if decision.last_played else "none"
        LOGGER.info(
            "[dry-run] would update %s: %s watched=%s position=%ss last_played=%s (%s)",
            "/".join(decision.targets),
            pair.kodi.display,
            decision.played,
            int(round(decision.position_sec)),
            last_played,
            decision.reason,
        )

    def _within_library_mapping(self, pair: MatchPair) -> bool:
        kodi_matched = any(
            mapping.kodi_source and pair.kodi.path.startswith(mapping.kodi_source)
            for mapping in self.libraries
        )
        jellyfin_matched = any(
            mapping.jellyfin_path and pair.jellyfin.path.startswith(mapping.jellyfin_path)
            for mapping in self.libraries
        )
        return kodi_matched and jellyfin_matched

    def _log_library_mapping(
        self,
        kodi_items: Sequence[MediaItem],
        jellyfin_items: Sequence[MediaItem],
        pairs: Sequence[MatchPair],
    ) -> None:
        for mapping in self.libraries:
            kodi_count = sum(
                1
                for item in kodi_items
                if mapping.kodi_source and item.path.startswith(mapping.kodi_source)
            )
            jellyfin_count = sum(
                1
                for item in jellyfin_items
                if mapping.jellyfin_path and item.path.startswith(mapping.jellyfin_path)
            )
            matched = sum(
                1
                for pair in pairs
                if (
                    not mapping.kodi_source
                    or pair.kodi.path.startswith(mapping.kodi_source)
                )
                and (
                    not mapping.jellyfin_path
                    or pair.jellyfin.path.startswith(mapping.jellyfin_path)
                )
            )
            LOGGER.info(
                "library mapping %r: kodi_items=%d jellyfin_items=%d matched=%d "
                "(%s <-> %s)",
                mapping.jellyfin_library or mapping.jellyfin_path or mapping.kodi_source,
                kodi_count,
                jellyfin_count,
                matched,
                mapping.jellyfin_path,
                mapping.kodi_source,
            )
            if kodi_count == 0 or jellyfin_count == 0:
                LOGGER.warning(
                    "library mapping %r looks wrong (kodi_items=%d jellyfin_items=%d) - "
                    "check kodi_source %r and jellyfin_path %r",
                    mapping.jellyfin_library or "<unnamed>",
                    kodi_count,
                    jellyfin_count,
                    mapping.kodi_source,
                    mapping.jellyfin_path,
                )

        self._log_mapping_coverage(kodi_items, jellyfin_items)

    def _log_mapping_coverage(
        self,
        kodi_items: Sequence[MediaItem],
        jellyfin_items: Sequence[MediaItem],
    ) -> None:
        """Warn about items with a real path that no configured mapping covers.

        Virtual Jellyfin episodes (extras and specials without a file) carry no
        path and are ignored, so what is left is a genuine configuration gap
        such as a library that moved to another share.
        """
        unmapped_jellyfin = [
            item.path
            for item in jellyfin_items
            if item.path
            and not any(
                relative_to(item.path, mapping.jellyfin_path)
                for mapping in self.libraries
                if mapping.jellyfin_path
            )
        ]
        if unmapped_jellyfin:
            LOGGER.warning(
                "%d Jellyfin items sit in a path no mapping covers (e.g. %s) - "
                "add a libraries entry for it",
                len(unmapped_jellyfin),
                ", ".join(repr(path) for path in unmapped_jellyfin[:3]),
            )
        unmapped_kodi = [
            item.path
            for item in kodi_items
            if item.path
            and not any(
                relative_to(item.path, mapping.kodi_source)
                for mapping in self.libraries
                if mapping.kodi_source
            )
        ]
        if unmapped_kodi:
            LOGGER.warning(
                "%d Kodi items sit outside every mapped source (e.g. %s) - add a "
                "libraries entry for it",
                len(unmapped_kodi),
                ", ".join(repr(path) for path in unmapped_kodi[:3]),
            )


# ------------------------------------------------------------ module helpers
def active_kodi_identifiers(
    raw_active_items: Sequence[dict],
    kodi_series: dict[str, dict[str, str]],
) -> tuple[set[str], set[str]]:
    """Canonical keys and ``type:id`` pairs for items Kodi is playing right now."""
    keys: set[str] = set()
    ids: set[str] = set()

    for raw in raw_active_items:
        item_type = str(raw.get("type") or "").lower()
        if item_type not in ("movie", "episode"):
            # Songs, albums and anything else Kodi is playing are handled by
            # the music sync, not by the video guard.
            continue
        provider_ids = normalize_provider_ids(raw.get("uniqueid"))
        library_id = raw.get("id")

        if item_type == "movie":
            keys.update(movie_keys(provider_ids))
            if library_id is not None:
                ids.add(f"movie:{library_id}")
        elif item_type == "episode":
            keys.update(
                episode_keys(
                    provider_ids,
                    kodi_series.get(str(raw.get("tvshowid")), {}),
                    as_optional_int(raw.get("season")),
                    as_optional_int(raw.get("episode")),
                )
            )
            if library_id is not None:
                ids.add(f"episode:{library_id}")

    return keys, ids


def _is_active(
    pair: MatchPair,
    active_kodi_keys: set[str],
    active_kodi_ids: set[str],
    active_jellyfin_ids: set[str],
) -> bool:
    if pair.jellyfin.item_id in active_jellyfin_ids:
        return True
    if pair.key in active_kodi_keys:
        return True
    if any(key in active_kodi_keys for key in pair.kodi.keys):
        return True
    return f"{pair.kodi.media_type}:{pair.kodi.item_id}" in active_kodi_ids


def _log_unmatched(
    kodi_items: Sequence[MediaItem],
    jellyfin_items: Sequence[MediaItem],
    pairs: Sequence[MatchPair],
) -> None:
    """DEBUG-only summary of items that did not pair (helps fix provider IDs)."""
    matched_kodi = {(pair.kodi.media_type, pair.kodi.item_id) for pair in pairs}
    matched_jellyfin = {pair.jellyfin.item_id for pair in pairs}

    unmatched_kodi = [
        item
        for item in kodi_items
        if (item.media_type, item.item_id) not in matched_kodi
    ]
    unmatched_jellyfin = [
        item for item in jellyfin_items if item.item_id not in matched_jellyfin
    ]
    if unmatched_kodi:
        LOGGER.debug(
            "unmatched Kodi items (%d), e.g.: %s",
            len(unmatched_kodi),
            "; ".join(item.display for item in unmatched_kodi[:5]),
        )
    if unmatched_jellyfin:
        LOGGER.debug(
            "unmatched Jellyfin items (%d), e.g.: %s",
            len(unmatched_jellyfin),
            "; ".join(item.display for item in unmatched_jellyfin[:5]),
        )


# ---------------------------------------------------------------- main loop
def run_forever(service: SyncService, stop_event: threading.Event) -> None:
    """Poll until ``stop_event`` is set, never dying on transient errors."""
    while not stop_event.is_set():
        try:
            service.run_cycle()
        except Exception:  # pragma: no cover - defensive, keeps the daemon alive
            LOGGER.exception("unexpected error during sync cycle")
        if stop_event.wait(service.config.poll_interval_sec):
            break
    LOGGER.info("shutdown requested - exiting")


def install_signal_handlers(stop_event: threading.Event) -> None:
    """Turn SIGINT/SIGTERM into a graceful stop between cycles."""

    def _handler(signum: int, _frame) -> None:
        LOGGER.info("received %s - finishing the current cycle", signal.Signals(signum).name)
        stop_event.set()

    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            signal.signal(sig, _handler)
        except ValueError:  # pragma: no cover - not in the main thread
            LOGGER.debug("could not install handler for signal %s", sig)


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="kodi-jellyfin-sync",
        description="Bidirectional Kodi <-> Jellyfin watch-state and progress sync",
    )
    parser.add_argument(
        "--config",
        help="path to config.yaml (default: $SYNC_CONFIG or ./config.yaml)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="log intended changes without writing to Kodi or Jellyfin",
    )
    parser.add_argument(
        "--once",
        action="store_true",
        help="run a single sync cycle and exit (cron friendly)",
    )
    parser.add_argument(
        "--log-level",
        help="DEBUG/INFO/WARNING/ERROR (overrides config and environment)",
    )
    parser.add_argument(
        "--kodi-clean",
        action="store_true",
        help="ask Kodi to clean its video library, then carry on (stale entries)",
    )
    parser.add_argument(
        "--kodi-scan",
        action="store_true",
        help="ask Kodi to rescan its video library, then carry on (new/renamed files)",
    )
    parser.add_argument(
        "--kodi-mirror",
        action="store_true",
        help="let Jellyfin drive the Kodi library: clean and rescan the sources "
        "that hold Jellyfin items Kodi is missing",
    )
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    args = parse_args(argv)
    overrides: dict[str, object] = {}
    if args.dry_run:
        overrides["dry_run"] = True
    if args.log_level:
        overrides["log_level"] = args.log_level
    if args.kodi_clean or args.kodi_scan:
        actions = []
        if args.kodi_clean:
            actions.append(MAINTENANCE_CLEAN)
        if args.kodi_scan:
            actions.append(MAINTENANCE_SCAN)
        overrides["kodi_maintenance"] = "_and_".join(actions)
    if args.kodi_mirror:
        overrides["kodi_maintenance"] = MAINTENANCE_MIRROR

    try:
        config = load_config(args.config, overrides=overrides)
    except ConfigError as exc:
        print(f"configuration error: {exc}", file=sys.stderr)
        return 2

    logging.basicConfig(
        level=getattr(logging, config.log_level, logging.INFO),
        format="%(asctime)s %(levelname)-8s %(name)s: %(message)s",
        stream=sys.stdout,
    )

    LOGGER.info(
        "starting sync: kodi=%s jellyfin=%s user=%s poll_interval=%ss "
        "dry_run=%s timezone=%s resume_threshold=%ss kodi_maintenance=%s",
        config.kodi_url,
        config.jellyfin_url,
        config.jellyfin_user,
        config.poll_interval_sec,
        config.dry_run,
        config.timezone,
        config.resume_threshold_sec,
        config.kodi_maintenance,
    )

    service = SyncService(config)
    try:
        if args.once:
            service.run_cycle()
            return 0
        stop_event = threading.Event()
        install_signal_handlers(stop_event)
        run_forever(service, stop_event)
        return 0
    finally:
        service.close()


if __name__ == "__main__":
    raise SystemExit(main())

