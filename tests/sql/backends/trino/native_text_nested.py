"""Child VARCHAR fallbacks drop hints while original Trino decoder metadata remains."""

from __future__ import annotations

import pytest
from analytics_toolkit.sql.backends.trino.native_text_encoding import native_text_expression
from analytics_toolkit.sql.backends.type_resolution import resolve_profile
from analytics_toolkit.sql.backends.value_profiles import ColumnProfile
from sqlglot import parse_one

from tests.sql.backends.trino.native_text_encoding import _source
from tests.sql.backends.trino.native_text_temporal import TemporalExpressionEngine


@pytest.mark.parametrize(
    ("native", "protocol", "database_value"),
    [
        ("BOOLEAN", True, True),
        ("DOUBLE", 1.5, 1.5),
        ("ARRAY(BOOLEAN)", [True, False], [True, False]),
        ("MAP(BIGINT, BOOLEAN)", {"1": True, "2": False}, {1: True, 2: False}),
        ("ROW(flag BOOLEAN, number BIGINT)", [True, 7], (True, 7)),
        ("TIME(3)", "12:34:56.120", "12:34:56.120"),
        ("VARBINARY", "AP8=", b"\x00\xff"),
    ],
)
def test_nested_trino_text_retains_real_sdk_value_and_empty_fallback_hints(
    native, protocol, database_value
):
    source_type = f"ARRAY({native})"
    source = _source(source_type, [protocol])
    profile = ColumnProfile(native_type=source_type, source_backend="trino")
    profile.add(source)
    mapping = resolve_profile(
        profile,
        "trino",
        source_type=source_type,
        source_backend="trino",
        authoritative_type="ARRAY(VARCHAR)",
        allow_pending_native_assignment=True,
    )
    assert not mapping.native_assignment_required
    expected = mapping.convert(source)[0]
    expression = native_text_expression(
        "element", native, context={"_native_nested_conversion": True}
    )
    assert expression is not None
    actual = TemporalExpressionEngine().evaluate(
        parse_one(expression, read="trino"), {"element": database_value}
    )
    assert actual == expected
    if native == "VARBINARY":
        assert actual == "base64:AP8="
    else:
        assert '"backend":"","type":""' in actual
