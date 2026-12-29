"""Provider-ID normalization and library matching.

Media is matched **only** by external metadata provider IDs (TMDB / TVDB /
IMDb) plus season/episode numbers - never by file path, because Kodi plays
from ``nfs://`` URLs while Jellyfin indexes the very same files from
``/mnt/...`` filesystem paths.

Canonical key shape (the key is also the primary key of the state store):

* movie  : ``tmdb:movie:{id}`` -> ``imdb:movie:{id}``
* episode: ``tvdb:episode:{id}`` -> ``tmdb:episode:{id}``
           -> ``tmdb:show:{id}:S01E02`` -> ``tvdb:show:{id}:S01E02``
           -> ``imdb:show:{id}:S01E02``
"""
from __future__ import annotations

import re
from collections import defaultdict
from dataclasses import dataclass
from typing import Mapping, Sequence

from .models import MatchPair, MediaItem

_PROVIDER_ALIASES = {
    "tmdb": "tmdb",
    "themoviedb": "tmdb",
    "imdb": "imdb",
    "tvdb": "tvdb",
    "thetvdb": "tvdb",
    "tvrage": "tvrage",
    "anidb": "anidb",
}


def normalize_provider_id(value: object) -> str | None:
    """Normalize a single provider ID (strip padding, leading zeros, case)."""
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    if text.lower().startswith("tt"):
        digits = re.sub(r"\D", "", text)
        return f"tt{digits}" if digits else None
    digits = re.sub(r"\D", "", text)
    if digits:
        return str(int(digits))
    return text.lower()


def normalize_provider_ids(raw: Mapping[str, object] | None) -> dict[str, str]:
    """Normalize a provider-ID mapping (Kodi ``uniqueid`` / Jellyfin ``ProviderIds``).

    Jellyfin uses PascalCase keys (``Tmdb``, ``Imdb``, ``Tvdb``) and Kodi uses
    lowercase keys (``tmdb``, ``imdb``, ``tvdb``); both are folded to the same
    canonical lowercase provider names.
    """
    normalized: dict[str, str] = {}
    for key, value in (raw or {}).items():
        alias = _PROVIDER_ALIASES.get(str(key).strip().lower().replace(" ", ""))
        if alias is None:
            continue
        provider_id = normalize_provider_id(value)
        if provider_id:
            normalized[alias] = provider_id
    return normalized


def movie_keys(provider_ids: Mapping[str, str]) -> tuple[str, ...]:
    """Canonical keys for a movie, most trusted key first."""
    keys: list[str] = []
    if provider_ids.get("tmdb"):
        keys.append(f"tmdb:movie:{provider_ids['tmdb']}")
    if provider_ids.get("imdb"):
        keys.append(f"imdb:movie:{provider_ids['imdb']}")
    return tuple(keys)


def episode_keys(
    provider_ids: Mapping[str, str],
    series_provider_ids: Mapping[str, str] | None,
    season: int | None,
    episode: int | None,
) -> tuple[str, ...]:
    """Canonical keys for an episode, most trusted key first.

    Episode level provider IDs are used when present, otherwise the match
    falls back to a composite ``show + season + episode`` key built from the
    parent show's provider IDs.
    """
    keys: list[str] = []
    if provider_ids.get("tvdb"):
        keys.append(f"tvdb:episode:{provider_ids['tvdb']}")
    if provider_ids.get("tmdb"):
        keys.append(f"tmdb:episode:{provider_ids['tmdb']}")

    show = series_provider_ids or {}
    if season is not None and episode is not None and season >= 0 and episode >= 0:
        tag = f"S{season:02d}E{episode:02d}"
        if show.get("tmdb"):
            keys.append(f"tmdb:show:{show['tmdb']}:{tag}")
        if show.get("tvdb"):
            keys.append(f"tvdb:show:{show['tvdb']}:{tag}")
        if show.get("imdb"):
            keys.append(f"imdb:show:{show['imdb']}:{tag}")
    return tuple(keys)


def as_optional_int(value: object) -> int | None:
    """Best-effort int conversion used for season/episode numbers."""
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return None


def candidate_keys(pair: MatchPair) -> tuple[str, ...]:
    """All keys that could identify a matched pair (used for state migration)."""
    keys: list[str] = [pair.key, *pair.kodi.keys, *pair.jellyfin.keys]
    return tuple(dict.fromkeys(keys))


@dataclass(frozen=True)
class MatchStats:
    """Counters describing the outcome of a matching run."""

    kodi_total: int
    jellyfin_total: int
    matched: int
    unmatched_kodi: int
    unmatched_jellyfin: int


def build_pairs(
    kodi_items: Sequence[MediaItem],
    jellyfin_items: Sequence[MediaItem],
    logger=None,
) -> tuple[list[MatchPair], MatchStats]:
    """Pair Kodi items with Jellyfin items one-to-one using provider IDs.

    Keys are tried in priority order. A key that resolves to more than one
    Jellyfin item is ambiguous and skipped (the next key is tried) so
    duplicated library entries never cause a wrong write.
    """
    index: dict[str, list[MediaItem]] = defaultdict(list)
    for item in jellyfin_items:
        for key in item.keys:
            index[key].append(item)
    ordered_index = {
        key: sorted(items, key=lambda item: item.item_id) for key, items in index.items()
    }

    matched_jellyfin: set[str] = set()
    pairs: list[MatchPair] = []
    for kodi_item in sorted(kodi_items, key=lambda item: (item.media_type, item.item_id)):
        chosen: tuple[str, MediaItem] | None = None
        for key in kodi_item.keys:
            options = [
                candidate
                for candidate in ordered_index.get(key, ())
                if candidate.item_id not in matched_jellyfin
            ]
            if not options:
                continue
            if len(options) > 1:
                if logger is not None:
                    logger.warning(
                        "ambiguous match for Kodi %s %s on key %s (%d Jellyfin items)"
                        " - trying next key",
                        kodi_item.media_type,
                        kodi_item.display,
                        key,
                        len(options),
                    )
                continue
            chosen = (key, options[0])
            break

        if chosen is None:
            continue
        key, jellyfin_item = chosen
        matched_jellyfin.add(jellyfin_item.item_id)
        pairs.append(MatchPair(key=key, kodi=kodi_item, jellyfin=jellyfin_item))

    stats = MatchStats(
        kodi_total=len(kodi_items),
        jellyfin_total=len(jellyfin_items),
        matched=len(pairs),
        unmatched_kodi=len(kodi_items) - len(pairs),
        unmatched_jellyfin=len(jellyfin_items) - len(matched_jellyfin),
    )
    return pairs, stats
