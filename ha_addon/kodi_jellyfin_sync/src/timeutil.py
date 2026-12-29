"""Timezone helpers shared by the Kodi and Jellyfin clients.

Kodi reports ``lastplayed`` as a naive ``"YYYY-MM-DD HH:MM:SS"`` string in the
*local* time of the device running Kodi (the OSMC Vero V), while Jellyfin
returns ``LastPlayedDate`` as an ISO-8601 UTC string.  Everything inside the
sync service is handled as timezone-aware UTC ``datetime`` objects and only
converted back to local time when talking to Kodi.
"""
from __future__ import annotations

import re
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

KODI_DATETIME_FORMAT = "%Y-%m-%d %H:%M:%S"
JELLYFIN_DATETIME_FORMAT = "%Y-%m-%dT%H:%M:%SZ"

#: Jellyfin measures playback positions in 100-nanosecond ticks.
TICKS_PER_SECOND = 10_000_000

#: Jellyfin/.NET emits 7 fractional digits, Python only understands 6.
_FRACTION_RE = re.compile(r"(\.\d{6})\d+")


def parse_kodi_datetime(value: object, tz: ZoneInfo) -> datetime | None:
    """Parse a Kodi ``lastplayed`` value into an aware UTC datetime.

    ``None``/empty strings and Kodi's "never played" zero dates (1899-12-31)
    are returned as ``None``.
    """
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None

    normalized = text.replace("T", " ")
    try:
        parsed = datetime.strptime(normalized, KODI_DATETIME_FORMAT)
    except ValueError:
        try:
            parsed = datetime.fromisoformat(normalized.replace(" ", "T"))
        except ValueError as exc:
            raise ValueError(f"unrecognised Kodi timestamp: {value!r}") from exc
        if parsed.tzinfo is not None:
            return parsed.astimezone(timezone.utc)

    if parsed.year <= 1900:
        return None
    return parsed.replace(tzinfo=tz).astimezone(timezone.utc)


def parse_jellyfin_datetime(value: object) -> datetime | None:
    """Parse a Jellyfin ISO-8601 timestamp (UTC) into an aware UTC datetime."""
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None

    if text.endswith(("Z", "z")):
        text = f"{text[:-1]}+00:00"
    text = _FRACTION_RE.sub(r"\1", text)
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError as exc:
        raise ValueError(f"unrecognised Jellyfin timestamp: {value!r}") from exc
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def format_kodi_datetime(value: datetime, tz: ZoneInfo) -> str:
    """Format an aware datetime as a Kodi ``lastplayed`` string (local time)."""
    return value.astimezone(tz).strftime(KODI_DATETIME_FORMAT)


def format_jellyfin_datetime(value: datetime) -> str:
    """Format an aware datetime as the UTC string expected by Jellyfin."""
    return value.astimezone(timezone.utc).strftime(JELLYFIN_DATETIME_FORMAT)


def ticks_to_seconds(ticks: object) -> float:
    """Convert Jellyfin playback ticks to seconds (``0.0`` for missing values)."""
    if ticks is None:
        return 0.0
    try:
        return float(int(ticks)) / TICKS_PER_SECOND
    except (TypeError, ValueError):
        return 0.0


def seconds_to_ticks(seconds: float) -> int:
    """Convert seconds to Jellyfin playback ticks."""
    return int(round(max(float(seconds), 0.0) * TICKS_PER_SECOND))
