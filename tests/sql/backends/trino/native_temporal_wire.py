"""Interpret native temporal staging SQL and compare exact SDK source carriers."""

from __future__ import annotations

import base64
import datetime as dt
import json
from dataclasses import dataclass, replace
from decimal import Decimal
from uuid import UUID

import pytest
from analytics_toolkit.sql.backends.nested_types import nested_descriptor
from analytics_toolkit.sql.backends.trino.native_temporal_wire import (
    contains_temporal,
    restore_expression,
    wire_expression,
    wire_validation_condition,
)
from analytics_toolkit.sql.backends.type_resolution import parse_native_type
from analytics_toolkit.sql.core.exact_values import encode_value
from sqlglot import exp, parse_one

from tests.sql.backends.trino.native_text_encoding import _source
from tests.sql.backends.trino.native_text_temporal import NativeTimestamp, TemporalExpressionEngine


@dataclass(frozen=True)
class NativeJSON:
    value: object


class DayInterval(int):
    pass


class MonthInterval(int):
    pass


def _json_payload(value):
    if isinstance(value, NativeJSON):
        return value.value
    if isinstance(value, list):
        return [_json_payload(item) for item in value]
    return value


class WireExpressionEngine(TemporalExpressionEngine):
    """Native JSON values stay distinct from both VARCHAR and SQL NULL."""

    def evaluate(self, node, variables):  # noqa: C901, PLR0911, PLR0912, PLR0915 -- explicit SQL AST instruction dispatch.
        def evaluate(item):
            return self.evaluate(item, variables)

        if isinstance(node, exp.Cast):
            value = evaluate(node.this)
            if value is None:
                return None
            native = node.args["to"].sql(dialect="trino")
            family = parse_native_type(native).base.name
            kind, _fields = nested_descriptor(native)
            if family == "json":
                return NativeJSON(_json_payload(value))
            if isinstance(value, NativeJSON):
                if value.value is None:
                    return None
                if family == "varchar":
                    assert isinstance(value.value, str)
                    return value.value
                if kind == "array":
                    return [NativeJSON(item) for item in value.value]
            if kind == "array":
                return list(value)
            if kind == "row":
                return tuple(value)
            if kind == "map":
                return dict(value)
            if family in {"time", "time with time zone", "time without time zone", "ipaddress"}:
                return value
            if family == "date":
                return dt.date.fromisoformat(value)
            if family == "uuid":
                return UUID(value)
            if family == "boolean":
                return value == "true"
            if family in {"tinyint", "smallint", "integer"}:
                return int(value)
            if family in {"real", "double"}:
                return float(value)
            if family == "char":
                return value.ljust(int(parse_native_type(native).base.arguments[0]))
        if isinstance(node, exp.ParseJSON):
            value = evaluate(node.this)
            return (
                None
                if value is None
                else NativeJSON(json.loads(json.dumps(json.loads(value), sort_keys=True)))
            )
        if isinstance(node, exp.JSONExtractScalar):
            value = evaluate(node.this)
            if value is None:
                return None
            index = node.expression.expressions[-1].this
            return json.loads(value)[index]
        if isinstance(node, exp.JSONFormat):
            value = evaluate(node.this)
            return (
                None
                if value is None
                else json.dumps(value.value, ensure_ascii=False, separators=(",", ":"))
            )
        if isinstance(node, exp.FromBase64):
            value = evaluate(node.this)
            return None if value is None else base64.b64decode(value)
        if isinstance(node, exp.ToBase64):
            value = evaluate(node.this)
            return None if value is None else base64.b64encode(value).decode("ascii")
        if isinstance(node, exp.MapFromEntries):
            value = evaluate(node.this)
            return None if value is None else dict(value)
        if isinstance(node, exp.Transform):
            value = evaluate(node.this)
            if value is None:
                return None
        if isinstance(node, exp.Anonymous) and node.name.lower() == "map_entries":
            value = evaluate(node.expressions[0])
            return None if value is None else list(value.items())
        if (
            isinstance(node, exp.Anonymous)
            and node.name.lower() == "at_timezone"
            and any(evaluate(item) is None for item in node.expressions)
        ):
            return None
        if isinstance(node, exp.Interval):
            value = Decimal(evaluate(node.this))
            return (
                DayInterval(value * 1000)
                if node.args["unit"].name.lower() == "second"
                else MonthInterval(value)
            )
        if isinstance(node, exp.Mul):
            left, right = evaluate(node.this), evaluate(node.expression)
            if left is None or right is None:
                return None
            if isinstance(right, (DayInterval, MonthInterval)):
                return type(right)(left * int(right))
        if isinstance(node, exp.Add):
            left, right = evaluate(node.this), evaluate(node.expression)
            return None if left is None or right is None else left + right
        if isinstance(node, exp.Year):
            value = evaluate(node.this)
            if value is None:
                return None
            if isinstance(value, MonthInterval):
                return int(value / 12)
        if isinstance(node, exp.Month):
            value = evaluate(node.this)
            if value is None:
                return None
            return (abs(value) % 12) * (-1 if value < 0 else 1)
        return super().evaluate(node, variables)


