"""Native JSON wall clocks use stock SDK pytz metadata after float rounding."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from functools import lru_cache
from types import SimpleNamespace

import pytest
from analytics_toolkit.sql.backends.ch import native_json_timezone as metadata
from analytics_toolkit.sql.backends.ch.native_json_timezone import (
    native_json_timezone_offset,
    pytz_transition_metadata,
)
from analytics_toolkit.sql.connection.errors import InvalidSqlInputError
from clickhouse_driver.columns.datetimecolumn import create_datetime_column
from pytz import timezone as pytz_timezone
from sqlglot import parse_one

from tests.sql.backends.ch._support.exact_transport import native_context
from tests.sql.backends.ch._support.native_text_engine import NativeTextEngine

_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)


def _utc_micros(value):
    delta = value.astimezone(timezone.utc) - _EPOCH
    return (delta.days * 86400 + delta.seconds) * 1000000 + delta.microseconds


def _offset_seconds(value):
    offset = value.utcoffset()
    return offset.days * 86400 + offset.seconds


def _stock_datetime(native_ticks, zone_name, *, scale=9):
    column = create_datetime_column(
        f"DateTime64({scale},'{zone_name}')", {"context": native_context()}
    )
    return column.after_read_items((native_ticks,))[0]


class TimezoneExpressionEngine(NativeTextEngine):
    def run(self, expression):
        return self.evaluate(self._parsed(expression), self.environment)

    @staticmethod
    @lru_cache(maxsize=16)
    def _parsed(expression):
        return parse_one(expression, read="clickhouse")

    def function(self, name, values):
        if name == "arraylast":
            predicate, rows = values
            return next(row for row in reversed(rows) if predicate(row))
        return super().function(name, values)


@pytest.mark.parametrize(
    ("zone_name", "utc", "nanoseconds"),
    [
        ("Europe/Berlin", "2024-03-31T01:00:00+00:00", -1),
        ("Europe/Berlin", "2024-03-31T01:00:00+00:00", 0),
        ("Europe/Berlin", "2024-10-27T01:00:00+00:00", -1),
        ("Europe/Berlin", "2024-10-27T01:30:00+00:00", 0),
        ("Europe/Berlin", "2100-07-01T00:00:00+00:00", 0),
        ("Europe/Berlin", "1880-07-01T00:00:00+00:00", 0),
        ("Europe/Berlin", "1900-07-01T00:00:00+00:00", 0),
        ("America/New_York", "1880-07-01T00:00:00+00:00", 0),
        ("Asia/Kathmandu", "1880-07-01T00:00:00+00:00", 0),
        ("Asia/Kathmandu", "2024-07-01T00:00:00+00:00", 0),
    ],
)
def test_sql_offset_matches_full_stock_sdk_after_binary_float_rounding(zone_name, utc, nanoseconds):
    ticks = _utc_micros(datetime.fromisoformat(utc)) * 1000 + nanoseconds
    carrier = _stock_datetime(ticks, zone_name)
    rounded_utc_micros = _utc_micros(carrier)
    expression = native_json_timezone_offset("payload", zone_name)
    assert TimezoneExpressionEngine(rounded_utc_micros).run(expression) == _offset_seconds(carrier)
    wall = _EPOCH + timedelta(microseconds=rounded_utc_micros + _offset_seconds(carrier) * 1000000)
    assert wall.replace(tzinfo=None) == carrier.replace(tzinfo=None)


def test_spring_boundary_lookup_uses_rounded_utc_tick_and_not_original_nanosecond():
    boundary = datetime(2024, 3, 31, 1, tzinfo=timezone.utc)
    original_ticks = _utc_micros(boundary) * 1000 - 1
    carrier = _stock_datetime(original_ticks, "Europe/Berlin")
    assert _utc_micros(carrier) == _utc_micros(boundary)
    assert _offset_seconds(carrier) == 7200
    before = (boundary - timedelta(microseconds=1)).astimezone(pytz_timezone("Europe/Berlin"))
    assert _offset_seconds(before) == 3600
    assert (
        TimezoneExpressionEngine(_utc_micros(carrier)).run(
            native_json_timezone_offset("payload", "Europe/Berlin")
        )
        == 7200
    )


def test_initial_lmt_and_final_frozen_offset_are_preserved_without_new_calendar_limits():
    first, *middle = pytz_transition_metadata("Europe/Berlin")
    assert first == (-(2**63), 3180, "LMT")
    assert middle[-1][1:] == (3600, "CET")
    future = datetime(9999, 7, 1, tzinfo=timezone.utc)
    seconds = _utc_micros(future) // 1000000
    carrier = _stock_datetime(seconds, "Europe/Berlin", scale=0)
    assert _offset_seconds(carrier) == 3600
    expression = native_json_timezone_offset("payload", "Europe/Berlin")
    assert TimezoneExpressionEngine(_utc_micros(carrier)).run(expression) == 3600
    assert TimezoneExpressionEngine(-(2**63)).run(expression) == 3180


@pytest.mark.parametrize(("zone_name", "seconds"), [("UTC", 0), ("Etc/GMT+3", -10800)])
def test_static_pytz_timezone_compiles_to_a_constant_without_touching_source(zone_name, seconds):
    expression = native_json_timezone_offset("must_not_be_evaluated()", zone_name)
    assert expression == str(seconds)
    assert TimezoneExpressionEngine(object()).run(expression) == seconds


def test_transition_metadata_retains_label_changes_and_source_sql_occurs_only_once():
    rows = pytz_transition_metadata("Europe/Berlin")
    assert any(label == "CEST" for _instant, _offset, label in rows)
    assert all(left[0] < right[0] for left, right in zip(rows, rows[1:]))
    expression = native_json_timezone_offset("round_to_sdk_microsecond(payload)", "Europe/Berlin")
    assert expression.count("round_to_sdk_microsecond(payload)") == 1
    assert expression.count("-9223372036854775808") == 1


def test_shared_constant_callback_registers_only_transition_metadata_and_keeps_lookup_results():
    constants = {}

    def constant(literal_sql):
        return constants.setdefault(literal_sql, "timezone_metadata")

    expression = native_json_timezone_offset("payload", "Europe/Berlin", constant=constant)
    native_json_timezone_offset("other_payload", "Europe/Berlin", constant=constant)
    assert len(constants) == 1
    table = next(iter(constants))
    assert table.startswith("[tuple(toInt64(-9223372036854775808),")
    assert "payload" not in table
    assert "-9223372036854775808" not in expression
    assert expression.count("toInt64(payload)") == 1
    engine = TimezoneExpressionEngine(_utc_micros(datetime(2024, 3, 31, 1, tzinfo=timezone.utc)))
    engine.environment["timezone_metadata"] = engine.evaluate(
        parse_one(table, read="clickhouse"), {}
    )
    assert engine.run(expression) == engine.run(
        native_json_timezone_offset("payload", "Europe/Berlin")
    )


def test_static_timezone_does_not_register_an_unused_array_constant():
    registered = []

    def constant(literal_sql):
        registered.append(literal_sql)
        return "unused_metadata"

    assert native_json_timezone_offset("payload", "UTC", constant=constant) == "0"
    assert registered == []


def test_missing_static_offset_metadata_fails_before_any_row_lookup(monkeypatch):
    monkeypatch.setattr(
        metadata, "pytz_timezone", lambda _name: SimpleNamespace(utcoffset=lambda _value: None)
    )
    with pytest.raises(InvalidSqlInputError, match="timezone offset metadata"):
        native_json_timezone_offset("payload", "opaque")
