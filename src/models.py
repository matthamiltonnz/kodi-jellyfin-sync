"""Shared data models used by the sync service."""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime

KODI = "kodi"
JELLYFIN = "jellyfin"

MEDIA_MOVIE = "movie"
MEDIA_EPISODE = "episode"
MEDIA_SONG = "song"


@dataclass(frozen=True)
class LibraryMapping:
    """Maps a Jellyfin library folder to the Kodi source holding the same files.

    Jellyfin sees the files as ``/mnt/...`` paths, Kodi plays them over
    ``nfs://...``.  The mapping lets the matcher relate both sides
    (``jellyfin_path`` <-> ``kodi_source``), which is what makes it possible to
    disambiguate duplicate provider IDs and to fall back to file names.
    """

    jellyfin_library: str = ""
    jellyfin_path: str = ""
    kodi_source: str = ""


@dataclass(frozen=True)
class MediaItem:
    """Normalized view of a movie or episode coming from either library."""

    source: str
    item_id: str
    media_type: str
    title: str
    keys: tuple[str, ...]
    played: bool
    position_sec: float
    total_sec: float
    last_played: datetime | None = None
    #: Local file path (Jellyfin) or ``nfs://`` URL (Kodi); diagnostics only.
    path: str = ""
    show_title: str = ""
    season: int | None = None
    episode: int | None = None

    @property
    def display(self) -> str:
        """Human readable label used in log lines."""
        if self.media_type == MEDIA_EPISODE:
            tag = ""
            if self.season is not None and self.episode is not None:
                tag = f" S{self.season:02d}E{self.episode:02d}"
            show = f"{self.show_title}{tag}: " if self.show_title else ""
            return f"{show}{self.title}"
        return self.title


@dataclass(frozen=True)
class MatchPair:
    """A Kodi item paired with its Jellyfin counterpart."""

    key: str
    kodi: MediaItem
    jellyfin: MediaItem
    #: True when this Kodi item is an extra copy of a title that is already
    #: paired (Kodi holds several files for the same film/show); the pair then
    #: shares the Jellyfin item but keeps its own state key.
    duplicate: bool = False


@dataclass(frozen=True)
class PreviousState:
    """The state both libraries agreed on during the previous sync."""

    played: bool
    position_sec: float
    last_played: datetime | None = None
    updated_at: datetime | None = None


@dataclass(frozen=True)
class Decision:
    """Outcome of the three-way diff for a single matched pair."""

    key: str
    reason: str
    played: bool
    position_sec: float
    last_played: datetime | None = None
    targets: tuple[str, ...] = field(default_factory=tuple)

    @property
    def is_noop(self) -> bool:
        """True when neither library needs to be written to."""
        return not self.targets
