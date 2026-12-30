"""Discovery of the mappings between Jellyfin libraries and Kodi sources.

Typing the ``libraries`` list by hand is the fiddliest part of the
configuration: Jellyfin reports ``/media/...`` paths, Kodi plays
``nfs://host/...`` paths, and both sides can simply be asked to list what they
have.  This module turns those two listings into a mapping by comparing the
trailing path components of every pair, so the part that differs (mount point,
share name, host) never has to be typed.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable, Sequence

from .models import LibraryMapping

MIN_TAIL_MATCH = 1


def path_parts(path: object) -> list[str]:
    """Lower-cased path components with the scheme and host removed."""
    text = str(path or "").strip().rstrip("/")
    if not text:
        return []
    if "://" in text:
        _scheme, _sep, rest = text.partition("://")
        rest = rest.split("/", 1)[1] if "/" in rest else ""
    else:
        rest = text
    return [part.strip().casefold() for part in rest.split("/") if part.strip()]


def trailing_match(left: Sequence[str], right: Sequence[str]) -> int:
    """How many trailing path components the two paths share."""
    score = 0
    for first, second in zip(reversed(left), reversed(right)):
        if first != second:
            break
        score += 1
    return score


@dataclass(frozen=True)
class Candidate:
    """One Jellyfin location and the Kodi source that looks like the same files."""

    folder_name: str
    jellyfin_path: str
    kodi_label: str
    kodi_source: str
    score: int


def _locations(folders: Iterable[dict]) -> list[tuple[str, str]]:
    """(library name, location) for every folder Jellyfin reports."""
    pairs: list[tuple[str, str]] = []
    for folder in folders or []:
        name = str(folder.get("Name") or folder.get("name") or "").strip()
        raw_locations = folder.get("Locations") or folder.get("locations") or []
        for location in raw_locations:
            text = str(location or "").strip().rstrip("/")
            if text:
                pairs.append((name, text))
    return pairs


def _sources(sources: Iterable[dict]) -> list[tuple[str, str]]:
    """(label, path) for every source Kodi reports."""
    pairs: list[tuple[str, str]] = []
    for source in sources or []:
        path = str(source.get("file") or source.get("path") or "").strip()
        if path:
            pairs.append((str(source.get("label") or "").strip(), path))
    return pairs


def discover_mappings(
    folders: Sequence[dict],
    sources: Sequence[dict],
) -> tuple[list[LibraryMapping], list[str]]:
    """Derive library mappings from the live Jellyfin and Kodi listings.

    Returns the mappings that could be derived without guessing, plus one human
    readable note per pair that was skipped (nothing matches, or two sources
    match equally well, in which case choosing one would be a coin flip).
    """
    notes: list[str] = []
    kodi_sources = _sources(sources)
    candidates: list[Candidate] = []

    for name, location in _locations(folders):
        location_parts = path_parts(location)
        scored: list[tuple[int, str, str]] = []
        for label, path in kodi_sources:
            score = trailing_match(location_parts, path_parts(path))
            if score >= MIN_TAIL_MATCH:
                scored.append((score, label, path))
        if not scored:
            notes.append(
                f"no Kodi source ends with the same folders as {location!r}"
                f" (library {name or 'unnamed'})"
            )
            continue
        best = max(score for score, _label, _path in scored)
        winners = [entry for entry in scored if entry[0] == best]
        if len(winners) > 1:
            notes.append(
                f"{location!r} matches {len(winners)} Kodi sources equally well"
                f" ({', '.join(path for _score, _label, path in winners)}) - not mapped"
            )
            continue
        _score, label, path = winners[0]
        candidates.append(Candidate(name, location, label, path, best))

    # Greedy: strongest match first, and each side is used at most once.
    candidates.sort(key=lambda entry: (-entry.score, entry.jellyfin_path, entry.kodi_source))
    used_locations: set[str] = set()
    used_sources: set[str] = set()
    mappings: list[LibraryMapping] = []
    for candidate in candidates:
        if (
            candidate.jellyfin_path in used_locations
            or candidate.kodi_source in used_sources
        ):
            notes.append(
                f"{candidate.jellyfin_path!r} -> {candidate.kodi_source!r} dropped:"
                " one of the two is already mapped"
            )
            continue
        used_locations.add(candidate.jellyfin_path)
        used_sources.add(candidate.kodi_source)
        mappings.append(
            LibraryMapping(
                jellyfin_library=candidate.folder_name,
                jellyfin_path=candidate.jellyfin_path,
                kodi_source=candidate.kodi_source,
            )
        )
    return mappings, notes


def _scalar(value: str) -> str:
    text = str(value or "")
    if text and ":" not in text and not text.startswith((" ", "-", "'", '"')):
        return text
    return "'" + text.replace("'", "''") + "'"


def format_mappings_yaml(mappings: Sequence[LibraryMapping]) -> str:
    """Render mappings as the ``libraries:`` block the config expects."""
    if not mappings:
        return "libraries: []"
    lines = ["libraries:"]
    for mapping in mappings:
        lines.append(f"  - jellyfin_library: {_scalar(mapping.jellyfin_library)}")
        lines.append(f"    jellyfin_path: {_scalar(mapping.jellyfin_path)}")
        lines.append(f"    kodi_source: {_scalar(mapping.kodi_source)}")
    return "\n".join(lines)
