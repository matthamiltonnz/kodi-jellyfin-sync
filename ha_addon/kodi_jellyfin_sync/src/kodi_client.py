"""JSON-RPC client for the Kodi Video Library (Kodi JSON-RPC API v13 / Kodi 20+)."""
from __future__ import annotations

import logging
from typing import Sequence
from zoneinfo import ZoneInfo

import requests

from .matcher import as_optional_int, episode_keys, movie_keys, normalize_provider_ids
from .models import KODI, MEDIA_EPISODE, MEDIA_MOVIE, MediaItem
from .timeutil import parse_kodi_datetime

LOGGER = logging.getLogger(__name__)

MOVIE_PROPERTIES = [
    "title",
    "playcount",
    "lastplayed",
    "resume",
    "uniqueid",
    "runtime",
    "file",
]
EPISODE_PROPERTIES = [
    "title",
    "playcount",
    "lastplayed",
    "resume",
    "uniqueid",
    "runtime",
    "file",
    "tvshowid",
    "showtitle",
    "season",
    "episode",
]
TVSHOW_PROPERTIES = ["title", "uniqueid", "file"]
ACTIVE_ITEM_PROPERTIES = [
    "uniqueid",
    "tvshowid",
    "showtitle",
    "season",
    "episode",
    "file",
    "title",
]


SONG_PROPERTIES = [
    "title",
    "artist",
    "albumartist",
    "album",
    "track",
    "duration",
    "playcount",
    "lastplayed",
    "file",
]


class KodiUnavailable(RuntimeError):
    """Kodi could not be reached (Vero V asleep, powered off, wrong URL...)."""


class KodiError(RuntimeError):
    """Kodi answered with a JSON-RPC error object."""


class KodiClient:
    """Thin wrapper around the Kodi JSON-RPC endpoint."""

    def __init__(
        self,
        url: str,
        username: str | None = None,
        password: str | None = None,
        timeout: float = 20.0,
    ) -> None:
        base = url.rstrip("/")
        if not base.endswith("/jsonrpc"):
            base = f"{base}/jsonrpc"
        self._url = base
        self._auth = (username, password) if username else None
        self._timeout = timeout
        self._session = requests.Session()

    # ------------------------------------------------------------- transport
    def _rpc(
        self,
        method: str,
        params: dict | None = None,
        *,
        timeout: float | None = None,
    ):
        payload: dict = {"jsonrpc": "2.0", "method": method, "id": 1}
        if params is not None:
            payload["params"] = params

        try:
            response = self._session.post(
                self._url,
                json=payload,
                auth=self._auth,
                timeout=timeout or self._timeout,
            )
        except requests.RequestException as exc:
            raise KodiUnavailable(f"{self._url}: {exc}") from exc

        if response.status_code in (401, 403):
            raise KodiUnavailable(
                f"{self._url}: authentication failed (HTTP {response.status_code})"
            )
        try:
            body = response.json()
        except ValueError as exc:
            raise KodiUnavailable(
                f"{self._url}: invalid JSON response (HTTP {response.status_code})"
            ) from exc

        error = body.get("error")
        if error:
            raise KodiError(
                f"{method} failed: {error.get('message')} (code {error.get('code')})"
            )
        return body.get("result") or {}

    # ----------------------------------------------------------- library reads
    def get_movies(self) -> list[dict]:
        result = self._rpc("VideoLibrary.GetMovies", {"properties": MOVIE_PROPERTIES})
        return list(result.get("movies") or [])

    def get_tvshows(self) -> list[dict]:
        result = self._rpc("VideoLibrary.GetTVShows", {"properties": TVSHOW_PROPERTIES})
        return list(result.get("tvshows") or [])

    def get_episodes(self) -> list[dict]:
        result = self._rpc("VideoLibrary.GetEpisodes", {"properties": EPISODE_PROPERTIES})
        return list(result.get("episodes") or [])

    def get_songs(self) -> list[dict]:
        result = self._rpc("AudioLibrary.GetSongs", {"properties": SONG_PROPERTIES})
        return list(result.get("songs") or [])

    def get_sources(self, media: str = "video") -> list[dict]:
        """Kodi's configured sources for ``media`` (``video``, ``music``, ...)."""
        result = self._rpc("Files.GetSources", {"media": media})
        return list(result.get("sources") or [])

    def get_active_playback(self) -> list[dict]:
        """Return the raw Kodi items currently being played (empty when idle)."""
        try:
            players = self._rpc("Player.GetActivePlayers", {})
        except KodiError as exc:
            LOGGER.debug("Player.GetActivePlayers failed: %s", exc)
            return []

        items: list[dict] = []
        for player in players or []:
            player_id = player.get("playerid")
            if player_id is None:
                continue
            try:
                result = self._rpc(
                    "Player.GetItem",
                    {"playerid": player_id, "properties": ACTIVE_ITEM_PROPERTIES},
                )
            except KodiError as exc:
                LOGGER.debug("Player.GetItem failed for player %s: %s", player_id, exc)
                continue
            item = result.get("item") or {}
            if item:
                items.append(item)
        return items

    # ---------------------------------------------------------- library writes
    def set_movie_details(
        self,
        movieid: int,
        *,
        playcount: int,
        lastplayed: str | None = None,
        resume: dict | None = None,
    ) -> None:
        params: dict = {"movieid": int(movieid), "playcount": int(playcount)}
        if lastplayed is not None:
            params["lastplayed"] = lastplayed
        if resume is not None:
            params["resume"] = resume
        self._rpc("VideoLibrary.SetMovieDetails", params)

    def set_episode_details(
        self,
        episodeid: int,
        *,
        playcount: int,
        lastplayed: str | None = None,
        resume: dict | None = None,
    ) -> None:
        params: dict = {"episodeid": int(episodeid), "playcount": int(playcount)}
        if lastplayed is not None:
            params["lastplayed"] = lastplayed
        if resume is not None:
            params["resume"] = resume
        self._rpc("VideoLibrary.SetEpisodeDetails", params)

    def set_song_details(
        self,
        songid: int,
        *,
        playcount: int,
        lastplayed: str | None = None,
    ) -> None:
        params: dict = {"songid": int(songid), "playcount": int(playcount)}
        if lastplayed is not None:
            params["lastplayed"] = lastplayed
        self._rpc("AudioLibrary.SetSongDetails", params)

    def clean_video_library(self, *, timeout: float = 600.0) -> str:
        """Ask Kodi to clean the video library (drop entries whose files are gone).

        Kodi indexes files by name, so a renamed or moved file leaves the old
        entry behind until the library is cleaned.

        ``VideoLibrary.Clean`` only *queues* the built-in: the call returns as
        soon as Kodi accepted it, and Kodi silently drops the request when a
        scan is already running ("CleanLibrary is not possible while scanning
        or cleaning").  Use :meth:`library_totals` to wait for the queue to
        settle and confirm the clean actually happened.
        """
        result = self._rpc(
            "VideoLibrary.Clean", {"showdialogs": False}, timeout=timeout
        )
        return str(result) if result else "OK"

    def scan_video_library(
        self, directory: str | None = None, *, timeout: float = 1800.0
    ) -> str:
        """Ask Kodi to scan for new, renamed or moved video files.

        Like :meth:`clean_video_library` this only queues a built-in and returns
        as soon as Kodi accepted it; a scan of a large NFS source keeps running
        in the background for a long time.  :meth:`library_totals` shows when
        the queue has settled.
        """
        params: dict = {"showdialogs": False}
        if directory:
            params["directory"] = directory
        result = self._rpc("VideoLibrary.Scan", params, timeout=timeout)
        return str(result) if result else "OK"

    def library_totals(self) -> tuple[int, int]:
        """``(movies, episodes)`` in Kodi's video library, as cheaply as possible.

        Only ``limits`` is requested (``end = 1``), so this costs almost
        nothing and can be polled while Kodi works through a clean or a scan:
        the numbers move as Kodi adds or drops entries.
        """
        movies = self._rpc("VideoLibrary.GetMovies", {"limits": {"start": 0, "end": 1}})
        episodes = self._rpc(
            "VideoLibrary.GetEpisodes", {"limits": {"start": 0, "end": 1}}
        )
        return (
            int((movies.get("limits") or {}).get("total") or 0),
            int((episodes.get("limits") or {}).get("total") or 0),
        )


