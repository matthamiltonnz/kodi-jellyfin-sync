"""Tests for timezone-aware timestamp handling."""
from __future__ import annotations

import unittest
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from src.timeutil import (
    format_jellyfin_datetime,
    format_kodi_datetime,
    parse_jellyfin_datetime,
    parse_kodi_datetime,
    seconds_to_ticks,
    ticks_to_seconds,
)

AUCKLAND = ZoneInfo("Pacific/Auckland")


class ParseKodiDatetimeTests(unittest.TestCase):
    def test_local_time_is_converted_to_utc(self) -> None:
        # 29 Dec 2026 is NZDT (UTC+13), so 17:00 local == 04:00 UTC
        parsed = parse_kodi_datetime("2026-12-29 17:00:00", AUCKLAND)
        self.assertEqual(parsed, datetime(2026, 12, 29, 4, 0, 0, tzinfo=timezone.utc))

    def test_winter_time_uses_nzst(self) -> None:
        # 29 Jun 2026 is NZST (UTC+12)
        parsed = parse_kodi_datetime("2026-06-29 17:00:00", AUCKLAND)
        self.assertEqual(parsed, datetime(2026, 6, 29, 5, 0, 0, tzinfo=timezone.utc))

    def test_empty_values_are_none(self) -> None:
        self.assertIsNone(parse_kodi_datetime("", AUCKLAND))
        self.assertIsNone(parse_kodi_datetime(None, AUCKLAND))
        self.assertIsNone(parse_kodi_datetime("1899-12-31 00:00:00", AUCKLAND))

    def test_invalid_value_raises(self) -> None:
        with self.assertRaises(ValueError):
            parse_kodi_datetime("not a date", AUCKLAND)


class ParseJellyfinDatetimeTests(unittest.TestCase):
    def test_seven_fractional_digits(self) -> None:
        parsed = parse_jellyfin_datetime("2026-12-29T04:00:00.0000000Z")
        self.assertEqual(parsed, datetime(2026, 12, 29, 4, 0, 0, tzinfo=timezone.utc))

    def test_offset_is_normalized_to_utc(self) -> None:
        parsed = parse_jellyfin_datetime("2026-12-29T17:00:00+13:00")
        self.assertEqual(parsed, datetime(2026, 12, 29, 4, 0, 0, tzinfo=timezone.utc))

    def test_empty_value_is_none(self) -> None:
        self.assertIsNone(parse_jellyfin_datetime(""))
        self.assertIsNone(parse_jellyfin_datetime(None))


class FormatTests(unittest.TestCase):
    def test_round_trip_between_kodi_and_jellyfin(self) -> None:
        kodi_text = format_kodi_datetime(
            datetime(2026, 12, 29, 4, 0, tzinfo=timezone.utc), AUCKLAND
        )
        self.assertEqual(kodi_text, "2026-12-29 17:00:00")

        jellyfin_text = format_jellyfin_datetime(
            datetime(2026, 12, 29, 4, 0, tzinfo=timezone.utc)
        )
        self.assertEqual(jellyfin_text, "2026-12-29T04:00:00Z")


class TicksTests(unittest.TestCase):
    def test_seconds_and_ticks_round_trip(self) -> None:
        self.assertEqual(seconds_to_ticks(1845.0), 18_450_000_000)
        self.assertEqual(ticks_to_seconds(18_450_000_000), 1845.0)
        self.assertEqual(ticks_to_seconds(None), 0.0)
        self.assertEqual(seconds_to_ticks(-5), 0)


if __name__ == "__main__":
    unittest.main()
