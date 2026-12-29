"""Song play-state sync between Kodi and Jellyfin.

Music carries no resume position: a track is either played or it is not, so the
video diff engine collapses to a single flag here.  Songs are paired on
normalised metadata (album artist / album / title) with a file-name fallback,
and the three-way baseline is kept in its own SQLite file next to the video
state DB so an unbalanced music library can never disturb the video sync.

Only the played flag (and, where the API allows it, the play timestamp) is
synchronised.  Kodi play counts are written as 0 or 1, exactly like the video
side, because Jellyfin offers no way to set an arbitrary play count.
"""
from __future__ import annotations

import logging
import posixpath
import re
import sqlite3
import unicodedata
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable, Sequence
from zoneinfo import ZoneInfo

from .config import Config
from .jellyfin_client import JellyfinClient, JellyfinError, JellyfinUnavailable
from .kodi_client import KodiClient, KodiError, KodiUnavailable
from .models import JELLYFIN, KODI, MEDIA_SONG, MediaItem
from .timeutil import (
    format_jellyfin_datetime,
    format_kodi_datetime,
    parse_jellyfin_datetime,
    parse_kodi_datetime,
    ticks_to_seconds,
)

LOGGER = logging.getLogger(__name__)

MUSIC_STATE_FILENAME = "music_state.db"

_FEATURE_BRACKETS = re.compile(
    r"[\(\[]\s*(?:feat|ft|with|prod|remaster(?:ed)?|radio edit|single version)[^\)\]]*[\)\]]",
    re.IGNORECASE,
)
_NON_ALNUM = re.compile(r"[^0-9a-z]+")


def normalize_music_text(value: object) -> str:
    """Case, accent and punctuation insensitive form of a music tag."""
    text = unicodedata.normalize("NFKD", str(value or ""))
    text = "".join(char for char in text if not unicodedata.combining(char))
    text = _FEATURE_BRACKETS.sub(" ", text.casefold())
    return _NON_ALNUM.sub(" ", text).strip()


def first_tag(value: object) -> str:
    """First non-empty entry of a Kodi tag list (or the value itself)."""
    if isinstance(value, (list, tuple)):
        for entry in value:
            text = str(entry or "").strip()
            if text:
                return text
        return ""
    return str(value or "").strip()


def track_keys(
    *,
    artist: object,
    album: object,
    title: object,
    path: object,
    item_id: object = "",
) -> tuple[str, ...]:
    """Matching keys for a song: normalised metadata first, file name second."""
    artist_norm = normalize_music_text(first_tag(artist))
    album_norm = normalize_music_text(first_tag(album))
    title_norm = normalize_music_text(title)
    keys: list[str] = []
    if artist_norm or title_norm:
        keys.append(f"song:{artist_norm}|{album_norm}|{title_norm}")
    name = posixpath.basename(str(path or "").replace("\\", "/")).strip().casefold()
    if name:
        keys.append(f"file:{name}")
    if not keys:
        keys.append(f"ref:{item_id}")
    return tuple(keys)


def track_from_kodi_raw(raw: dict, tz: ZoneInfo) -> MediaItem:
    """Convert an ``AudioLibrary.GetSongs`` entry into a :class:`MediaItem`."""
    playcount = int(raw.get("playcount") or 0)
    artist = first_tag(raw.get("albumartist")) or first_tag(raw.get("artist"))
    return MediaItem(
        source=KODI,
        item_id=str(raw.get("songid")),
        media_type=MEDIA_SONG,
        title=str(raw.get("title") or raw.get("label") or ""),
        keys=track_keys(
            artist=artist,
            album=raw.get("album"),
            title=raw.get("title"),
            path=raw.get("file"),
            item_id=raw.get("songid"),
        ),
        played=playcount > 0,
        position_sec=0.0,
        total_sec=float(raw.get("duration") or 0.0),
        last_played=parse_kodi_datetime(raw.get("lastplayed"), tz),
        path=str(raw.get("file") or ""),
    )



def track_from_jellyfin_raw(raw: dict) -> MediaItem:
    """Convert a Jellyfin ``Audio`` item into a :class:`MediaItem`."""
    user_data = raw.get("UserData") or {}
    playcount = int(user_data.get("PlayCount") or 0)
    artist = first_tag(raw.get("AlbumArtist")) or first_tag(raw.get("Artists"))
    return MediaItem(
        source=JELLYFIN,
        item_id=str(raw.get("Id")),
        media_type=MEDIA_SONG,
        title=str(raw.get("Name") or ""),
        keys=track_keys(
            artist=artist,
            album=raw.get("Album"),
            title=raw.get("Name"),
            path=raw.get("Path"),
            item_id=raw.get("Id"),
        ),
        played=bool(user_data.get("Played")) or playcount > 0,
        position_sec=0.0,
        total_sec=ticks_to_seconds(raw.get("RunTimeTicks")),
        last_played=parse_jellyfin_datetime(user_data.get("LastPlayedDate")),
        path=str(raw.get("Path") or ""),
    )


