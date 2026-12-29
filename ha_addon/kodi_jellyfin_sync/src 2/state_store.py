"""SQLite state store plus the three-way diff engine.

The store remembers the state both libraries agreed on during the previous
sync.  Without that baseline it is impossible to tell whether
"Kodi watched / Jellyfin unwatched" means *the user just watched it on Kodi*
or *the user deliberately marked it unwatched in Jellyfin*.
"""
from __future__ import annotations

import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable

from .models import Decision, JELLYFIN, KODI, MatchPair, MediaItem, PreviousState
from .timeutil import parse_jellyfin_datetime

_SCHEMA = """
CREATE TABLE IF NOT EXISTS sync_state (
    canonical_key   TEXT PRIMARY KEY,
    media_type      TEXT NOT NULL,
    kodi_id         TEXT,
    jellyfin_id     TEXT,
    played          INTEGER NOT NULL,
    position_sec    REAL NOT NULL,
    last_played_utc TEXT,
    updated_at      TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""

_UPSERT = """
INSERT INTO sync_state (
    canonical_key, media_type, kodi_id, jellyfin_id,
    played, position_sec, last_played_utc, updated_at
) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
ON CONFLICT(canonical_key) DO UPDATE SET
    media_type      = excluded.media_type,
    kodi_id         = excluded.kodi_id,
    jellyfin_id     = excluded.jellyfin_id,
    played          = excluded.played,
    position_sec    = excluded.position_sec,
    last_played_utc = excluded.last_played_utc,
    updated_at      = excluded.updated_at
