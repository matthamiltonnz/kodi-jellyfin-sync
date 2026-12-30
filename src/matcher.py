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
import urllib.parse
from collections import defaultdict
from dataclasses import dataclass
from typing import Mapping, Sequence

from .models import MEDIA_EPISODE, LibraryMapping, MatchPair, MediaItem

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
    if not isinstance(raw, Mapping):
        # Kodi reports ``uniqueid`` as a plain number for audio items.
        return normalized
    for key, value in raw.items():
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
    if pair.duplicate:
        # a duplicate copy shares the provider IDs of the primary pair but must
        # keep its own baseline row
        return (pair.key,)
    keys: list[str] = [pair.key, *pair.kodi.keys, *pair.jellyfin.keys]
    return tuple(dict.fromkeys(keys))


# --------------------------------------------------------------------------
# Library-folder aware path scoring
# --------------------------------------------------------------------------
PATH_SCORE_EXCLUDED = -1
PATH_SCORE_NONE = 0
PATH_SCORE_STEM = 1
PATH_SCORE_BASENAME = 2
PATH_SCORE_RELPATH_NO_EXT = 3
PATH_SCORE_RELPATH = 4


def normalise_path(value: object) -> str:
    """Case-fold, URL-decode and tidy a file path / URL for comparison."""
    text = urllib.parse.unquote(str(value or "").strip()).replace("\\", "/")
    if text.casefold().startswith("stack://"):
        # Kodi multi-part file: "stack://part1 , part2" - compare the first part
        text = text[len("stack://") :].split(" , ", 1)[0]
    text = text.casefold()
    if "://" in text:
        scheme, rest = text.split("://", 1)
        return f"{scheme}://{_collapse_slashes(rest)}"
    return _collapse_slashes(text)


def _collapse_slashes(text: str) -> str:
    return re.sub(r"/{2,}", "/", text).rstrip("/")


def relative_to(path: object, prefix: object) -> str | None:
    """Return ``path`` relative to ``prefix`` (normalised) or ``None``."""
    normalised_path = normalise_path(path)
    normalised_prefix = normalise_path(prefix)
    if not normalised_path or not normalised_prefix:
        return None
    if normalised_path == normalised_prefix:
        return ""
    if normalised_path.startswith(f"{normalised_prefix}/"):
        return normalised_path[len(normalised_prefix) + 1 :]
    return None


def _basename(path: str) -> str:
    return path.rsplit("/", 1)[-1]


def _strip_extension(name: str) -> str:
    stem, dot, _suffix = name.rpartition(".")
    return stem if dot and stem else name


def mapping_relative_paths(
    kodi_path: object,
    jellyfin_path: object,
    mappings: Sequence[LibraryMapping],
) -> tuple[str, str] | None:
    """Return ``(kodi_rel, jellyfin_rel)`` for the first mapping holding both."""
    for mapping in mappings:
        kodi_rel = relative_to(kodi_path, mapping.kodi_source)
        if kodi_rel is None:
            continue
        jellyfin_rel = relative_to(jellyfin_path, mapping.jellyfin_path)
        if jellyfin_rel is None:
            continue
        return kodi_rel, jellyfin_rel
    return None