@dataclass(frozen=True)
class TrackPair:
    """A Kodi song and the Jellyfin audio item that describe the same track."""

    key: str
    kodi: MediaItem
    jellyfin: MediaItem


@dataclass
class MusicMatchStats:
    matched: int = 0
    matched_by_filename: int = 0
    unmatched_kodi: int = 0
    unmatched_jellyfin: int = 0


@dataclass(frozen=True)
class TrackBaseline:
    """What the two sides last agreed on for a paired track."""

    played: bool
    last_played: datetime | None = None
    updated_at: datetime | None = None


@dataclass(frozen=True)
class TrackDecision:
    key: str
    reason: str
    played: bool
    target: str | None
    last_played: datetime | None = None


@dataclass
class MusicStats:
    matched: int = 0
    pushed_to_kodi: int = 0
    pushed_to_jellyfin: int = 0
    unchanged: int = 0
    skipped_active: int = 0
    failures: int = 0
    unmatched_kodi: int = 0
    unmatched_jellyfin: int = 0



def _sort_key(item: MediaItem) -> tuple[str, str]:
    return (normalize_music_text(item.path), item.item_id)


def _group_by_prefix(
    tracks: Iterable[MediaItem], prefix: str
) -> dict[str, list[MediaItem]]:
    groups: dict[str, list[MediaItem]] = {}
    for item in tracks:
        for key in item.keys:
            if key.startswith(prefix):
                groups.setdefault(key, []).append(item)
                break
    return groups


def build_track_pairs(
    kodi_tracks: Sequence[MediaItem],
    jellyfin_tracks: Sequence[MediaItem],
) -> tuple[list[TrackPair], MusicMatchStats]:
    """Pair songs by metadata first, then pair the leftovers by file name.

    Several files can share one metadata key (a FLAC and an MP3 rip of the same
    track, say).  Both groups are sorted the same way and zipped, so the pairing
    -- and therefore the baseline key -- stays stable from cycle to cycle.
    """
    pairs: list[TrackPair] = []
    stats = MusicMatchStats()
    used_kodi: set[str] = set()
    used_jellyfin: set[str] = set()

    for prefix in ("song:", "file:"):
        kodi_groups = _group_by_prefix(
            (item for item in kodi_tracks if item.item_id not in used_kodi), prefix
        )
        jellyfin_groups = _group_by_prefix(
            (item for item in jellyfin_tracks if item.item_id not in used_jellyfin), prefix
        )
        for key in sorted(set(kodi_groups) & set(jellyfin_groups)):
            kodi_group = sorted(kodi_groups[key], key=_sort_key)
            jellyfin_group = sorted(jellyfin_groups[key], key=_sort_key)
            for position, (kodi_item, jellyfin_item) in enumerate(
                zip(kodi_group, jellyfin_group)
            ):
                suffix = "" if position == 0 else f"#{position + 1}"
                pairs.append(
                    TrackPair(
                        key=f"{key}{suffix}",
                        kodi=kodi_item,
                        jellyfin=jellyfin_item,
                    )
                )
                used_kodi.add(kodi_item.item_id)
                used_jellyfin.add(jellyfin_item.item_id)
                stats.matched += 1
                if prefix == "file:":
                    stats.matched_by_filename += 1

    stats.unmatched_kodi = len(kodi_tracks) - len(used_kodi)
    stats.unmatched_jellyfin = len(jellyfin_tracks) - len(used_jellyfin)
    return pairs, stats


def decide_track(
    pair: TrackPair,
    previous: TrackBaseline | None,
) -> TrackDecision:
    """Work out whether the played flag has to be pushed, and to which side.

    A boolean flag can never disagree with the baseline on both sides at once:
    when the two sides differ, exactly one of them has moved away from the last
    agreed value, so that side simply wins.  Without a baseline the two sides
    are merged rather than one being trusted, which keeps a first sync from
    unplaying a library that has history on the other side only.
    """
    kodi = pair.kodi
    jellyfin = pair.jellyfin
    if kodi.played == jellyfin.played:
        newest = None
        if kodi.played:
            newest = max(
                (value for value in (kodi.last_played, jellyfin.last_played) if value),
                default=None,
            )
        return TrackDecision(pair.key, "in sync", kodi.played, None, newest)

    if previous is None:
        if kodi.played:
            return TrackDecision(
                pair.key, "first sync, played in kodi", True, JELLYFIN, kodi.last_played
            )
        return TrackDecision(
            pair.key,
            "first sync, played in jellyfin",
            True,
            KODI,
            jellyfin.last_played,
        )

    if kodi.played != previous.played:
        return TrackDecision(
            pair.key, "changed in kodi", kodi.played, JELLYFIN, kodi.last_played
        )
    return TrackDecision(
        pair.key, "changed in jellyfin", jellyfin.played, KODI, jellyfin.last_played
    )


