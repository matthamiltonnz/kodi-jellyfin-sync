"""Tests for the library-folder aware path helpers."""
from __future__ import annotations

import unittest

from src.matcher import (
    PATH_SCORE_BASENAME,
    PATH_SCORE_EXCLUDED,
    PATH_SCORE_NONE,
    PATH_SCORE_RELPATH,
    PATH_SCORE_STEM,
    normalise_path,
    path_match_score,
    relative_to,
)
from src.models import LibraryMapping

MOVIES_3D = LibraryMapping("Movies", "/media/QNAP/Downloaded 3D Movies",
                           "nfs://192.168.234.10/Multimedia/Videos/Downloaded 3D Movies")
MOVIES = LibraryMapping("Movies", "/media/QNAP/Movies",
                        "nfs://192.168.234.11/Media/Movies")
MAPPINGS = (MOVIES_3D, MOVIES)


class PathHelperTests(unittest.TestCase):
    def test_normalise_path_decodes_and_casefolds(self) -> None:
        self.assertEqual(
            normalise_path("NFS://Host/Multimedia/Downloaded%20Movies/"),
            "nfs://host/multimedia/downloaded movies",
        )

    def test_stack_paths_use_the_first_part(self) -> None:
        self.assertEqual(
            normalise_path(
                "stack://nfs://host/Movies/Film (2020)/Disc1.mkv , "
                "nfs://host/Movies/Film (2020)/Disc2.mkv"
            ),
            "nfs://host/movies/film (2020)/disc1.mkv",
        )

    def test_relative_to_prefix(self) -> None:
        self.assertEqual(
            relative_to("nfs://host/Movies/Film (2020)/Film.mkv", "nfs://host/Movies/"),
            "film (2020)/film.mkv",
        )
        self.assertIsNone(relative_to("nfs://host/TV/x.mkv", "nfs://host/Movies"))
        self.assertEqual(relative_to("/mnt/movies", "/mnt/movies"), "")


class PathScoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self.kodi = "nfs://192.168.234.11/Media/Movies/Film (2020)/Film (2020).mkv"
        self.jellyfin = "/media/QNAP/Movies"

    def score(self, jellyfin_rel: str) -> int:
        return path_match_score(self.kodi, f"{self.jellyfin}/{jellyfin_rel}", MAPPINGS)

    def test_scores(self) -> None:
        self.assertEqual(self.score("Film (2020)/Film (2020).mkv"), PATH_SCORE_RELPATH)
        self.assertEqual(self.score("Other/Film (2020).mkv"), PATH_SCORE_BASENAME)
        self.assertEqual(self.score("Other/Film (2020).avi"), PATH_SCORE_STEM)
        self.assertEqual(self.score("Other/Something Else.mkv"), PATH_SCORE_NONE)

    def test_relative_path_without_extension_is_its_own_score(self) -> None:
        from src.matcher import PATH_SCORE_RELPATH_NO_EXT

        self.assertEqual(
            path_match_score(
                "nfs://192.168.234.11/Media/Movies/Film.mkv",
                "/media/QNAP/Movies/Film.mp4",
                MAPPINGS,
            ),
            PATH_SCORE_RELPATH_NO_EXT,
        )

    def test_different_library_folders_are_excluded(self) -> None:
        kodi = "nfs://192.168.234.11/Media/Movies/Aquaman (2018)/Aquaman.mkv"
        in_3d_library = "/media/QNAP/Downloaded 3D Movies/Aquaman (2018)/Aquaman.mkv"
        self.assertEqual(
            path_match_score(kodi, in_3d_library, MAPPINGS), PATH_SCORE_EXCLUDED
        )

    def test_without_mappings_only_names_are_compared(self) -> None:
        self.assertEqual(
            path_match_score("nfs://host/x/Film.mkv", "/mnt/y/Film.mkv"),
            PATH_SCORE_BASENAME,
        )


if __name__ == "__main__":
    unittest.main()