def path_match_score(
    kodi_path: object,
    jellyfin_path: object,
    mappings: Sequence[LibraryMapping] = (),
) -> int:
    """How well two file paths agree, given the configured library mapping.

    ``PATH_SCORE_EXCLUDED`` means the pair straddles different library folders
    and must not be matched while mappings are configured.
    """
    if not kodi_path or not jellyfin_path:
        return PATH_SCORE_NONE

    if mappings:
        pair = mapping_relative_paths(kodi_path, jellyfin_path, mappings)
        if pair is None:
            return PATH_SCORE_EXCLUDED
        kodi_rel, jellyfin_rel = pair
        if not kodi_rel or not jellyfin_rel:
            return PATH_SCORE_NONE
        if kodi_rel == jellyfin_rel:
            return PATH_SCORE_RELPATH
        if _strip_extension(kodi_rel) == _strip_extension(jellyfin_rel):
            return PATH_SCORE_RELPATH_NO_EXT
        kodi_name, jellyfin_name = _basename(kodi_rel), _basename(jellyfin_rel)
        if kodi_name == jellyfin_name:
            return PATH_SCORE_BASENAME
        if _strip_extension(kodi_name) == _strip_extension(jellyfin_name):
            return PATH_SCORE_STEM
        return PATH_SCORE_NONE

    kodi_name = _basename(normalise_path(kodi_path))
    jellyfin_name = _basename(normalise_path(jellyfin_path))
    if kodi_name == jellyfin_name:
        return PATH_SCORE_BASENAME
    if _strip_extension(kodi_name) == _strip_extension(jellyfin_name):
        return PATH_SCORE_STEM
    return PATH_SCORE_NONE


@dataclass(frozen=True)
class MatchStats:
    """Counters describing the outcome of a matching run."""

    kodi_total: int
    jellyfin_total: int
    matched: int
    unmatched_kodi: int
    unmatched_jellyfin: int
    matched_by_filename: int = 0
    matched_duplicates: int = 0