def _protocol(value, native):  # noqa: PLR0911 -- explicit SDK wire carrier dispatch.
    if value is None:
        return None
    kind, fields = nested_descriptor(native)
    if kind == "array":
        return [_protocol(item, fields[0][1]) for item in value]
    if kind == "row":
        return [_protocol(item, child) for item, (_name, child) in zip(value, fields)]
    if kind == "map":
        return {
            _protocol(key, fields[0][1]): _protocol(item, fields[1][1])
            for key, item in value.items()
        }
    if isinstance(value, NativeTimestamp):
        return value.wire()
    if isinstance(value, NativeJSON):
        return json.dumps(value.value, ensure_ascii=False, separators=(",", ":"))
    if isinstance(value, bytes):
        return base64.b64encode(value).decode("ascii")
    if isinstance(value, DayInterval):
        negative = value < 0
        days, remainder = divmod(abs(value), 86400000)
        hours, remainder = divmod(remainder, 3600000)
        minutes, remainder = divmod(remainder, 60000)
        seconds, milliseconds = divmod(remainder, 1000)
        return (
            f"{'-' if negative else ''}{days} "
            f"{hours:02d}:{minutes:02d}:{seconds:02d}.{milliseconds:03d}"
        )
    if isinstance(value, MonthInterval):
        years, months = divmod(abs(value), 12)
        return f"{'-' if value < 0 else ''}{years}-{months}"
    return str(value) if isinstance(value, (Decimal, dt.date, UUID)) else value


_TS = NativeTimestamp.from_wire("2001-02-03 04:05:06.123456789012")
_WIDE = NativeTimestamp.from_wire("10000-02-03 04:05:06.123456789012 UTC")
_NAMED = NativeTimestamp.from_wire("2001-02-03 04:05:06.123456789012 America/New_York")
_MIXED = (
    "ROW(stamp TIMESTAMP(12), raw VARBINARY, document JSON, json_null JSON, sql_null JSON, "
    "empty VARCHAR, truth BOOLEAN, number DECIMAL(10,3), day DATE, identifier UUID, "
    "address IPADDRESS, missing UNKNOWN)"
)
_CASES = [
    ("TIMESTAMP(12)", _TS),
    ("TIMESTAMP(12) WITH TIME ZONE", _WIDE),
    ("TIMESTAMP(12) WITH TIME ZONE", _NAMED),
    (
        "TIMESTAMP(12) WITH TIME ZONE",
        NativeTimestamp.from_wire("1969-12-31 23:59:59.123456789012 -03:00"),
    ),
    ("TIME(12)", "12:30:45.123456789012"),
    ("TIME(12) WITH TIME ZONE", "12:30:45.123456789012 -03:00"),
    ("INTERVAL DAY TO SECOND", DayInterval(-1)),
    ("INTERVAL DAY TO SECOND", DayInterval(86400000000000000 - 1)),
    ("INTERVAL YEAR TO MONTH", MonthInterval(-25)),
    ("ARRAY(TIMESTAMP(12))", [_TS, None]),
    ("ARRAY(TIMESTAMP(12))", []),
    ("ARRAY(ARRAY(TIME(12) WITH TIME ZONE))", [[], ["12:30:45.123456789012 +03:00", None], None]),
    ("MAP(TIMESTAMP(12),ARRAY(TIME(12)))", {_TS: ["12:30:45.123456789012", None]}),
    ("MAP(TIMESTAMP(12),ARRAY(TIME(12)))", {}),
    (
        _MIXED,
        (
            _TS,
            b"\x00\xff",
            NativeJSON({"a": [1, True]}),
            NativeJSON(None),
            None,
            "",
            False,
            Decimal("123.450"),
            dt.date(2001, 2, 3),
            UUID("12345678-1234-5678-1234-567812345678"),
            "2001:db8::1",
            None,
        ),
    ),
    (
        "ROW(stamp TIMESTAMP(12), duration INTERVAL DAY TO SECOND, period INTERVAL YEAR TO MONTH)",
        (_TS, DayInterval(-123456789), MonthInterval(14)),
    ),
    (
        "ROW(stamp TIMESTAMP(12), zero BIGINT, negative INTEGER, fixed CHAR(3), "
        "integer_array ARRAY(BIGINT), real DOUBLE)",
        (_TS, 0, -123, "a  ", [1, None], -0.0),
    ),
]


