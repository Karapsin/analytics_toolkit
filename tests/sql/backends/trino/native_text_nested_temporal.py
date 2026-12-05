"""Nested timestamp text follows the full historical profile/conversion path."""

from __future__ import annotations

import pytest
from analytics_toolkit.sql.backends.trino.native_text_temporal import top_text_expression
from analytics_toolkit.sql.backends.type_resolution import resolve_profile
from analytics_toolkit.sql.backends.value_profiles import ColumnProfile
from sqlglot import parse_one

from tests.sql.backends.trino.native_text_encoding import _source
from tests.sql.backends.trino.native_text_temporal import NativeTimestamp, TemporalExpressionEngine


@pytest.mark.parametrize(
    ("native", "wires"),
    [
        ("TIMESTAMP(0)", ["2001-02-03 04:05:06", None]),
        ("TIMESTAMP(3)", ["2001-02-03 04:05:06.123", "2001-02-03 04:05:06.000", None]),
        ("TIMESTAMP(6)", ["2001-02-03 04:05:06.123456", None]),
        (
            "TIMESTAMP(7)",
            [
                "2001-02-03 04:05:06.1234560",
                "2001-02-03 04:05:06.1234567",
                "2001-02-03 04:05:06.0000000",
                None,
            ],
        ),
        ("TIMESTAMP(9)", ["2001-02-03 04:05:06.123456000", "2001-02-03 04:05:06.123456789", None]),
        ("TIMESTAMP(9)", ["1500-02-03 04:05:06.123456000", "1677-09-21 00:12:43.145224192", None]),
        (
            "TIMESTAMP(12)",
            ["1969-12-31 23:59:59.123456000000", "2001-02-03 04:05:06.000000000000", None],
        ),
        ("TIMESTAMP(3)", ["10000-02-03 04:05:06.123", None]),
        ("TIMESTAMP(6)", ["0000-02-03 04:05:06.123000", None]),
        (
            "TIMESTAMP(3) WITH TIME ZONE",
            ["2001-02-03 04:05:06.123 +03:00", "2001-02-03 04:05:06.000 America/New_York", None],
        ),
        (
            "TIMESTAMP(9) WITH TIME ZONE",
            [
                "2001-02-03 04:05:06.123456000 America/New_York",
                "2001-02-03 04:05:06.123456789 +03:00",
                None,
            ],
        ),
        ("TIMESTAMP(9) WITH TIME ZONE", ["1500-02-03 04:05:06.123456000 UTC", None]),
        ("TIMESTAMP(3) WITH TIME ZONE", ["10000-02-03 04:05:06.123 UTC", None]),
    ],
)
def test_nested_timestamp_text_matches_profile_resolve_and_recursive_convert(native, wires):
    source_type = f"ARRAY({native})"
    carrier = _source(source_type, wires)
    profile = ColumnProfile(native_type=source_type, source_backend="trino")
    profile.add(carrier)
    resolved = resolve_profile(
        profile,
        "trino",
        source_type=source_type,
        source_backend="trino",
        authoritative_type="ARRAY(VARCHAR)",
    )
    expected = resolved.convert(carrier)
    expression = top_text_expression("_item", native, nested_conversion=True)
    assert expression is not None
    query = f"transform(v, _item -> {expression})"
    values = [None if wire is None else NativeTimestamp.from_wire(wire) for wire in wires]
    actual = TemporalExpressionEngine().evaluate(parse_one(query, read="trino"), {"v": values})
    assert actual == expected


def test_nested_conversion_changes_hint_precision_without_changing_scalar_default():
    native = "TIMESTAMP(3)"
    value = NativeTimestamp.from_wire("2001-02-03 04:05:06.123")
    engine = TemporalExpressionEngine()
    default = top_text_expression("v", native)
    nested = top_text_expression("v", native, nested_conversion=True)
    assert (
        engine.evaluate(parse_one(default, read="trino"), {"v": value}) == "2001-02-03T04:05:06.123"
    )
    assert (
        engine.evaluate(parse_one(nested, read="trino"), {"v": value})
        == "2001-02-03T04:05:06.123000"
    )
