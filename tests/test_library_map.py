"""Tests for the discovery of Jellyfin library <-> Kodi source mappings."""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from src.config import ConfigError, load_config
from src.library_map import (
    discover_mappings,
    format_mappings_yaml,
    path_parts,
    trailing_match,
)
from src.main import SyncService
from src.models import LibraryMapping
from src.state_store import StateStore
from tests.test_sync_service import (
    FakeJellyfin,
    FakeKodi,
    jellyfin_movie,
    kodi_movie,
    make_config,
)


class PathTests(unittest.TestCase):
    def test_scheme_and_host_are_dropped(self) -> None:
        self.assertEqual(
            path_parts("nfs://192.168.234.10/Multimedia/Videos/Movies/"),
            ["multimedia", "videos", "movies"],
        )

    def test_plain_paths_keep_their_folders(self) -> None:
        self.assertEqual(
            path_parts("/media/QNAP/Downloaded 3D Movies"), ["media", "qnap", "downloaded 3d movies"]
        )

    def test_trailing_match_counts_shared_tail_folders(self) -> None:
        self.assertEqual(
            trailing_match(
                ["media", "multimedia", "videos", "movies"],
                ["multimedia", "videos", "movies"],
            ),
            3,
        )
        self.assertEqual(trailing_match(["a", "movies"], ["b", "movies"]), 1)
        self.assertEqual(trailing_match(["a"], ["b"]), 0)


MOVIES_SOURCE = {"label": "Movies", "file": "nfs://192.168.234.10/Multimedia/Videos/Movies/"}
MOVIES_FOLDER = {"Name": "Movies", "Locations": ["/media/Multimedia/Videos/Movies"]}
THREED_FOLDER = {
    "Name": "Movies 3D",
    "Locations": ["/media/QNAP/Downloaded 3D Movies"],
}
THREED_SOURCE = {
    "label": "Downloaded 3D Movies",
    "file": "nfs://192.168.234.10/Multimedia/Videos/Downloaded 3D Movies/",
}


class DiscoveryTests(unittest.TestCase):
    def test_a_clear_match_becomes_a_mapping(self) -> None:
        mappings, notes = discover_mappings([MOVIES_FOLDER], [MOVIES_SOURCE])
        self.assertEqual(notes, [])
        self.assertEqual(
            mappings,
            [
                LibraryMapping(
                    jellyfin_library="Movies",
                    jellyfin_path="/media/Multimedia/Videos/Movies",
                    kodi_source="nfs://192.168.234.10/Multimedia/Videos/Movies/",
                )
            ],
        )

    def test_different_mount_points_still_match_on_the_last_folder(self) -> None:
        mappings, notes = discover_mappings([THREED_FOLDER], [MOVIES_SOURCE, THREED_SOURCE])
        self.assertEqual(notes, [])
        self.assertEqual([m.jellyfin_library for m in mappings], ["Movies 3D"])
        self.assertEqual(mappings[0].kodi_source, THREED_SOURCE["file"])

    def test_a_folder_with_no_kodi_source_is_reported(self) -> None:
        folder = {"Name": "Music", "Locations": ["/media/QNAP/Music"]}
        mappings, notes = discover_mappings([folder], [MOVIES_SOURCE])
        self.assertEqual(mappings, [])
        self.assertEqual(len(notes), 1)
        self.assertIn("/media/QNAP/Music", notes[0])

    def test_two_equally_good_sources_are_left_alone(self) -> None:
        twin = {
            "label": "Movies (old)",
            "file": "nfs://192.168.234.11/Multimedia/Videos/Movies/",
        }
        mappings, notes = discover_mappings([MOVIES_FOLDER], [MOVIES_SOURCE, twin])
        self.assertEqual(mappings, [])
        self.assertIn("equally well", notes[0])

    def test_a_kodi_source_is_only_used_once(self) -> None:
        first = {"Name": "A", "Locations": ["/media/a/Movies"]}
        second = {"Name": "B", "Locations": ["/media/b/Movies"]}
        mappings, notes = discover_mappings([first, second], [MOVIES_SOURCE])
        self.assertEqual(len(mappings), 1)
        self.assertEqual(mappings[0].jellyfin_library, "A")
        self.assertIn("already mapped", notes[0])

    def test_the_strongest_match_wins_when_a_folder_is_offered_twice(self) -> None:
        # '/media/Multimedia/Videos/Movies' also ends with 'Movies', but the
        # shorter source shares three folders and should win for it.
        other = {"label": "Root", "file": "nfs://192.168.234.10/Movies/"}
        folder = {"Name": "Deep", "Locations": ["/media/Multimedia/Videos/Movies"]}
        mappings, _notes = discover_mappings([folder], [other, MOVIES_SOURCE])
        self.assertEqual(mappings[0].kodi_source, MOVIES_SOURCE["file"])


class YamlRenderingTests(unittest.TestCase):
    def test_paths_with_a_colon_are_quoted(self) -> None:
        rendered = format_mappings_yaml(
            [
                LibraryMapping(
                    jellyfin_library="Downloaded 3D Movies",
                    jellyfin_path="/media/QNAP/Downloaded 3D Movies",
                    kodi_source="nfs://192.168.234.10/Multimedia/Videos/Downloaded 3D Movies/",
                )
            ]
        )
        self.assertEqual(
            rendered.splitlines(),
            [
                "libraries:",
                "  - jellyfin_library: Downloaded 3D Movies",
                "    jellyfin_path: /media/QNAP/Downloaded 3D Movies",
                "    kodi_source: 'nfs://192.168.234.10/Multimedia/Videos/Downloaded 3D Movies/'",
            ],
        )

    def test_no_mappings_renders_an_empty_list(self) -> None:
        self.assertEqual(format_mappings_yaml([]), "libraries: []")