@pytest.mark.parametrize(("native", "value"), _CASES)
def test_native_wire_restores_original_native_values_and_sdk_carriers(native, value):
    encode = wire_expression("v", native)
    restore = restore_expression("w", native)
    assert encode is not None
    assert restore is not None
    engine = WireExpressionEngine()
    encoded = engine.evaluate(parse_one(encode, read="trino"), {"v": value})
    assert isinstance(encoded, str)
    restored = engine.evaluate(parse_one(restore, read="trino"), {"w": encoded})
    original_carrier = _source(native, _protocol(value, native))
    restored_carrier = _source(native, _protocol(restored, native))
    if "INTERVAL YEAR TO MONTH" in native:
        assert original_carrier == restored_carrier
    else:
        assert encode_value(original_carrier) == encode_value(restored_carrier)


@pytest.mark.parametrize("native", [native for native, _value in _CASES])
def test_native_wire_preserves_null_whole_values(native):
    engine = WireExpressionEngine()
    assert (
        engine.evaluate(parse_one(wire_expression("v", native), read="trino"), {"v": None}) is None
    )
    assert (
        engine.evaluate(parse_one(restore_expression("w", native), read="trino"), {"w": None})
        is None
    )


@pytest.mark.parametrize(
    "native",
    [
        "VARCHAR",
        "VARBINARY",
        "ARRAY(BIGINT)",
        "MAP(VARCHAR,ARRAY(DATE))",
        "ROW(x BIGINT,y UNKNOWN)",
    ],
)
def test_fields_without_temporal_leaves_do_not_need_a_wire_carrier(native):
    assert not contains_temporal(native)
    assert wire_expression("v", native) is None
    assert restore_expression("w", native) is None


def test_nested_mixed_row_preserves_json_document_null_and_sql_null_separately():
    native = "ROW(stamp TIMESTAMP(12), document JSON, missing JSON)"
    engine = WireExpressionEngine()
    encoded = engine.evaluate(
        parse_one(wire_expression("v", native), read="trino"), {"v": (_TS, NativeJSON(None), None)}
    )
    assert json.loads(encoded)[1:] == ["null", None]
    restored = engine.evaluate(
        parse_one(restore_expression("w", native), read="trino"), {"w": encoded}
    )
    assert restored[1] == NativeJSON(None)
    assert restored[2] is None


@pytest.mark.parametrize("precision", [3, 6, 12])
def test_zoned_wire_preserves_both_instants_of_a_repeated_local_hour(precision):
    native = f"TIMESTAMP({precision}) WITH TIME ZONE"
    digits = "123456789012"[:precision]
    originals = [
        replace(
            NativeTimestamp.from_wire(f"2024-11-03 {hour}:30:00.{digits} UTC"),
            zone="America/New_York",
        )
        for hour in ("05", "06")
    ]
    engine = WireExpressionEngine()
    carriers = [
        engine.evaluate(parse_one(wire_expression("v", native), read="trino"), {"v": value})
        for value in originals
    ]
    assert carriers[0] != carriers[1]
    restored = [
        engine.evaluate(parse_one(restore_expression("w", native), read="trino"), {"w": value})
        for value in carriers
    ]
    assert restored == originals
    assert restored[1].seconds - restored[0].seconds == 3600


def test_raw_json_wire_rejects_changes_in_observable_object_order():
    native = "ROW(stamp TIMESTAMP(12),document JSON)"
    predicate = parse_one(wire_validation_condition("v", native), read="trino")
    engine = WireExpressionEngine()
    assert engine.evaluate(predicate, {"v": (_TS, NativeJSON({"a": 1, "z": 2}))}) is True
    assert engine.evaluate(predicate, {"v": (_TS, NativeJSON({"z": 2, "a": 1}))}) is False
    assert engine.evaluate(predicate, {"v": (_TS, None)}) is True


def test_json_without_temporal_siblings_uses_connector_safe_wire_storage():
    native = "ARRAY(JSON)"
    value = [NativeJSON({"a": 1}), None]
    engine = WireExpressionEngine()
    encoded = engine.evaluate(parse_one(wire_expression("v", native), read="trino"), {"v": value})
    restored = engine.evaluate(
        parse_one(restore_expression("w", native), read="trino"), {"w": encoded}
    )
    assert restored == value
