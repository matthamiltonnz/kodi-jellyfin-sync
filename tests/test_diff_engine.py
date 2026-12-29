"""Tests for the three-way diff engine (:func:`src.state_store.decide`)."""
from __future__ import annotations

import unittest

from src.models import JELLYFIN, KODI
from src.state_store import decide
from tests.helpers import make_item, make_pair, previous, utc


class DecideTests(unittest.TestCase):
    def test_unchanged_items_are_a_noop(self) -> None:
        decision = decide(make_pair(), previous(False, 0.0))
        self.assertTrue(decision.is_noop)
        self.assertEqual(decision.reason, "unchanged since last sync")

    def test_kodi_only_change_pushes_to_jellyfin(self) -> None:
        kodi = make_item(
            KODI, item_id="42", played=True, last_played=utc(2026, 12, 29, 4, 0)
        )
        jellyfin = make_item(JELLYFIN, item_id="jf-603", played=False)
        decision = decide(make_pair(kodi=kodi, jellyfin=jellyfin), previous(False, 0.0))
        self.assertEqual(decision.targets, (JELLYFIN,))
        self.assertTrue(decision.played)
        self.assertEqual(decision.position_sec, 0.0)
        self.assertEqual(decision.reason, "kodi changed")

    def test_jellyfin_only_change_pushes_to_kodi(self) -> None:
        kodi = make_item(KODI, item_id="42", played=False, position_sec=0.0)
        jellyfin = make_item(
            JELLYFIN, item_id="jf-603", played=False, position_sec=600.0
        )
        decision = decide(make_pair(kodi=kodi, jellyfin=jellyfin), previous(False, 0.0))
        self.assertEqual(decision.targets, (KODI,))
        self.assertFalse(decision.played)
        self.assertEqual(decision.position_sec, 600.0)
        self.assertEqual(decision.reason, "jellyfin changed")

    def test_unwatch_on_jellyfin_wins_without_conflict(self) -> None:
        # baseline was watched, Kodi still says watched, Jellyfin was unmarked
        kodi = make_item(
            KODI, item_id="42", played=True, last_played=utc(2026, 12, 20, 4, 0)
        )
        jellyfin = make_item(JELLYFIN, item_id="jf-603", played=False)
        decision = decide(make_pair(kodi=kodi, jellyfin=jellyfin), previous(True, 0.0))
        self.assertEqual(decision.targets, (KODI,))
        self.assertFalse(decision.played)

    def test_conflict_resolved_by_newest_timestamp(self) -> None:
        kodi = make_item(
            KODI, item_id="42", played=True, last_played=utc(2026, 12, 20, 4, 0)
        )
        jellyfin = make_item(
            JELLYFIN, item_id="jf-603", played=False, position_sec=900.0,
            last_played=utc(2026, 12, 29, 4, 0),
        )
        decision = decide(make_pair(kodi=kodi, jellyfin=jellyfin), previous(False, 0.0))
        self.assertEqual(decision.targets, (KODI,))
        self.assertEqual(decision.position_sec, 900.0)
        self.assertTrue(decision.reason.startswith("conflict"))

    def test_progress_below_threshold_is_ignored(self) -> None:
        kodi = make_item(KODI, item_id="42", position_sec=1010.0)
        jellyfin = make_item(JELLYFIN, item_id="jf-603", position_sec=1000.0)
        decision = decide(
            make_pair(kodi=kodi, jellyfin=jellyfin), previous(False, 1000.0)
        )
        self.assertTrue(decision.is_noop)

    def test_watched_items_always_clear_resume_point(self) -> None:
        kodi = make_item(KODI, item_id="42", played=True, position_sec=350.0)
        jellyfin = make_item(JELLYFIN, item_id="jf-603", played=True, position_sec=0.0)
        decision = decide(make_pair(kodi=kodi, jellyfin=jellyfin), previous(True, 0.0))
        self.assertEqual(decision.targets, (KODI,))
        self.assertTrue(decision.played)
        self.assertEqual(decision.position_sec, 0.0)

    def test_first_sync_prefers_played_side_without_timestamps(self) -> None:
        kodi = make_item(KODI, item_id="42", played=True)
        jellyfin = make_item(JELLYFIN, item_id="jf-603", played=False)
        decision = decide(make_pair(kodi=kodi, jellyfin=jellyfin), None)
        self.assertTrue(decision.played)
        self.assertEqual(decision.targets, (JELLYFIN,))
        self.assertTrue(decision.reason.startswith("first sync"))

    def test_first_sync_with_identical_state_is_noop(self) -> None:
        kodi = make_item(KODI, item_id="42", played=False, position_sec=0.0)
        jellyfin = make_item(JELLYFIN, item_id="jf-603", played=False, position_sec=0.0)
        decision = decide(make_pair(kodi=kodi, jellyfin=jellyfin), None)
        self.assertTrue(decision.is_noop)

    def test_first_sync_tie_break_can_favour_kodi(self) -> None:
        kodi = make_item(
            KODI, item_id="42", played=False, position_sec=0.0,
            last_played=utc(2026, 12, 29, 4, 0),
        )
        jellyfin = make_item(
            JELLYFIN, item_id="jf-603", played=False, position_sec=1200.0,
            last_played=utc(2026, 12, 29, 4, 0),
        )
        decision = decide(
            make_pair(kodi=kodi, jellyfin=jellyfin), None, tie_break=KODI
        )
        self.assertEqual(decision.targets, (JELLYFIN,))
        self.assertEqual(decision.position_sec, 0.0)


if __name__ == "__main__":
    unittest.main()
