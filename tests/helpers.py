"""Shared test helpers (item/pair factories)."""
from __future__ import annotations

from datetime import datetime, timezone

from src.models import JELLYFIN, KODI, MEDIA_MOVIE, MatchPair, MediaItem, PreviousState

UTC = timezone.utc


def utc(year: int, month: int, day: int, hour: int = 0, minute: int = 0, second: int = 0) -> datetime:
    return datetime(year, month, day, hour, minute, second, tzinfo=UTC)


def make_item(
    source: str,
    *,
    item_id: str | None = None,
    media_type: str = MEDIA_MOVIE,
    title: str = "Example",
    keys: tuple[str, ...] = ("tmdb:movie:603",),
    played: bool = False,
    position_sec: float = 0.0,
    total_sec: float = 7200.0,
    last_played: datetime | None = None,
    path: str = "",
) -> MediaItem:
    default_id = "1" if source == KODI else "jf-1"
    return MediaItem(
        source=source,
        item_id=item_id or default_id,
        media_type=media_type,
        title=title,
        keys=keys,
        played=played,
        position_sec=position_sec,
        total_sec=total_sec,
        last_played=last_played,
        path=path,
    )


def make_pair(
    *,
    key: str = "tmdb:movie:603",
    kodi: MediaItem | None = None,
    jellyfin: MediaItem | None = None,
) -> MatchPair:
    return MatchPair(
        key=key,
        kodi=kodi or make_item(KODI, item_id="42", keys=(key,)),
        jellyfin=jellyfin or make_item(JELLYFIN, item_id="movie-603", keys=(key,)),
    )


def previous(played: bool, position_sec: float = 0.0, last_played: datetime | None = None) -> PreviousState:
    return PreviousState(played=played, position_sec=position_sec, last_played=last_played)