def build_pairs(
    kodi_items: Sequence[MediaItem],
    jellyfin_items: Sequence[MediaItem],
    logger=None,
    *,
    mappings: Sequence[LibraryMapping] = (),
    filename_fallback: bool = True,
    duplicate_copies: bool = True,
) -> tuple[list[MatchPair], MatchStats]:
    """Pair Kodi items with Jellyfin items.

    Provider-ID keys are tried first, in priority order.  When a key resolves to
    several Jellyfin items (duplicate copies of a film, e.g. a 3D and a 1080p
    release) the candidates are ranked with :func:`path_match_score`, so the
    copy inside the mapped library folder - and with the same relative file
    name - wins.  Anything that stays ambiguous is skipped.

    Items with no usable provider-ID match can optionally be paired by identical
    relative path / file name, but only inside a configured library mapping
    (``filename_fallback``).

    Finally, with ``duplicate_copies``, extra Kodi copies of a title that is
    already paired are attached to the same Jellyfin item (each with its own
    state key) so every Kodi copy follows the synced watch state.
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
    unmatched_kodi: list[MediaItem] = []

    for kodi_item in sorted(kodi_items, key=lambda item: (item.media_type, item.item_id)):
        chosen = _match_by_provider_ids(
            kodi_item, ordered_index, matched_jellyfin, mappings, logger
        )
        if chosen is None:
            unmatched_kodi.append(kodi_item)
            continue
        key, jellyfin_item = chosen
        matched_jellyfin.add(jellyfin_item.item_id)
        pairs.append(MatchPair(key=key, kodi=kodi_item, jellyfin=jellyfin_item))

    matched_by_filename = 0
    filename_pairs: list[MatchPair] = []
    if filename_fallback and mappings and unmatched_kodi:
        filename_pairs = _match_by_filename(
            unmatched_kodi, jellyfin_items, matched_jellyfin, mappings, logger
        )
        for pair in filename_pairs:
            matched_jellyfin.add(pair.jellyfin.item_id)
            pairs.append(pair)
        matched_by_filename = len(filename_pairs)

    duplicate_pairs: list[MatchPair] = []
    if duplicate_copies:
        already = {
            (pair.kodi.media_type, pair.kodi.item_id) for pair in filename_pairs
        }
        leftovers = [
            item
            for item in unmatched_kodi
            if (item.media_type, item.item_id) not in already
        ]
        if leftovers:
            duplicate_pairs = _match_duplicate_copies(
                leftovers, ordered_index, pairs, mappings, logger
            )
            pairs.extend(duplicate_pairs)

    stats = MatchStats(
        kodi_total=len(kodi_items),
        jellyfin_total=len(jellyfin_items),
        matched=len(pairs),
        unmatched_kodi=len(kodi_items) - len(pairs),
        unmatched_jellyfin=len(jellyfin_items) - len(matched_jellyfin),
        matched_by_filename=matched_by_filename,
        matched_duplicates=len(duplicate_pairs),
    )
    return pairs, stats


def _match_by_provider_ids(kodi_item, ordered_index, matched_jellyfin, mappings, logger):
    """First provider-ID key that yields exactly one candidate (after ranking)."""
    for key in kodi_item.keys:
        options = [
            candidate
            for candidate in ordered_index.get(key, ())
            if candidate.item_id not in matched_jellyfin
        ]
        if not options:
            continue
        if len(options) == 1:
            return key, options[0]

        winner = _disambiguate(kodi_item, options, mappings)
        if winner is not None:
            return key, winner

        if logger is not None:
            logger.warning(
                "ambiguous match for Kodi %s %s on key %s (%d Jellyfin items) - "
                "trying next key (configure 'libraries' to disambiguate by folder/file name)",
                kodi_item.media_type,
                kodi_item.display,
                key,
                len(options),
            )
    return None


def _disambiguate(kodi_item, options, mappings):
    """Pick the single best candidate for a duplicated provider ID."""
    if not mappings:
        return None
    scored = [
        (path_match_score(kodi_item.path, option.path, mappings), option)
        for option in options
    ]
    scored = [(score, option) for score, option in scored if score >= 0]
    if len(scored) == 1:
        # only one copy lives in the library folder that holds the Kodi file
        return scored[0][1]
    if len(scored) > 1:
        best = max(score for score, _option in scored)
        winners = [option for score, option in scored if score == best]
        if best >= PATH_SCORE_STEM and len(winners) == 1:
            return winners[0]
    return None


def _match_by_filename(unmatched_kodi, jellyfin_items, matched_jellyfin, mappings, logger):
    """Last-resort pairing of leftover items by relative path / file name."""
    remaining = [item for item in jellyfin_items if item.item_id not in matched_jellyfin]
    if not remaining:
        return []

    by_path: dict[str, list[MediaItem]] = defaultdict(list)
    by_name: dict[str, list[MediaItem]] = defaultdict(list)
    for item in remaining:
        for mapping in mappings:
            rel = relative_to(item.path, mapping.jellyfin_path)
            if rel is None:
                continue
            if rel:
                prefix = normalise_path(mapping.jellyfin_path)
                by_path[f"{prefix}|{rel}"].append(item)
                by_name[f"{prefix}|{_basename(rel)}"].append(item)
            break

    pairs: list[MatchPair] = []
    for kodi_item in unmatched_kodi:
        for mapping in mappings:
            kodi_rel = relative_to(kodi_item.path, mapping.kodi_source)
            if not kodi_rel:
                continue
            prefix = normalise_path(mapping.jellyfin_path)
            options = [
                candidate
                for candidate in by_path.get(f"{prefix}|{kodi_rel}", ())
                if candidate.item_id not in matched_jellyfin
            ]
            key = f"file:{kodi_item.media_type}:{kodi_rel}"
            if len(options) != 1:
                options = [
                    candidate
                    for candidate in by_name.get(f"{prefix}|{_basename(kodi_rel)}", ())
                    if candidate.item_id not in matched_jellyfin
                ]
                key = f"file:{kodi_item.media_type}:{_basename(kodi_rel)}"
            if len(options) != 1:
                break
            chosen = options[0]
            matched_jellyfin.add(chosen.item_id)
            pairs.append(MatchPair(key=key, kodi=kodi_item, jellyfin=chosen))
            if logger is not None:
                logger.info(
                    "matched %s %s by file name inside library %r",
                    kodi_item.media_type,
                    kodi_item.display,
                    mapping.jellyfin_library or mapping.jellyfin_path,
                )
            break
    return pairs


def _in_any_source(path: object, mappings: Sequence[LibraryMapping]) -> bool:
    return any(relative_to(path, mapping.kodi_source) is not None for mapping in mappings)


def _normalise_text(value: object) -> str:
    """Lower-case, punctuation-free form of a show or episode title."""
    text = str(value or "").lower()
    return " ".join("".join(ch if ch.isalnum() else " " for ch in text).split())


def _episode_identity(item: MediaItem) -> tuple[str, int, int, str] | None:
    """Identify an episode slot: show, season, episode number and title."""
    if item.media_type != MEDIA_EPISODE:
        return None
    if item.season is None or item.episode is None:
        return None
    show = _normalise_text(item.show_title)
    title = _normalise_text(item.title)
    if not show or not title:
        return None
    return show, int(item.season), int(item.episode), title


def _choose_duplicate(
    kodi_item: MediaItem,
    candidates: Sequence[tuple[MediaItem, MatchPair]],
    mappings: Sequence[LibraryMapping],
) -> tuple[MediaItem, MatchPair] | None:
    """Pick the owner a leftover Kodi copy belongs to (unique, else by path)."""
    if not candidates:
        return None
    if len(candidates) == 1:
        return candidates[0]
    scored = [
        (path_match_score(kodi_item.path, owner.kodi.path, mappings), option, owner)
        for option, owner in candidates
    ]
    best = max(score for score, _option, _owner in scored)
    winners = [(option, owner) for score, option, owner in scored if score == best]
    if len(winners) == 1:
        return winners[0]
    return None


def _match_duplicate_copies(kodi_leftovers, ordered_index, pairs, mappings, logger):
    """Attach extra Kodi copies of an already paired title to the shared item."""
    owners: dict[str, MatchPair] = {
        pair.jellyfin.item_id: pair for pair in pairs if not pair.duplicate
    }
    #: Jellyfin items that already own a state key, by episode slot.  Covers Kodi
    #: copies that only carry show level IDs (or none at all) because they were
    #: scraped under an earlier folder or file name.
    owned_by_identity: dict[tuple[str, int, int, str], list[MediaItem]] = defaultdict(list)
    for owner in owners.values():
        identity = _episode_identity(owner.jellyfin)
        if identity is not None:
            owned_by_identity[identity].append(owner.jellyfin)

    extra: list[MatchPair] = []
    for kodi_item in kodi_leftovers:
        if mappings and not _in_any_source(kodi_item.path, mappings):
            continue
        chosen: tuple[MediaItem, MatchPair] | None = None
        matched_key = ""
        for key in kodi_item.keys:
            candidates = [
                (option, owners[option.item_id])
                for option in ordered_index.get(key, ())
                if option.item_id in owners
                and owners[option.item_id].kodi.media_type == kodi_item.media_type
            ]
            if not candidates:
                continue
            chosen = _choose_duplicate(kodi_item, candidates, mappings)
            if chosen is not None:
                matched_key = key
                break
        identity_key = ""
        if chosen is None:
            # Older Kodi copies may carry only show level IDs, so fall back to the
            # episode slot.  The Jellyfin item already synced for that slot wins.
            identity = _episode_identity(kodi_item)
            slot = owned_by_identity.get(identity, []) if identity else []
            candidates = [(option, owners[option.item_id]) for option in slot]
            chosen = _choose_duplicate(kodi_item, candidates, mappings)
            if chosen is not None and identity is not None:
                identity_key = (
                    f"title:{kodi_item.media_type}:{identity[0]}:"
                    f"S{identity[1]:02d}E{identity[2]:02d}:{identity[3]}"
                )
        if chosen is None:
            continue
        jellyfin_item, owner = chosen
        extra.append(
            MatchPair(
                key=(
                    f"{identity_key or matched_key}"
                    f"#kodi:{kodi_item.media_type}:{kodi_item.item_id}"
                ),
                kodi=kodi_item,
                jellyfin=jellyfin_item,
                duplicate=True,
            )
        )
        if logger is not None:
            log = logger.info if identity_key else logger.debug
            log(
                "Kodi %s %s is another copy of %s - sharing the Jellyfin item"
                " (%s)",
                kodi_item.media_type,
                kodi_item.display,
                owner.kodi.display,
                kodi_item.path,
            )
    return extra
