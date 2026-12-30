"""Configuration loading: optional YAML file plus environment variables.

Precedence (lowest to highest): YAML file -> environment variables -> CLI
overrides.  A missing YAML file is not an error (a warning is logged) so the
container can be configured purely through environment variables.
"""
from __future__ import annotations

import json
import logging
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .models import LibraryMapping

LOGGER = logging.getLogger(__name__)

DEFAULT_CONFIG_PATH = "config.yaml"

#: Home Assistant (Supervisor) writes the add-on options to this file.
HA_OPTIONS_PATH = Path("/data/options.json")

VALID_TIE_BREAKS = ("kodi", "jellyfin")
VALID_LOG_LEVELS = ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL")
#: One-off Kodi library maintenance actions (see ``kodi_maintenance``).
#: ``mirror`` lets Jellyfin drive the Kodi library: every mapped Kodi source that
#: holds Jellyfin items Kodi is missing gets cleaned and rescanned.
VALID_KODI_MAINTENANCE = ("none", "clean", "scan", "clean_and_scan", "mirror")


class ConfigError(RuntimeError):
    """Raised when the configuration is missing or invalid."""


@dataclass(frozen=True)
class Config:
    kodi_url: str
    jellyfin_url: str
    jellyfin_api_key: str
    jellyfin_user: str
    kodi_user: str | None = None
    kodi_password: str | None = None
    poll_interval_sec: int = 60
    http_timeout_sec: float = 20.0
    resume_threshold_sec: float = 15.0
    state_db_path: str = "sync_state.db"
    timezone: str = "UTC"
    dry_run: bool = False
    first_sync_tie_break: str = "jellyfin"
    enforce_library_mapping: bool = False
    auto_library_mapping: bool = False
    libraries: tuple[LibraryMapping, ...] = ()
    filename_fallback: bool = True
    duplicate_copies: bool = True
    sync_music: bool = False
    kodi_maintenance: str = "none"
    log_level: str = "INFO"

    @property
    def timezone_info(self) -> ZoneInfo:
        """Kodi reports ``lastplayed`` in this timezone (local device time)."""
        return ZoneInfo(self.timezone)


#: environment variable -> config field
_ENV_FIELDS: dict[str, str] = {
    "KODI_URL": "kodi_url",
    "KODI_USER": "kodi_user",
    "KODI_PASS": "kodi_password",
    "KODI_PASSWORD": "kodi_password",
    "JELLYFIN_URL": "jellyfin_url",
    "JELLYFIN_API_KEY": "jellyfin_api_key",
    "JELLYFIN_USER": "jellyfin_user",
    "POLL_INTERVAL_SEC": "poll_interval_sec",
    "HTTP_TIMEOUT_SEC": "http_timeout_sec",
    "RESUME_THRESHOLD_SEC": "resume_threshold_sec",
    "STATE_DB_PATH": "state_db_path",
    "DRY_RUN": "dry_run",
    "TZ": "timezone",
    "SYNC_TIMEZONE": "timezone",
    "FIRST_SYNC_TIE_BREAK": "first_sync_tie_break",
    "ENFORCE_LIBRARY_MAPPING": "enforce_library_mapping",
    "FILENAME_FALLBACK": "filename_fallback",
    "DUPLICATE_COPIES": "duplicate_copies",
    "AUTO_LIBRARY_MAPPING": "auto_library_mapping",
    "SYNC_MUSIC": "sync_music",
    "KODI_MAINTENANCE": "kodi_maintenance",
    "KODI_LIBRARY_MAINTENANCE": "kodi_maintenance",
    "LOG_LEVEL": "log_level",
}

#: accepted YAML key aliases -> config field
_KEY_ALIASES: dict[str, str] = {
    "kodi_pass": "kodi_password",
    "kodi_password": "kodi_password",
    "jellyfin_key": "jellyfin_api_key",
    "jellyfin_token": "jellyfin_api_key",
    "state_db": "state_db_path",
    "db_path": "state_db_path",
    "tz": "timezone",
    "resume_threshold": "resume_threshold_sec",
    "poll_interval": "poll_interval_sec",
    "timeout_sec": "http_timeout_sec",
}

_LIBRARY_KEY_ALIASES: dict[str, str] = {
    "library": "jellyfin_library",
    "name": "jellyfin_library",
    "jellyfin_library_name": "jellyfin_library",
    "jellyfin_folder": "jellyfin_path",
    "mount_path": "jellyfin_path",
    "kodi_path": "kodi_source",
    "kodi_source_path": "kodi_source",
}

