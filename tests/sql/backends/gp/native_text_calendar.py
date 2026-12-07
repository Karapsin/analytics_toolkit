"""Greenplum calendar expression and driver-range coverage."""

from __future__ import annotations

import datetime as dt

import pytest
from analytics_toolkit.sql.backends.gp.native_text_encoding import (
    native_text_expression,
    validation_condition,
)
from analytics_toolkit.sql.core.exact_values import typed_text
from sqlglot import exp, parse_one

from tests.sql.backends.gp.native_text_encoding import NativeTextEngine


@pytest.mark.parametrize(
    "native",
    [
        "DATE",
        "TIME",
        "TIME WITH TIME ZONE",
        "TIMESTAMP(0)",
        "TIMESTAMP(6) WITH TIME ZONE",
        "TIMESTAMP[]",
        "INTERVAL",
        "INTERVAL DAY TO SECOND(3)",
        "TIME[]",
    ],
)
def test_gp_calendar_encoder_is_valid_postgresql_expression(native):
    expression = native_text_expression('"payload"', native)
    assert expression is not None
    parsed = parse_one("SELECT " + expression, read="postgres")
    assert isinstance(parsed, exp.Select)
    assert list(parsed.find_all(exp.Case))


@pytest.mark.parametrize(
    ("native", "wire_value", "decoded"),
    [
        ("DATE", dt.date(1, 2, 3), dt.date(1, 2, 3)),
        ("DATE", "infinity", dt.date.max),
        ("DATE", "-infinity", dt.date.min),
        (
            "TIMESTAMP(3)",
            dt.datetime(2024, 2, 3, 4, 5, 6, 123000),  # noqa: DTZ001 -- native naive wall timestamp.
            dt.datetime(2024, 2, 3, 4, 5, 6, 123000),  # noqa: DTZ001 -- native naive wall timestamp.
        ),
        ("TIMESTAMP", "infinity", dt.datetime.max),  # noqa: DTZ901 -- psycopg2 naive infinity carrier.
        ("TIMESTAMP(0)", "-infinity", dt.datetime.min),  # noqa: DTZ901 -- psycopg2 naive infinity carrier.
        (
            "TIMESTAMP(6) WITH TIME ZONE",
            dt.datetime(2024, 2, 3, 4, 5, 6, 123456, dt.timezone(dt.timedelta(hours=3))),
            dt.datetime(2024, 2, 3, 4, 5, 6, 123456, dt.timezone(dt.timedelta(hours=3))),
        ),
        ("TIMESTAMP WITH TIME ZONE", "infinity", dt.datetime.max.replace(tzinfo=dt.timezone.utc)),
    ],
)
def test_gp_calendar_sql_preserves_real_driver_infinity_mapping(native, wire_value, decoded):
    engine = NativeTextEngine(wire_value)
    try:
        scale = 3 if native == "TIMESTAMP(3)" else 0 if native == "TIMESTAMP(0)" else 6
        assert engine.execute(native) == typed_text(
            decoded,
            source_backend="gp",
            source_type=native,
            fractional_scale=scale if native.startswith("TIMESTAMP") else None,
        )
        assert engine.validate(native)
    finally:
        engine.close()


@pytest.mark.parametrize("wire_value", ["0000-12-31", "+10000-01-01"])
def test_gp_calendar_validation_rejects_driver_unrepresentable_finite_dates(wire_value):
    engine = NativeTextEngine(wire_value)
    try:
        assert not engine.validate("DATE")
        assert not engine.validate("TIMESTAMP WITH TIME ZONE")
    finally:
        engine.close()
    assert validation_condition('"payload"', '"private"."unknown"') is None
    condition = validation_condition('"payload"', "DATE[]")
    assert "unnest" in condition
    assert isinstance(parse_one("SELECT " + condition, read="postgres"), exp.Select)
