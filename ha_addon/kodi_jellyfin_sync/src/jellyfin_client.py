"""REST client for the Jellyfin API (Jellyfin 10.8 - 10.11 compatible)."""
from __future__ import annotations

import logging
from typing import Sequence

import requests

from .matcher import as_optional_int, episode_keys, movie_keys, normalize_provider_ids
from .models import JELLYFIN, MEDIA_EPISODE, MEDIA_MOVIE, MediaItem
from .timeutil import parse_jellyfin_datetime, ticks_to_seconds

LOGGER = logging.getLogger(__name__)

PAGE_SIZE = 500
ITEM_FIELDS = "ProviderIds,Path"


class JellyfinUnavailable(RuntimeError):
    """Jellyfin could not be reached."""


class JellyfinError(RuntimeError):
    """Jellyfin answered with an error status."""


class JellyfinNotFoundError(JellyfinError):
    """Jellyfin answered with HTTP 404 (used to fall back to newer routes)."""


class JellyfinClient:
    """Thin wrapper around the Jellyfin REST API."""

    def __init__(self, url: str, api_key: str, timeout: float = 20.0) -> None:
        self._url = url.rstrip("/")
        self._timeout = timeout
        self._session = requests.Session()
        self._session.headers.update(
            {
                "Authorization": f'MediaBrowser Token="{api_key}"',
                "X-Emby-Token": api_key,
                "Accept": "application/json",
            }
        )
        # Jellyfin 10.8 uses /Users/{userId}/... routes, 10.9+ / 12.x moved to
        # /Items?userId=... , /UserItems/... and /UserPlayedItems/...
        # The flag is flipped once the server tells us which style it speaks.
        self._prefer_modern = False
        self._sessions_unavailable = False

    # ------------------------------------------------------------- transport
    def _request(
        self,
        method: str,
        path: str,
        *,
        params: dict | None = None,
        json_body: dict | None = None,
    ):
        url = f"{self._url}{path}"
        try:
            response = self._session.request(
                method, url, params=params, json=json_body, timeout=self._timeout
            )
        except requests.RequestException as exc:
            raise JellyfinUnavailable(f"{url}: {exc}") from exc

        if response.status_code == 404:
            raise JellyfinNotFoundError(f"{method} {path} failed with HTTP 404")
        if response.status_code >= 400:
            detail = response.text[:200].strip()
            raise JellyfinError(
                f"{method} {path} failed with HTTP {response.status_code}: {detail}"
            )
        if response.status_code == 204 or not response.content:
            return None
        try:
            return response.json()
        except ValueError:
            return None

    def _request_with_fallback(
        self,
        method: str,
        attempts: Sequence[tuple[str, dict | None, bool]],
        *,
        json_body: dict | None = None,
    ):
        """Try candidate routes, retrying only on HTTP 404.

        ``attempts`` holds ``(path, params, is_modern)`` tuples.  Jellyfin 10.9+
        (and 12.x) dropped the user id from several ``/Users/{userId}/...``
        routes - ``PlayedItems`` became ``UserPlayedItems/{itemId}?userId=``,
        item ``UserData`` became ``UserItems/{itemId}/UserData?userId=`` and the
        library listing moved from ``/Users/{userId}/Items`` to ``/Items``.
        Older servers only know the legacy paths, so both are attempted and the
        winning style is remembered for subsequent calls.
        """
        ordered = sorted(attempts, key=lambda attempt: attempt[2] != self._prefer_modern)
        last_error: JellyfinNotFoundError | None = None
        for path, params, is_modern in ordered:
            try:
                result = self._request(method, path, params=params, json_body=json_body)
            except JellyfinNotFoundError as exc:
                last_error = exc
                continue
            if is_modern != self._prefer_modern:
                LOGGER.info(
                    "Jellyfin speaks the %s API (%s)",
                    "modern 10.9+/12.x" if is_modern else "legacy 10.8",
                    path,
                )
            self._prefer_modern = is_modern
            return result
        if last_error is not None:
            raise last_error
        return None

    # --------------------------------------------------------------- read API
    def get_user_id(self, username: str) -> str:
        users = self._request("GET", "/Users") or []
        for user in users:
            if str(user.get("Name", "")).casefold() == username.casefold():
                return str(user["Id"])
        available = ", ".join(sorted(str(user.get("Name")) for user in users)) or "<none>"
        raise JellyfinError(
            f"Jellyfin user {username!r} not found (available users: {available})"
        )

    def _get_items(
        self, user_id: str, include_types: str, fields: str = ITEM_FIELDS
    ) -> list[dict]:
        """Fetch every item of the given type, paging through the result set."""
        items: list[dict] = []
        start = 0
        while True:
            query = {
                "Recursive": "true",
                "IncludeItemTypes": include_types,
                "Fields": fields,
                "StartIndex": start,
                "Limit": PAGE_SIZE,
            }
            page = (
                self._request_with_fallback(
                    "GET",
                    [
                        (f"/Users/{user_id}/Items", query, False),
                        ("/Items", {**query, "userId": user_id}, True),
                    ],
                )
                or {}
            )
            batch = list(page.get("Items") or [])
            items.extend(batch)
            total = int(page.get("TotalRecordCount") or 0)
            start += len(batch)
            if not batch or start >= total:
                break
        return items

    def get_movies(self, user_id: str) -> list[dict]:
        return self._get_items(user_id, "Movie")

    def get_episodes(self, user_id: str) -> list[dict]:
        return self._get_items(user_id, "Episode")

    def get_series(self, user_id: str) -> list[dict]:
        return self._get_items(user_id, "Series")

    def get_audio(self, user_id: str) -> list[dict]:
        """Every song in the user's music libraries (Jellyfin ``Audio`` items)."""
        return self._get_items(user_id, "Audio")

    def get_library_folders(self) -> list[dict]:
        """The server's library folders, with their names and on-disk locations."""
        folders = self._request("GET", "/Library/VirtualFolders")
        return list(folders or [])

    def get_active_item_ids(self) -> set[str]:
        """Item IDs Jellyfin reports as currently playing (best effort).

        ``GET /Sessions`` needs user authentication; with a plain API key it
        answers 401/403 on some server versions (Jellyfin 12.x).  That is not
        fatal: Kodi's own active playback is still honoured and the item is
        simply not protected on the Jellyfin side while it plays there.
        """
        try:
            sessions = self._request("GET", "/Sessions") or []
        except JellyfinError as exc:
            if not self._sessions_unavailable:
                self._sessions_unavailable = True
                LOGGER.info(
                    "Jellyfin /Sessions unavailable with this API key (%s) - "
                    "relying on Kodi for active-playback detection",
                    exc,
                )
            return set()
        active: set[str] = set()
        for session in sessions:
            playing = session.get("NowPlayingItem") or {}
            item_id = playing.get("Id")
            if item_id:
                active.add(str(item_id))
        return active

    # -------------------------------------------------------------- write API
    def mark_played(
        self, user_id: str, item_id: str, date_played: str | None = None
    ) -> None:
        """``POST /Users/{userId}/PlayedItems/{itemId}`` (10.9+: ``/UserPlayedItems/{itemId}``)."""
        legacy_params = {"datePlayed": date_played} if date_played else None
        modern_params = {"userId": user_id, **(legacy_params or {})}
        self._request_with_fallback(
            "POST",
            [
                (f"/Users/{user_id}/PlayedItems/{item_id}", legacy_params, False),
                (f"/UserPlayedItems/{item_id}", modern_params, True),
            ],
        )

    def mark_unplayed(self, user_id: str, item_id: str) -> None:
        """``DELETE /Users/{userId}/PlayedItems/{itemId}``."""
        self._request_with_fallback(
            "DELETE",
            [
                (f"/Users/{user_id}/PlayedItems/{item_id}", None, False),
                (f"/UserPlayedItems/{item_id}", {"userId": user_id}, True),
            ],
        )

    def update_user_data(
        self, user_id: str, item_id: str, *, played: bool, position_ticks: int
    ) -> None:
        """Write ``Played`` / ``PlaybackPositionTicks`` directly via user data.

        Preferred over ``/Sessions/Playing/Progress`` for background sync
        because it does not require an active playback session.
        """
        body = {
            "Played": bool(played),
            "PlaybackPositionTicks": int(max(position_ticks, 0)),
        }
        self._request_with_fallback(
            "POST",
            [
                (f"/Users/{user_id}/Items/{item_id}/UserData", None, False),
                (f"/UserItems/{item_id}/UserData", {"userId": user_id}, True),
            ],
            json_body=body,
        )


