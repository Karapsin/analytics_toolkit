"""Canonical wall-fold metadata agrees with the public installed ZoneInfo."""

from __future__ import annotations

from bisect import bisect_right
from datetime import datetime, timezone

import pytest
from analytics_toolkit.sql.backends.calendar_ticks import days_from_civil
from analytics_toolkit.sql.backends.ch.native_json_timezone_descriptor import (
    canonical_local_metadata,
    canonical_utc_metadata,
)
from analytics_toolkit.sql.core.temporal_zones import canonical_named_zone


@pytest.mark.parametrize(
    "zone", ["UTC", "Europe/Berlin", "America/New_York", "Australia/Sydney", "Africa/Casablanca"]
)
@pytest.mark.parametrize("year", [1900, 2024, 2040, 2440, 9998])
def test_canonical_metadata_matches_calendar_fold_zero_across_posix_cycles(zone, year):
    historical, recurring, cutoff = canonical_local_metadata(zone)
    base = days_from_civil(2000, 1, 1) * 86400
    period = 146097 * 86400
    for month, day, hour in ((1, 1, 0), (3, 31, 2), (7, 1, 12), (10, 27, 2)):
        wall = datetime(year, month, day, hour, tzinfo=canonical_named_zone(zone), fold=0)
        seconds = days_from_civil(year, month, day) * 86400 + hour * 3600
        entries = historical if cutoff is not None and seconds <= cutoff else recurring
        key = seconds if entries is historical else (seconds - base) % period
        index = bisect_right([entry[0] for entry in entries], key) - 1
        assert index >= 0
        offset, label = entries[index][1:]
        assert offset == wall.utcoffset().total_seconds()
        assert label == wall.tzname()


@pytest.mark.parametrize(
    "zone", ["UTC", "Europe/Berlin", "America/New_York", "Australia/Sydney", "Africa/Casablanca"]
)
@pytest.mark.parametrize("year", [1900, 2024, 2040, 2440, 9998])
def test_utc_metadata_retains_system_offset_and_fold_over_future_cycles(zone, year):
    historical, recurring, cutoff = canonical_utc_metadata(zone)
    base = days_from_civil(2000, 1, 1) * 86400
    period = 146097 * 86400
    for month, day, seconds in ((1, 1, 0), (3, 31, 3600), (7, 1, 43200), (10, 27, 5400)):
        hour, remainder = divmod(seconds, 3600)
        minute, second = divmod(remainder, 60)
        instant = datetime(year, month, day, hour, minute, second, tzinfo=timezone.utc)
        expected = instant.astimezone(canonical_named_zone(zone))
        stamp = days_from_civil(year, month, day) * 86400 + seconds
        entries = historical if cutoff is not None and stamp <= cutoff else recurring
        key = stamp if entries is historical else (stamp - base) % period
        index = bisect_right([entry[0] for entry in entries], key) - 1
        assert index >= 0
        offset, fold = entries[index][1:]
        assert offset == expected.utcoffset().total_seconds()
        assert fold == expected.fold