"""


class StateStore:
    """Tiny SQLite store keyed by canonical item key."""

    def __init__(self, path: str | Path):
        self.path = str(path)
        if self.path != ":memory:":
            Path(self.path).expanduser().parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(self.path, timeout=30.0)
        self._conn.row_factory = sqlite3.Row
        if self.path != ":memory:":
            self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.executescript(_SCHEMA)
        self._conn.commit()

    # ------------------------------------------------------------------ reads
    def get(self, key: str) -> PreviousState | None:
        row = self._conn.execute(
            "SELECT played, position_sec, last_played_utc, updated_at "
            "FROM sync_state WHERE canonical_key = ?",
            (key,),
        ).fetchone()
        if row is None:
            return None
        return PreviousState(
            played=bool(row["played"]),
            position_sec=float(row["position_sec"]),
            last_played=parse_jellyfin_datetime(row["last_played_utc"]),
            updated_at=parse_jellyfin_datetime(row["updated_at"]),
        )

    def find(self, keys: Iterable[str]) -> tuple[str, PreviousState] | None:
        """Return ``(stored_key, state)`` for the first key that has a record."""
        for key in keys:
            state = self.get(key)
            if state is not None:
                return key, state
        return None

    def count(self) -> int:
        row = self._conn.execute("SELECT COUNT(*) AS total FROM sync_state").fetchone()
        return int(row["total"]) if row is not None else 0

    def get_meta(self, key: str) -> str | None:
        """Read a service level flag (not per media item)."""
        row = self._conn.execute(
            "SELECT value FROM meta WHERE key = ?", (key,)
        ).fetchone()
        return None if row is None else str(row["value"])

    def set_meta(self, key: str, value: str) -> None:
        """Store a service level flag, e.g. the last applied maintenance action."""
        self._conn.execute(
            "INSERT INTO meta (key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, str(value)),
        )
        self._conn.commit()

    # ----------------------------------------------------------------- writes
    def record(
        self,
        key: str,
        *,
        media_type: str,
        kodi_id: str | None,
        jellyfin_id: str | None,
        played: bool,
        position_sec: float,
        last_played: datetime | None,
        migrate_from: str | None = None,
    ) -> None:
        """Store the agreed state, optionally renaming an older key."""
        now = datetime.now(timezone.utc)
        self._conn.execute(
            _UPSERT,
            (
                key,
                media_type,
                kodi_id,
                jellyfin_id,
                1 if played else 0,
                float(position_sec),
                last_played.astimezone(timezone.utc).isoformat() if last_played else None,
                now.isoformat(),
            ),
        )
        if migrate_from and migrate_from != key:
            self._conn.execute(
                "DELETE FROM sync_state WHERE canonical_key = ?", (migrate_from,)
            )
        self._conn.commit()

    def close(self) -> None:
        self._conn.close()

    def __enter__(self) -> "StateStore":
        return self

    def __exit__(self, *_exc_info) -> None:
        self.close()


# --------------------------------------------------------------------------
# Three-way diff engine
# --------------------------------------------------------------------------
def decide(
    pair: MatchPair,
    previous: PreviousState | None,
    *,
    resume_threshold_sec: float = 15.0,
    tie_break: str = JELLYFIN,
) -> Decision:
    """Compare Kodi, Jellyfin and the last synced state and pick the winner.

    * only Kodi changed      -> Kodi wins, Jellyfin is updated
    * only Jellyfin changed  -> Jellyfin wins, Kodi is updated
    * both changed / first sync -> the most recent ``lastplayed`` wins
    """
    kodi = pair.kodi
    jellyfin = pair.jellyfin
    threshold = float(resume_threshold_sec)

    if previous is None:
        kodi_changed = True
        jellyfin_changed = True
    else:
        kodi_changed = _changed(kodi, previous, threshold)
        jellyfin_changed = _changed(jellyfin, previous, threshold)

    if not kodi_changed and not jellyfin_changed and _agree(kodi, jellyfin, threshold):
        return Decision(
            key=pair.key,
            reason="unchanged since last sync",
            played=kodi.played,
            position_sec=0.0 if kodi.played else kodi.position_sec,
            last_played=kodi.last_played if kodi.played else None,
            targets=(),
        )

    if previous is None:
        winner, reason = _newest(kodi, jellyfin, tie_break)
        reason = f"first sync, {reason}"
    elif kodi_changed and not jellyfin_changed:
        winner, reason = kodi, "kodi changed"
    elif jellyfin_changed and not kodi_changed:
        winner, reason = jellyfin, "jellyfin changed"
    else:
        winner, reason = _newest(kodi, jellyfin, tie_break)
        reason = f"conflict, {reason}"

    played = winner.played
    position = 0.0 if played else round(winner.position_sec, 3)
    last_played = winner.last_played if played else None

    targets = tuple(
        side.source
        for side in (kodi, jellyfin)
        if _needs_update(side, played, position, threshold)
    )
    return Decision(
        key=pair.key,
        reason=reason,
        played=played,
        position_sec=position,
        last_played=last_played,
        targets=targets,
    )


def _changed(item: MediaItem, previous: PreviousState, threshold: float) -> bool:
    if item.played != previous.played:
        return True
    return abs(item.position_sec - previous.position_sec) > threshold


def _agree(kodi: MediaItem, jellyfin: MediaItem, threshold: float) -> bool:
    if kodi.played != jellyfin.played:
        return False
    if kodi.played:
        return True
    return abs(kodi.position_sec - jellyfin.position_sec) <= threshold


def _needs_update(
    side: MediaItem, played: bool, position_sec: float, threshold: float
) -> bool:
    if side.played != played:
        return True
    if played:
        # Finished items must never keep a resume point.
        return side.position_sec > 0
    return abs(side.position_sec - position_sec) > threshold


def _newest(kodi: MediaItem, jellyfin: MediaItem, tie_break: str) -> tuple[MediaItem, str]:
    kodi_ts = kodi.last_played
    jellyfin_ts = jellyfin.last_played

    if kodi_ts and jellyfin_ts:
        if kodi_ts > jellyfin_ts:
            return kodi, "kodi is more recent"
        if jellyfin_ts > kodi_ts:
            return jellyfin, "jellyfin is more recent"
    elif kodi_ts:
        return kodi, "only kodi has a last-played timestamp"
    elif jellyfin_ts:
        return jellyfin, "only jellyfin has a last-played timestamp"

    if kodi.played != jellyfin.played:
        # Never lose a watched state when there is no timestamp to arbitrate.
        return (kodi if kodi.played else jellyfin), "no timestamps, keeping the played side"
    if tie_break == KODI:
        return kodi, "tie-break favours kodi"
    return jellyfin, "tie-break favours jellyfin"