# ---------------------------------------------------------------- conversions
def series_provider_map(raw_series: Sequence[dict]) -> dict[str, dict[str, str]]:
    """Map ``SeriesId`` -> normalized show provider IDs."""
    mapping: dict[str, dict[str, str]] = {}
    for series in raw_series:
        series_id = series.get("Id")
        if series_id is None:
            continue
        mapping[str(series_id)] = normalize_provider_ids(series.get("ProviderIds"))
    return mapping


def movie_from_raw(raw: dict) -> MediaItem:
    """Convert a Jellyfin ``Movie`` item into a :class:`MediaItem`."""
    user_data = raw.get("UserData") or {}
    return MediaItem(
        source=JELLYFIN,
        item_id=str(raw.get("Id")),
        media_type=MEDIA_MOVIE,
        title=str(raw.get("Name") or ""),
        keys=movie_keys(normalize_provider_ids(raw.get("ProviderIds"))),
        played=bool(user_data.get("Played")),
        position_sec=ticks_to_seconds(user_data.get("PlaybackPositionTicks")),
        total_sec=ticks_to_seconds(raw.get("RunTimeTicks")),
        last_played=parse_jellyfin_datetime(user_data.get("LastPlayedDate")),
        path=str(raw.get("Path") or ""),
    )


def episode_from_raw(raw: dict, series_provider_ids: dict[str, str]) -> MediaItem:
    """Convert a Jellyfin ``Episode`` item into a :class:`MediaItem`."""
    user_data = raw.get("UserData") or {}
    season = as_optional_int(raw.get("ParentIndexNumber"))
    episode = as_optional_int(raw.get("IndexNumber"))
    return MediaItem(
        source=JELLYFIN,
        item_id=str(raw.get("Id")),
        media_type=MEDIA_EPISODE,
        title=str(raw.get("Name") or ""),
        keys=episode_keys(
            normalize_provider_ids(raw.get("ProviderIds")),
            series_provider_ids,
            season,
            episode,
        ),
        played=bool(user_data.get("Played")),
        position_sec=ticks_to_seconds(user_data.get("PlaybackPositionTicks")),
        total_sec=ticks_to_seconds(raw.get("RunTimeTicks")),
        last_played=parse_jellyfin_datetime(user_data.get("LastPlayedDate")),
        path=str(raw.get("Path") or ""),
        show_title=str(raw.get("SeriesName") or ""),
        season=season,
        episode=episode,
    )
