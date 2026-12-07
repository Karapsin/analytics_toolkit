"""Source-decoder boundaries remain enforced independently of text support."""

from __future__ import annotations

import json
from decimal import Decimal

import pytest
from analytics_toolkit.sql.backends.trino.native_text_encoding import (
    native_text_expression,
    validation_condition,
)
from analytics_toolkit.sql.core.exact_values import encode_value
from sqlglot import exp, parse_one

from tests.sql.backends.trino.native_text_encoding import _source
from tests.sql.backends.trino.native_text_temporal import NativeTimestamp, TemporalExpressionEngine


class ValidityEngine(TemporalExpressionEngine):
    def evaluate(self, node, variables):
        if isinstance(node, exp.ArraySize):
            return len(self.evaluate(node.this, variables))
        return super().evaluate(node, variables)


@pytest.mark.parametrize(
    "text", ["0.00000010", "-0.00000010", "0.00000000", "0.00000100", "1.23000000"]
)
def test_nested_decimal_tag_matches_real_sdk_decimal_spelling(text):
    native = "ARRAY(DECIMAL(12,8))"
    source = _source(native, [text])
    expression = native_text_expression("v", native)
    actual = json.loads(
        TemporalExpressionEngine().evaluate(
            parse_one(expression, read="trino"), {"v": [Decimal(text)]}
        )
    )
    assert actual["value"] == encode_value(source)


@pytest.mark.parametrize("key", ["ARRAY(INTEGER)", "ROW(x INTEGER)"])
def test_composite_map_keys_match_exact_reader_rejection_but_keep_empty_and_null(key):
    native = f"MAP({key},VARCHAR)"
    with pytest.raises(ValueError, match="composite map key"):
        _source(native, {"[1]": "value"})
    predicate = parse_one(validation_condition("v", native), read="trino")
    engine = ValidityEngine()
    assert engine.evaluate(predicate, {"v": {(1,): "value"}}) is False
    assert engine.evaluate(predicate, {"v": {}}) is True
    assert engine.evaluate(predicate, {"v": None}) is True


def test_unsupported_interval_text_does_not_hide_sibling_date_validation():
    native = "ROW(day DATE,months INTERVAL YEAR TO MONTH)"
    assert native_text_expression("v", native) is None
    predicate = parse_one(validation_condition("v", native), read="trino")
    engine = TemporalExpressionEngine()
    assert (
        engine.evaluate(predicate, {"v": (NativeTimestamp.from_wire("10000-01-01 00:00:00"), 1)})
        is False
    )
    assert (
        engine.evaluate(predicate, {"v": (NativeTimestamp.from_wire("2024-01-01 00:00:00"), 1)})
        is True
    )


@pytest.mark.parametrize("zone", ["UTC", "+14:00", "Etc/UTC"])
def test_fixed_zone_validity_does_not_probe_outside_native_timestamp_range(zone):
    class NoDateShift(TemporalExpressionEngine):
        def evaluate(self, node, variables):
            if isinstance(node, exp.DateAdd):
                pytest.fail("A fixed-offset source cannot have a DST fold")
            return super().evaluate(node, variables)

    value = NativeTimestamp.from_wire(f"70000-01-01 00:00:00.123 {zone}")
    expression = validation_condition("v", "TIMESTAMP(3) WITH TIME ZONE")
    assert NoDateShift().evaluate(parse_one(expression, read="trino"), {"v": value}) is True