_SCHEMA = """
CREATE TABLE IF NOT EXISTS music_state (
    key TEXT PRIMARY KEY,
    kodi_id TEXT,
    jellyfin_id TEXT,
    played INTEGER NOT NULL,
    last_played TEXT,
    updated_at TEXT NOT NULL
)
"""

_UPSERT = """
INSERT INTO music_state (key, kodi_id, jellyfin_id, played, last_played, updated_at)
VALUES (?, ?, ?, ?, ?, ?)
ON CONFLICT(key) DO UPDATE SET
    kodi_id = excluded.kodi_id,
    jellyfin_id = excluded.jellyfin_id,
    played = excluded.played,
    last_played = excluded.last_played,
    updated_at = excluded.updated_at
"""


def music_state_path(state_db_path: str | Path) -> Path:
    """Location of the music baseline DB, sat next to the video state DB."""
    return Path(state_db_path).expanduser().with_name(MUSIC_STATE_FILENAME)


def _parse_stored_datetime(value: object) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


class MusicStateStore:
    """Last agreed play state for every paired song."""

    def __init__(self, path: str | Path) -> None:
        text = str(path)
        self._in_memory = text == ":memory:"
        self._path = Path(text)
        if not self._in_memory and str(self._path.parent) not in ("", "."):
            self._path.parent.mkdir(parents=True, exist_ok=True)
        self._connection = sqlite3.connect(
            ":memory:" if self._in_memory else self._path, timeout=30.0
        )
        self._connection.row_factory = sqlite3.Row
        self._connection.execute(_SCHEMA)
        self._connection.commit()

    def get(self, key: str) -> TrackBaseline | None:
        row = self._connection.execute(
            "SELECT played, last_played, updated_at FROM music_state WHERE key = ?",
            (key,),
        ).fetchone()
        if row is None:
            return None
        return TrackBaseline(
            played=bool(row["played"]),
            last_played=_parse_stored_datetime(row["last_played"]),
            updated_at=_parse_stored_datetime(row["updated_at"]),
        )

    def record(
        self,
        key: str,
        *,
        kodi_id: str | None,
        jellyfin_id: str | None,
        played: bool,
        last_played: datetime | None,
    ) -> None:
        now = datetime.now(timezone.utc)
        self._connection.execute(
            _UPSERT,
            (
                key,
                kodi_id,
                jellyfin_id,
                1 if played else 0,
                last_played.astimezone(timezone.utc).isoformat() if last_played else None,
                now.isoformat(),
            ),
        )
        self._connection.commit()

    def count(self) -> int:
        row = self._connection.execute("SELECT COUNT(*) FROM music_state").fetchone()
        return int(row[0]) if row else 0

    def close(self) -> None:
        self._connection.close()

    def __enter__(self) -> "MusicStateStore":
        return self

    def __exit__(self, *_exc_info: object) -> None:
        self.close()



