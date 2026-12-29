"""Tests for YAML + environment configuration loading."""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from src.config import ConfigError, load_config

BASE_ENV = {
    "KODI_URL": "http://kodi.local:8080",
    "JELLYFIN_URL": "http://jellyfin.local:8096",
    "JELLYFIN_API_KEY": "secret",
    "JELLYFIN_USER": "matt",
}


class EnvOnlyConfigTests(unittest.TestCase):
    def test_env_only_configuration(self) -> None:
        config = load_config(None, env={**BASE_ENV, "POLL_INTERVAL_SEC": "30", "DRY_RUN": "true"})
        self.assertEqual(config.kodi_url, "http://kodi.local:8080")
        self.assertEqual(config.poll_interval_sec, 30)
        self.assertTrue(config.dry_run)
        self.assertEqual(config.timezone, "UTC")

    def test_missing_required_fields_are_reported(self) -> None:
        with self.assertRaises(ConfigError) as ctx:
            load_config(None, env={"KODI_URL": "http://kodi.local:8080"})
        message = str(ctx.exception)
        for env_name in ("JELLYFIN_URL", "JELLYFIN_API_KEY", "JELLYFIN_USER"):
            self.assertIn(env_name, message)

    def test_invalid_timezone(self) -> None:
        with self.assertRaises(ConfigError):
            load_config(None, env={**BASE_ENV, "SYNC_TIMEZONE": "Mars/Olympus"})

    def test_invalid_boolean(self) -> None:
        with self.assertRaises(ConfigError):
            load_config(None, env={**BASE_ENV, "DRY_RUN": "maybe"})

    def test_sync_timezone_overrides_tz(self) -> None:
        config = load_config(
            None, env={**BASE_ENV, "TZ": "UTC", "SYNC_TIMEZONE": "Pacific/Auckland"}
        )
        self.assertEqual(config.timezone, "Pacific/Auckland")
        self.assertEqual(str(config.timezone_info), "Pacific/Auckland")


class YamlConfigTests(unittest.TestCase):
    def write_config(self, content: str) -> str:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = Path(tmp.name) / "config.yaml"
        path.write_text(content, encoding="utf-8")
        return str(path)

    def test_yaml_values_are_loaded(self) -> None:
        path = self.write_config(
            """
            kodi_url: http://kodi.local:8080/
            kodi_user: kodi
            kodi_pass: kodi-pass
            jellyfin_url: http://jellyfin.local:8096
            jellyfin_api_key: secret
            jellyfin_user: matt
            poll_interval_sec: 45
            resume_threshold_sec: 10
            timezone: Pacific/Auckland
            dry_run: false
            libraries:
              - jellyfin_library: Movies
                jellyfin_path: /mnt/movies
                kodi_source: nfs://nas/movies
              - jellyfin_library: TV
                jellyfin_path: /mnt/tv
                kodi_source: nfs://nas/tv
            """
        )
        config = load_config(path, env={})
        self.assertEqual(config.kodi_url, "http://kodi.local:8080")
        self.assertEqual(config.kodi_password, "kodi-pass")
        self.assertEqual(config.poll_interval_sec, 45)
        self.assertEqual(config.resume_threshold_sec, 10.0)
        self.assertEqual(config.timezone_info.key, "Pacific/Auckland")
        self.assertEqual(len(config.libraries), 2)
        self.assertEqual(config.libraries[0].jellyfin_library, "Movies")
        self.assertEqual(config.libraries[1].kodi_source, "nfs://nas/tv")

    def test_env_overrides_yaml_and_cli_overrides_env(self) -> None:
        path = self.write_config(
            """
            kodi_url: http://from-file:8080
            jellyfin_url: http://jellyfin.local:8096
            jellyfin_api_key: secret
            jellyfin_user: matt
            poll_interval_sec: 45
            """
        )
        config = load_config(
            path,
            env={"KODI_URL": "http://from-env:8080"},
            overrides={"dry_run": True, "poll_interval": 5},
        )
        self.assertEqual(config.kodi_url, "http://from-env:8080")
        self.assertEqual(config.poll_interval_sec, 5)
        self.assertTrue(config.dry_run)


if __name__ == "__main__":
    unittest.main()