class ServiceDiscoveryTests(unittest.TestCase):
    def build(self, kodi, jellyfin, **overrides):
        config = make_config(state_db_path=":memory:", **overrides)
        store = StateStore(":memory:")
        self.addCleanup(store.close)
        service = SyncService(config, kodi=kodi, jellyfin=jellyfin, store=store)
        self.addCleanup(service.close)
        return service

    def test_discovery_only_suggests_the_block_by_default(self) -> None:
        kodi = FakeKodi(sources=[MOVIES_SOURCE])
        jellyfin = FakeJellyfin(folders=[MOVIES_FOLDER])
        service = self.build(kodi, jellyfin)
        with self.assertLogs("kodi-jellyfin-sync", level="INFO") as captured:
            service.run_cycle()
        self.assertEqual(service.libraries, ())
        self.assertTrue(
            any("suggested libraries block" in line for line in captured.output), captured.output
        )
        self.assertTrue(any("kodi_source: 'nfs://192.168" in line for line in captured.output))

    def test_auto_library_mapping_adopts_the_discovered_mappings(self) -> None:
        kodi = FakeKodi(sources=[MOVIES_SOURCE])
        jellyfin = FakeJellyfin(folders=[MOVIES_FOLDER])
        service = self.build(kodi, jellyfin, auto_library_mapping=True)
        with self.assertLogs("kodi-jellyfin-sync", level="INFO") as captured:
            service.run_cycle()
        self.assertEqual(
            service.libraries,
            (
                LibraryMapping(
                    jellyfin_library="Movies",
                    jellyfin_path="/media/Multimedia/Videos/Movies",
                    kodi_source="nfs://192.168.234.10/Multimedia/Videos/Movies/",
                ),
            ),
        )
        self.assertTrue(
            any("auto library mapping: adopting" in line for line in captured.output)
        )

    def test_configured_mappings_are_never_overwritten(self) -> None:
        kodi = FakeKodi(sources=[MOVIES_SOURCE])
        jellyfin = FakeJellyfin(folders=[MOVIES_FOLDER])
        configured = (
            LibraryMapping(
                jellyfin_library="Movies",
                jellyfin_path="/somewhere/else/Movies",
                kodi_source="nfs://nas/Movies",
            ),
        )
        service = self.build(
            kodi, jellyfin, auto_library_mapping=True, libraries=configured
        )
        service.run_cycle()
        self.assertEqual(service.libraries, configured)



    def test_enforced_mappings_report_what_they_skipped(self) -> None:
        kodi = FakeKodi(
            movies=[
                kodi_movie(
                    playcount=1, lastplayed="2026-12-29 17:00:00", file="/other/movie.mkv"
                )
            ]
        )
        jellyfin = FakeJellyfin(movies=[jellyfin_movie(path="/mnt/movies/The Matrix.mkv")])
        service = self.build(
            kodi,
            jellyfin,
            enforce_library_mapping=True,
            libraries=(
                LibraryMapping(
                    jellyfin_library="Movies",
                    jellyfin_path="/mnt/movies",
                    kodi_source="nfs://nas/movies",
                ),
            ),
        )
        with self.assertLogs("kodi-jellyfin-sync", level="INFO") as captured:
            stats = service.run_cycle()
        self.assertEqual(stats.skipped_unmapped, 1)
        self.assertEqual(kodi.writes, [])
        self.assertTrue(
            any("unmapped_skipped=1" in line for line in captured.output), captured.output
        )


class LibraryMappingConfigTests(unittest.TestCase):
    BASE = (
        "kodi_url: http://kodi:8080/jsonrpc\n"
        "jellyfin_url: http://jellyfin:8096\n"
        "jellyfin_api_key: key\n"
        "jellyfin_user: matt\n"
    )

    def load(self, extra: str):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.yaml"
            path.write_text(self.BASE + extra)
            return load_config(str(path), env={})

    def test_auto_library_mapping_can_be_enabled(self) -> None:
        config = self.load("auto_library_mapping: true\n")
        self.assertTrue(config.auto_library_mapping)

    def test_auto_library_mapping_defaults_to_off(self) -> None:
        self.assertFalse(self.load("").auto_library_mapping)

    def test_enforce_without_any_mapping_is_rejected(self) -> None:
        with self.assertRaises(ConfigError):
            self.load("enforce_library_mapping: true\n")

    def test_enforce_with_auto_discovery_is_allowed(self) -> None:
        config = self.load(
            "enforce_library_mapping: true\nauto_library_mapping: true\n"
        )
        self.assertTrue(config.enforce_library_mapping)
        self.assertEqual(config.libraries, ())

    def test_enforce_with_a_configured_mapping_is_allowed(self) -> None:
        config = self.load(
            "enforce_library_mapping: true\n"
            "libraries:\n"
            "  - jellyfin_library: Movies\n"
            "    jellyfin_path: /mnt/movies\n"
            "    kodi_source: nfs://nas/movies\n"
        )
        self.assertEqual(len(config.libraries), 1)