class MusicSyncer:
    """Keeps the played flag of paired songs identical on both sides."""

    def __init__(
        self,
        config: Config,
        kodi: KodiClient,
        jellyfin: JellyfinClient,
        *,
        store: MusicStateStore | None = None,
        logger: logging.Logger | None = None,
    ) -> None:
        self.config = config
        self.kodi = kodi
        self.jellyfin = jellyfin
        self.store = (
            store
            if store is not None
            else MusicStateStore(music_state_path(config.state_db_path))
        )
        self._logger = logger or LOGGER
        self._coverage_logged = False

    def close(self) -> None:
        self.store.close()

    def sync(
        self,
        user_id: str,
        *,
        active_kodi_song_ids: Iterable[str] = (),
        active_jellyfin_ids: Iterable[str] = (),
    ) -> MusicStats:
        """Run one music cycle and return what changed."""
        stats = MusicStats()
        tz = self.config.timezone_info
        active_kodi = {str(item) for item in active_kodi_song_ids}
        active_jellyfin = {str(item) for item in active_jellyfin_ids}

        kodi_tracks = [track_from_kodi_raw(raw, tz) for raw in self.kodi.get_songs()]
        jellyfin_tracks = [
            track_from_jellyfin_raw(raw) for raw in self.jellyfin.get_audio(user_id)
        ]
        pairs, matching = build_track_pairs(kodi_tracks, jellyfin_tracks)
        stats.matched = matching.matched
        stats.unmatched_kodi = matching.unmatched_kodi
        stats.unmatched_jellyfin = matching.unmatched_jellyfin

        if not self._coverage_logged:
            self._log_coverage(len(kodi_tracks), len(jellyfin_tracks), matching)
            if self._logger.isEnabledFor(logging.DEBUG):
                self._log_unmatched(kodi_tracks, jellyfin_tracks, pairs)
            self._coverage_logged = True

        for pair in pairs:
            decision = decide_track(pair, self.store.get(pair.key))
            outcome = self._apply(
                pair, decision, stats, user_id, active_kodi, active_jellyfin
            )
            if outcome in ("unchanged", "pushed"):
                self.store.record(
                    pair.key,
                    kodi_id=pair.kodi.item_id,
                    jellyfin_id=pair.jellyfin.item_id,
                    played=decision.played,
                    last_played=decision.last_played,
                )

        self._logger.info(
            "music: matched=%d pushed_to_kodi=%d pushed_to_jellyfin=%d "
            "unchanged=%d active_skipped=%d failures=%d unmatched_kodi=%d "
            "unmatched_jellyfin=%d",
            stats.matched,
            stats.pushed_to_kodi,
            stats.pushed_to_jellyfin,
            stats.unchanged,
            stats.skipped_active,
            stats.failures,
            stats.unmatched_kodi,
            stats.unmatched_jellyfin,
        )
        return stats



    def _apply(
        self,
        pair: TrackPair,
        decision: TrackDecision,
        stats: MusicStats,
        user_id: str,
        active_kodi: set[str],
        active_jellyfin: set[str],
    ) -> str:
        if decision.target is None:
            stats.unchanged += 1
            return "unchanged"

        if self.config.dry_run:
            self._logger.info(
                "dry-run: would mark %s %s in %s (%s)",
                pair.kodi.display,
                "played" if decision.played else "unplayed",
                decision.target,
                decision.reason,
            )
            return "dry_run"

        try:
            if decision.target == KODI:
                if pair.kodi.item_id in active_kodi:
                    stats.skipped_active += 1
                    return "active"
                self.kodi.set_song_details(
                    int(pair.kodi.item_id),
                    playcount=1 if decision.played else 0,
                    lastplayed=self._kodi_lastplayed(decision),
                )
                stats.pushed_to_kodi += 1
            else:
                if pair.jellyfin.item_id in active_jellyfin:
                    stats.skipped_active += 1
                    return "active"
                if decision.played:
                    self.jellyfin.mark_played(
                        user_id, pair.jellyfin.item_id, self._jellyfin_lastplayed(decision)
                    )
                else:
                    self.jellyfin.mark_unplayed(user_id, pair.jellyfin.item_id)
                stats.pushed_to_jellyfin += 1
        except (KodiError, KodiUnavailable, JellyfinError, JellyfinUnavailable) as exc:
            self._logger.warning(
                "music: could not mark %s %s in %s: %s",
                pair.kodi.display,
                "played" if decision.played else "unplayed",
                decision.target,
                exc,
            )
            stats.failures += 1
            return "failed"
        return "pushed"

    def _kodi_lastplayed(self, decision: TrackDecision) -> str | None:
        if not decision.played or decision.last_played is None:
            return None
        return format_kodi_datetime(decision.last_played, self.config.timezone_info)

    def _jellyfin_lastplayed(self, decision: TrackDecision) -> str | None:
        if decision.last_played is None:
            return None
        return format_jellyfin_datetime(decision.last_played)

    def _log_coverage(
        self, kodi_total: int, jellyfin_total: int, matching: MusicMatchStats
    ) -> None:
        self._logger.info(
            "music library: kodi=%d jellyfin=%d matched=%d (by_filename=%d) "
            "unmatched_kodi=%d unmatched_jellyfin=%d",
            kodi_total,
            jellyfin_total,
            matching.matched,
            matching.matched_by_filename,
            matching.unmatched_kodi,
            matching.unmatched_jellyfin,
        )

    def _log_unmatched(
        self,
        kodi_tracks: Sequence[MediaItem],
        jellyfin_tracks: Sequence[MediaItem],
        pairs: Sequence[TrackPair],
    ) -> None:
        matched_kodi = {pair.kodi.item_id for pair in pairs}
        matched_jellyfin = {pair.jellyfin.item_id for pair in pairs}
        for label, tracks, matched in (
            ("kodi", kodi_tracks, matched_kodi),
            ("jellyfin", jellyfin_tracks, matched_jellyfin),
        ):
            leftovers = [item for item in tracks if item.item_id not in matched][:10]
            if leftovers:
                self._logger.debug(
                    "music: %s songs without a partner: %s",
                    label,
                    ", ".join(item.display for item in leftovers),
                )