_FIELD_NAMES = frozenset(Config.__dataclass_fields__.keys())
_REQUIRED_FIELDS = {
    "kodi_url": "KODI_URL",
    "jellyfin_url": "JELLYFIN_URL",
    "jellyfin_api_key": "JELLYFIN_API_KEY",
    "jellyfin_user": "JELLYFIN_USER",
}
_BOOL_FIELDS = frozenset(
    {
        "dry_run",
        "enforce_library_mapping",
        "auto_library_mapping",
        "filename_fallback",
        "duplicate_copies",
        "sync_music",
    }
)
_INT_FIELDS = frozenset({"poll_interval_sec"})
_FLOAT_FIELDS = frozenset({"http_timeout_sec", "resume_threshold_sec"})


def _normalize_key(key: object) -> str:
    text = str(key).strip().lower().replace("-", "_").replace(" ", "_")
    return _KEY_ALIASES.get(text, text)


def _as_bool(value: object, name: str) -> bool:
    if isinstance(value, bool):
        return value
    text = str(value).strip().lower()
    if text in ("1", "true", "yes", "on"):
        return True
    if text in ("0", "false", "no", "off"):
        return False
    raise ConfigError(f"{name} must be a boolean, got {value!r}")


def _coerce(name: str, value: object) -> Any:
    if name in _BOOL_FIELDS:
        return _as_bool(value, name)
    if name in _INT_FIELDS:
        try:
            return int(str(value).strip())
        except ValueError as exc:
            raise ConfigError(f"{name} must be an integer, got {value!r}") from exc
    if name in _FLOAT_FIELDS:
        try:
            return float(str(value).strip())
        except ValueError as exc:
            raise ConfigError(f"{name} must be a number, got {value!r}") from exc
    if value is None:
        return ""
    return str(value).strip()


def _parse_libraries(raw: object) -> tuple[LibraryMapping, ...]:
    if not raw:
        return ()
    if not isinstance(raw, (list, tuple)):
        raise ConfigError("'libraries' must be a list of mappings")
    mappings: list[LibraryMapping] = []
    for entry in raw:
        if not isinstance(entry, Mapping):
            raise ConfigError("every entry of 'libraries' must be a mapping")
        normalized: dict[str, str] = {}
        for key, value in entry.items():
            text = str(key).strip().lower().replace("-", "_").replace(" ", "_")
            normalized[_LIBRARY_KEY_ALIASES.get(text, text)] = str(value or "").strip()
        mappings.append(
            LibraryMapping(
                jellyfin_library=normalized.get("jellyfin_library", ""),
                jellyfin_path=normalized.get("jellyfin_path", ""),
                kodi_source=normalized.get("kodi_source", ""),
            )
        )
    return tuple(mappings)