# ---------------------------------------------------------------- conversions
def series_provider_map(raw_tvshows: Sequence[dict]) -> dict[str, dict[str, str]]:
    """Map ``tvshowid`` -> normalized show provider IDs."""
    mapping: dict[str, dict[str, str]] = {}
    for show in raw_tvshows:
        show_id = show.get("tvshowid")
        if show_id is None:
            continue
        mapping[str(show_id)] = normalize_provider_ids(show.get("uniqueid"))
    return mapping


def movie_from_raw(raw: dict, tz: ZoneInfo) -> MediaItem:
    """Convert a ``VideoLibrary.GetMovies`` entry into a :class:`MediaItem`."""
    resume = raw.get("resume") or {}
    playcount = int(raw.get("playcount") or 0)
    runtime = float(raw.get("runtime") or 0.0) * 60.0
    return MediaItem(
        source=KODI,
        item_id=str(raw.get("movieid")),
        media_type=MEDIA_MOVIE,
        title=str(raw.get("title") or ""),
        keys=movie_keys(normalize_provider_ids(raw.get("uniqueid"))),
        played=playcount > 0,
        position_sec=float(resume.get("position") or 0.0),
        total_sec=float(resume.get("total") or runtime),
        last_played=parse_kodi_datetime(raw.get("lastplayed"), tz),
        path=str(raw.get("file") or ""),
    )


def episode_from_raw(
    raw: dict, series_provider_ids: dict[str, str], tz: ZoneInfo
) -> MediaItem:
    """Convert a ``VideoLibrary.GetEpisodes`` entry into a :class:`MediaItem`."""
    resume = raw.get("resume") or {}
    playcount = int(raw.get("playcount") or 0)
    runtime = float(raw.get("runtime") or 0.0) * 60.0
    season = as_optional_int(raw.get("season"))
    episode = as_optional_int(raw.get("episode"))
    return MediaItem(
        source=KODI,
        item_id=str(raw.get("episodeid")),
        media_type=MEDIA_EPISODE,
        title=str(raw.get("title") or ""),
        keys=episode_keys(
            normalize_provider_ids(raw.get("uniqueid")),
            series_provider_ids,
            season,
            episode,
        ),
        played=playcount > 0,
        position_sec=float(resume.get("position") or 0.0),
        total_sec=float(resume.get("total") or runtime),
        last_played=parse_kodi_datetime(raw.get("lastplayed"), tz),
        path=str(raw.get("file") or ""),
        show_title=str(raw.get("showtitle") or ""),
        season=season,
        episode=episode,
    )
