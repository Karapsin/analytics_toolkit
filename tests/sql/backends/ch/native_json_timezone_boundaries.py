"""Existing timezone metadata boundary branches retain public codec semantics."""

from __future__ import annotations

import calendar
import datetime as dt
import json
from bisect import bisect_right
from importlib import import_module

import pytest
from analytics_toolkit.sql.backends.calendar_ticks import days_from_civil
from analytics_toolkit.sql.backends.ch import native_json_timezone_descriptor as metadata
from analytics_toolkit.sql.backends.ch.native_text_encoding import _Encoder
from analytics_toolkit.sql.core.exact_values import encode_value
from analytics_toolkit.sql.core.temporal_zones import canonical_named_zone

from tests.sql.backends.ch._support.native_text_engine import NativeTextEngine
from tests.sql.backends.ch.native_json_timezone import _stock_datetime


@pytest.mark.parametrize("year", [2040, 2440])
def test_negative_dst_posix_wall_boundaries_match_public_fold_zero_timezone(year):
    # Exercise Dublin's public spring/autumn wall boundaries without assuming
    # which equivalent POSIX tail representation this TZif installation uses.
    historical, recurring, cutoff = metadata.canonical_local_metadata("Europe/Dublin")
    assert cutoff is not None
    base = days_from_civil(2000, 1, 1) * 86400
    cycle_seconds = 146097 * 86400
    for month in (3, 10):
        sunday = max(week[calendar.SUNDAY] for week in calendar.monthcalendar(year, month))
        boundary = dt.datetime(
            year, month, sunday, 1, tzinfo=canonical_named_zone("Europe/Dublin"), fold=0
        )
        for shift in (-1, 0, 3599, 3600, 3601):
            wall = boundary + dt.timedelta(seconds=shift)
            expected = wall.replace(tzinfo=canonical_named_zone("Europe/Dublin"), fold=0)
            seconds = days_from_civil(wall.year, wall.month, wall.day) * 86400
            seconds += wall.hour * 3600 + wall.minute * 60 + wall.second
            entries = historical if seconds <= cutoff else recurring
            key = seconds if seconds <= cutoff else (seconds - base) % cycle_seconds
            index = bisect_right([entry[0] for entry in entries], key) - 1
            assert index >= 0
            assert entries[index][1:] == (
                int(expected.utcoffset().total_seconds()),
                expected.tzname(),
            )


def test_explicit_negative_dst_posix_rule_matches_dublin_public_wall_boundaries():
    parsed = import_module("zoneinfo._zoneinfo")._parse_tz_str("IST-1GMT0,M10.5.0,M3.5.0/1")
    assert parsed.dst_diff < 0
    entries = metadata._cycle(parsed)
    base = days_from_civil(2000, 1, 1) * 86400
    zone = canonical_named_zone("Europe/Dublin")
    for month in (3, 10):
        sunday = max(week[calendar.SUNDAY] for week in calendar.monthcalendar(2040, month))
        boundary = dt.datetime(2040, month, sunday, 1, tzinfo=zone, fold=0)
        for shift in (-1, 0, 3599, 3600, 3601):
            wall = boundary + dt.timedelta(seconds=shift)
            expected = wall.replace(fold=0)
            seconds = days_from_civil(wall.year, wall.month, wall.day) * 86400
            seconds += wall.hour * 3600 + wall.minute * 60 + wall.second
            index = bisect_right([entry[0] for entry in entries], seconds - base) - 1
            assert index >= 0
            assert entries[index][1:] == (
                int(expected.utcoffset().total_seconds()),
                expected.tzname(),
            )


@pytest.mark.parametrize(
    "loader", [metadata.canonical_local_metadata, metadata.canonical_utc_metadata]
)
def test_timezone_metadata_uses_backport_loader_when_stdlib_private_module_is_unavailable(
    monkeypatch, loader
):
    real_module = import_module("zoneinfo._zoneinfo")
    imports: list[str] = []

    def fallback(name):
        imports.append(name)
        if name == "zoneinfo._zoneinfo":
            raise ImportError(name)
        assert name == "backports.zoneinfo._zoneinfo"
        return real_module

    loader.cache_clear()
    try:
        monkeypatch.setattr(metadata, "import_module", fallback)
        historical, recurring, cutoff = loader("UTC")
        assert cutoff is None
        assert recurring[0][0:2] == (0, 0)
        if loader is metadata.canonical_local_metadata:
            assert historical[0][1:] == (0, "UTC")
            assert recurring[0][2] == "UTC"
        else:
            assert historical == ()
            assert recurring[0][2] == 0
        assert imports == ["zoneinfo._zoneinfo", "backports.zoneinfo._zoneinfo"]
    finally:
        loader.cache_clear()


@pytest.mark.parametrize("microseconds", [-1, 0, 1000001])
def test_fixed_utc_descriptor_and_system_lookup_need_no_source_lookup(microseconds):
    carrier = _stock_datetime(microseconds, "UTC", scale=6)
    encoder = _Encoder({"driver": "native"})
    expression = metadata.native_json_timezone_descriptor(
        "must_not_read_source()", "UTC", offset_sql="0", encoder=encoder
    )
    actual = NativeTextEngine(object()).run(encoder.finish(expression))
    assert json.loads(actual) == encode_value(carrier)[2]
    assert encoder.constants == {}

    system_encoder = _Encoder({"driver": "native"})
    system = metadata.native_json_system_timezone(
        "must_not_read_source()", "UTC", encoder=system_encoder
    )
    expected = (int(carrier.utcoffset().total_seconds()), carrier.fold)
    assert NativeTextEngine(object()).run(system_encoder.finish(system)) == expected
    assert system_encoder.constants == {}