def _read_yaml(path: Path) -> Mapping[str, Any]:
    try:
        import yaml  # imported lazily so env-only deployments do not need it
    except ImportError as exc:  # pragma: no cover - dependency is in requirements
        raise ConfigError("PyYAML is required to read YAML config files") from exc

    try:
        loaded = yaml.safe_load(path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise ConfigError(f"could not read config file {path}: {exc}") from exc
    except Exception as exc:  # yaml.YAMLError and friends
        raise ConfigError(f"could not parse config file {path}: {exc}") from exc

    if loaded is None:
        return {}
    if not isinstance(loaded, Mapping):
        raise ConfigError(f"config file {path} must contain a mapping at the top level")
    return loaded


def _resolve_config_path(config_path: str | None) -> Path | None:
    if config_path:
        return Path(config_path).expanduser()
    env_path = os.environ.get("SYNC_CONFIG")
    if env_path:
        return Path(env_path).expanduser()
    default = Path(DEFAULT_CONFIG_PATH)
    return default if default.is_file() else None


def _env_values(env: Mapping[str, str]) -> dict[str, Any]:
    values: dict[str, Any] = {}
    for env_name, field_name in _ENV_FIELDS.items():
        raw = env.get(env_name)
        if raw is None or not str(raw).strip():
            continue
        values[field_name] = _coerce(field_name, raw)
    return values


def _build_config(values: Mapping[str, Any]) -> Config:
    missing = [
        env_name
        for field_name, env_name in _REQUIRED_FIELDS.items()
        if not str(values.get(field_name) or "").strip()
    ]
    if missing:
        raise ConfigError("missing required configuration: " + ", ".join(sorted(missing)))

    timezone_name = str(values.get("timezone") or "UTC")
    try:
        ZoneInfo(timezone_name)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise ConfigError(f"unknown timezone {timezone_name!r}") from exc

    tie_break = str(values.get("first_sync_tie_break") or "jellyfin").strip().lower()
    if tie_break not in VALID_TIE_BREAKS:
        raise ConfigError(
            f"first_sync_tie_break must be one of {VALID_TIE_BREAKS}, got {tie_break!r}"
        )

    log_level = str(values.get("log_level") or "INFO").strip().upper()
    if log_level not in VALID_LOG_LEVELS:
        LOGGER.warning("unknown log_level %r - falling back to INFO", log_level)
        log_level = "INFO"

    maintenance = str(values.get("kodi_maintenance") or "none").strip().lower()
    if maintenance not in VALID_KODI_MAINTENANCE:
        raise ConfigError(
            f"kodi_maintenance must be one of {VALID_KODI_MAINTENANCE}, got {maintenance!r}"
        )

    poll_interval = int(values.get("poll_interval_sec", 60))
    if poll_interval <= 0:
        raise ConfigError("poll_interval_sec must be greater than zero")

    resume_threshold = float(values.get("resume_threshold_sec", 15.0))
    if resume_threshold < 0:
        raise ConfigError("resume_threshold_sec must not be negative")

    http_timeout = float(values.get("http_timeout_sec", 20.0))
    if http_timeout <= 0:
        raise ConfigError("http_timeout_sec must be greater than zero")

    libraries = tuple(values.get("libraries") or ())
    if (
        values.get("enforce_library_mapping")
        and not libraries
        and not values.get("auto_library_mapping")
    ):
        raise ConfigError(
            "enforce_library_mapping needs at least one libraries entry "
            "(or set auto_library_mapping: true to discover them)"
        )

    return Config(
        kodi_url=str(values["kodi_url"]).rstrip("/"),
        jellyfin_url=str(values["jellyfin_url"]).rstrip("/"),
        jellyfin_api_key=str(values["jellyfin_api_key"]),
        jellyfin_user=str(values["jellyfin_user"]),
        kodi_user=str(values.get("kodi_user") or "") or None,
        kodi_password=str(values.get("kodi_password") or "") or None,
        poll_interval_sec=poll_interval,
        http_timeout_sec=http_timeout,
        resume_threshold_sec=resume_threshold,
        state_db_path=str(values.get("state_db_path") or "sync_state.db"),
        timezone=timezone_name,
        dry_run=bool(values.get("dry_run", False)),
        first_sync_tie_break=tie_break,
        enforce_library_mapping=bool(values.get("enforce_library_mapping", False)),
        auto_library_mapping=bool(values.get("auto_library_mapping", False)),
        libraries=libraries,
        filename_fallback=bool(values.get("filename_fallback", True)),
        duplicate_copies=bool(values.get("duplicate_copies", True)),
        sync_music=bool(values.get("sync_music", False)),
        kodi_maintenance=maintenance,
        log_level=log_level,
    )


def _apply_mapping(values: dict[str, Any], mapping: Mapping[str, Any], source: str) -> None:
    for key, value in mapping.items():
        normalized = _normalize_key(key)
        if normalized == "libraries":
            values["libraries"] = _parse_libraries(value)
            continue
        if normalized not in _FIELD_NAMES:
            LOGGER.warning("ignoring unknown config key %r in %s", key, source)
            continue
        values[normalized] = _coerce(normalized, value)


def _read_ha_options(path: Path) -> Mapping[str, Any] | None:
    """Read the JSON options file Supervisor writes for Home Assistant add-ons."""
    try:
        loaded = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        LOGGER.warning("could not read Home Assistant add-on options %s: %s", path, exc)
        return None
    if not isinstance(loaded, Mapping):
        LOGGER.warning("Home Assistant add-on options %s is not a JSON object", path)
        return None
    return loaded


def load_config(
    config_path: str | None = None,
    *,
    overrides: Mapping[str, Any] | None = None,
    env: Mapping[str, str] | None = None,
) -> Config:
    """Load configuration from YAML (or HA add-on options) + env + overrides."""
    values: dict[str, Any] = {}
    path = _resolve_config_path(config_path)
    ha_options = (
        _read_ha_options(HA_OPTIONS_PATH) if HA_OPTIONS_PATH.is_file() else None
    )

    if path is not None:
        if path.is_file():
            _apply_mapping(values, _read_yaml(path), source=str(path))
        elif ha_options is None:
            LOGGER.warning(
                "config file %s not found - using environment variables only", path
            )
        else:
            LOGGER.debug(
                "config file %s not found - using Home Assistant add-on options", path
            )

    if ha_options is not None:
        LOGGER.info("loading Home Assistant add-on options from %s", HA_OPTIONS_PATH)
        _apply_mapping(values, ha_options, source=str(HA_OPTIONS_PATH))

    values.update(_env_values(os.environ if env is None else env))

    for key, value in (overrides or {}).items():
        if value is None:
            continue
        normalized = _normalize_key(key)
        if normalized not in _FIELD_NAMES:
            LOGGER.warning("ignoring unknown configuration override %r", key)
            continue
        values[normalized] = _coerce(normalized, value)

    return _build_config(values)
