"""Evaluate generated Trino SQL against the exact source protocol's scalar carriers."""

from __future__ import annotations

import base64
import datetime as dt
import math
import re
import struct
from decimal import Decimal
from types import SimpleNamespace
from uuid import UUID

import numpy as np
import pytest
from analytics_toolkit.sql.backends.native_text_projection import preproject_native_text
from analytics_toolkit.sql.backends.nested_types import nested_descriptor
from analytics_toolkit.sql.backends.trino.exact_reads import _RowMapper
from analytics_toolkit.sql.backends.trino.native_text_encoding import (
    native_text_expression,
    supports_native_text,
    validation_condition,
)
from analytics_toolkit.sql.backends.type_resolution import ResolvedColumn, parse_native_type
from analytics_toolkit.sql.connection.errors import InvalidSqlInputError
from sqlglot import exp, parse_one


def _signature(native):
    parsed = parse_native_type(native).base
    kind, fields = nested_descriptor(native)
    if kind == "row":
        arguments = [
            {
                "kind": "NAMED_TYPE",
                "value": {"fieldName": {"name": name}, "typeSignature": _signature(child)},
            }
            for name, child in fields
        ]
    elif kind:
        arguments = [{"kind": "TYPE", "value": _signature(child)} for _name, child in fields]
    else:
        arguments = [{"kind": "LONG", "value": int(arg)} for arg in parsed.arguments]
    return {"rawType": parsed.name, "arguments": arguments}


def _source(native, raw):
    return _RowMapper([{"typeSignature": _signature(native)}]).map([[raw]])[0][0]


def _expected(native, raw):
    mapping = ResolvedColumn(
        target_type="VARCHAR", target_backend="trino", source_type=native, source_backend="trino"
    )
    return mapping.convert(_source(native, raw))


class TrinoExpressionEngine:
    """Small independent AST interpreter for the Trino builtins used by encoders.

    It evaluates the emitted SQL and lambda scopes, not a Python mirror of the
    encoder. Live engine scenarios independently cover native function semantics.
    """

    def evaluate(self, node, variables):  # noqa: C901, PLR0911, PLR0912, PLR0915 -- explicit SQL AST instruction dispatch.
        def evaluate(item):
            return self.evaluate(item, variables)

        if isinstance(node, exp.Literal):
            return node.this if node.is_string else int(node.this)
        if isinstance(node, exp.Null):
            return None
        if isinstance(node, exp.Boolean):
            return node.this
        if isinstance(node, (exp.Column, exp.Identifier)):
            return variables[node.name]
        if isinstance(node, exp.Paren):
            return evaluate(node.this)
        if isinstance(node, exp.Cast):
            value = evaluate(node.this)
            if value is None:
                return None
            native = node.args["to"].sql(dialect="trino").upper()
            if native == "VARCHAR":
                if isinstance(value, Decimal):
                    return format(value, "f")
                return str(value).lower() if isinstance(value, bool) else str(value)
            if native == "DOUBLE":
                return float(value)
            raise AssertionError(native)
        if isinstance(node, exp.If):
            return evaluate(node.args["true"] if evaluate(node.this) else node.args["false"])
        if isinstance(node, exp.Case):
            for branch in node.args["ifs"]:
                if evaluate(branch.this):
                    return evaluate(branch.args["true"])
            return evaluate(node.args["default"])
        if isinstance(node, exp.Is):
            return evaluate(node.this) is evaluate(node.expression)
        if isinstance(node, exp.Or):
            return evaluate(node.this) or evaluate(node.expression)
        if isinstance(node, exp.And):
            return evaluate(node.this) and evaluate(node.expression)
        if isinstance(node, exp.Between):
            return evaluate(node.args["low"]) <= evaluate(node.this) <= evaluate(node.args["high"])
        if isinstance(node, exp.Year):
            value = evaluate(node.this)
            return value.year if hasattr(value, "year") else int(value.split("-", 1)[0])
        operators = {
            exp.EQ: lambda a, b: a == b,
            exp.GTE: lambda a, b: a >= b,
            exp.LTE: lambda a, b: a <= b,
            exp.LT: lambda a, b: a < b,
            exp.Sub: lambda a, b: a - b,
            exp.BitwiseAnd: lambda a, b: a & b,
        }
        if type(node) in operators:
            return operators[type(node)](evaluate(node.this), evaluate(node.expression))
        if isinstance(node, exp.Concat):
            parts = [evaluate(item) for item in node.expressions]
            return None if None in parts else "".join(parts)
        if isinstance(node, exp.Array):
            return [evaluate(item) for item in node.expressions]
        if isinstance(node, exp.Map):
            return dict(zip(evaluate(node.args["keys"]), evaluate(node.args["values"])))
        if isinstance(node, exp.Bracket):
            return evaluate(node.this)[evaluate(node.expressions[0])]
        if isinstance(node, exp.Transform):
            source = evaluate(node.this)
            function = node.expression
            name = function.expressions[0].name
            return [self.evaluate(function.this, {**variables, name: item}) for item in source]
        if isinstance(node, exp.ArrayToString):
            return evaluate(node.expression).join(evaluate(node.this))
        if isinstance(node, exp.RegexpReplace):
            source, pattern = evaluate(node.this), evaluate(node.expression)
            function = node.args["replacement"]
            if isinstance(function, exp.Literal):
                return re.sub(pattern, evaluate(function), source)
            name = function.expressions[0].name
            return re.sub(
                pattern,
                lambda match: self.evaluate(
                    function.this, {**variables, name: list(match.groups())}
                ),
                source,
            )
        if isinstance(node, exp.ToBase64):
            return base64.b64encode(evaluate(node.this)).decode("ascii")
        if isinstance(node, exp.JSONFormat):
            return str(evaluate(node.this))
        if isinstance(node, exp.Chr):
            return chr(evaluate(node.expressions[0]))
        if isinstance(node, exp.Hex):
            return evaluate(node.this).hex().upper()
        if isinstance(node, exp.Lower):
            return evaluate(node.this).lower()
        if isinstance(node, exp.Substring):
            return evaluate(node.this)[evaluate(node.args["start"]) - 1 :]
        if isinstance(node, exp.Pad):
            value, length, padding = (
                evaluate(node.this),
                evaluate(node.args["expression"]),
                evaluate(node.args["fill_pattern"]),
            )
            return (value + padding * length)[:length]
        if isinstance(node, exp.IsNan):
            return math.isnan(evaluate(node.this))
        if isinstance(node, exp.Anonymous):
            if node.name.lower() == "all_match":
                source = evaluate(node.expressions[0])
                function = node.expressions[1]
                name = function.expressions[0].name
                return all(
                    self.evaluate(function.this, {**variables, name: item}) for item in source
                )
            values = [evaluate(item) for item in node.expressions]
            functions = {
                "is_infinite": math.isinf,
                "to_ieee754_64": lambda value: struct.pack(">d", value),
                "from_big_endian_64": lambda value: int.from_bytes(value, "big", signed=True),
                "to_big_endian_64": lambda value: value.to_bytes(8, "big", signed=True),
                "bitwise_right_shift": lambda value, count: value >> count,
                "element_at": lambda mapping, key: mapping[key],
                "map_entries": lambda mapping: list(mapping.items()),
                "to_base64": lambda value: base64.b64encode(value).decode("ascii"),
                "json_format": str,
                "rpad": lambda value, length, pad: (value + pad * length)[:length],
            }
            return functions[node.name.lower()](*values)
        raise AssertionError(type(node).__name__)


@pytest.mark.parametrize(
    ("native", "value", "raw"),
    [
        ("BOOLEAN", True, True),
        ("BOOLEAN", False, False),
        ("BOOLEAN", None, None),
        ("BIGINT", 2**63 - 1, str(2**63 - 1)),
        ("UNKNOWN", None, None),
        ("ARRAY(UNKNOWN)", [], []),
        ("ARRAY(UNKNOWN)", [None], [None]),
        ("DECIMAL(6,2)", Decimal("1234.50"), "1234.50"),
        ("VARCHAR", "quote'\"\\\n雪\x1f\x00\\u001F", "quote'\"\\\n雪\x1f\x00\\u001F"),
        ("CHAR(5)", "a", "a    "),
        ("VARBINARY", b"\x00\xff\x01", "AP8B"),
        (
            "UUID",
            UUID("12345678-1234-5678-1234-567812345678"),
            "12345678-1234-5678-1234-567812345678",
        ),
        ("DATE", dt.date(2024, 1, 2), "2024-01-02"),
        ("JSON", '{"v":1,"a":[true,null]}', '{"v":1,"a":[true,null]}'),
        ("JSON", "null", "null"),
        ("ARRAY(BIGINT)", [], []),
        ("ARRAY(BIGINT)", [1, None, -2], [1, None, -2]),
        ("ARRAY(ARRAY(VARCHAR))", [[], ["\x1f", None]], [[], ["\x1f", None]]),
        (
            "MAP(BIGINT,ARRAY(BOOLEAN))",
            {2: [False, None], 1: [True]},
            {"2": [False, None], "1": [True]},
        ),
        ("ROW(x BIGINT,y BOOLEAN)", (1, True), [1, True]),
        (
            "ARRAY(ROW(x VARCHAR,y BIGINT))",
            [("first", 7), (None, None)],
            [["first", 7], [None, None]],
        ),
        ("ARRAY(VARBINARY)", [b"\x00\xff", None], ["AP8=", None]),
        ("ARRAY(JSON)", ["null", '{"a":1}', None], ["null", '{"a":1}', None]),
        ("ARRAY(CHAR(4))", ["雪", "xy", None], ["雪   ", "xy  ", None]),
        ("ARRAY(IPADDRESS)", ["192.0.2.1", "2001:db8::1"], ["192.0.2.1", "2001:db8::1"]),
    ],
)
def test_native_trino_text_matches_exact_source_protocol_carriers(native, value, raw):
    encoded = native_text_expression("v", native)
    assert encoded is not None
    assert supports_native_text(native)
    actual = TrinoExpressionEngine().evaluate(parse_one(encoded, read="trino"), {"v": value})
    assert actual == _expected(native, raw)


@pytest.mark.parametrize(
    "value",
    [
        0.0,
        -0.0,
        1.0,
        1.5,
        1.2,
        -123.25,
        5e-324,
        2.2250738585072014e-308,
        float("inf"),
        float("-inf"),
        float("nan"),
    ],
)
@pytest.mark.parametrize("nested", [False, True])
def test_native_trino_float_text_preserves_ieee_hex_and_null_distinction(value, nested):
    native = "ARRAY(DOUBLE)" if nested else "DOUBLE"
    datum = [value, None] if nested else value
    encoded = native_text_expression("v", native)
    actual = TrinoExpressionEngine().evaluate(parse_one(encoded, read="trino"), {"v": datum})
    expected = _expected(native, datum)
    assert actual == expected


def test_real_text_emulates_protocol_decimal_reparse_before_hex_encoding():
    native = "REAL"
    actual = TrinoExpressionEngine().evaluate(
        parse_one(native_text_expression("v", native), read="trino"), {"v": np.float32(1.2)}
    )
    assert actual == _expected(native, 1.2)


@pytest.mark.parametrize(
    "native",
    [
        "INTERVAL YEAR TO MONTH",
        "ARRAY(INTERVAL YEAR TO MONTH)",
        "MAP(BIGINT,INTERVAL YEAR TO MONTH)",
        "MAP(INTERVAL YEAR TO MONTH,BIGINT)",
        "ROW(x INTERVAL YEAR TO MONTH)",
    ],
)
def test_unproved_native_type_remains_guarded(native):
    assert native_text_expression("v", native) is None
    assert not supports_native_text(native)


def test_native_trino_text_does_not_add_a_container_depth_limit():
    native = "ARRAY(" * 65 + "BIGINT" + ")" * 65
    assert native_text_expression("v", native) is not None
    assert validation_condition("v", native) is not None


@pytest.mark.parametrize(
    ("native", "value"),
    [
        ("BOOLEAN", True),
        ("ARRAY(BOOLEAN)", [True, None]),
        ("ARRAY(BOOLEAN)", None),
        ("MAP(BIGINT,BOOLEAN)", {2: True, 1: None}),
        ("MAP(BIGINT,BOOLEAN)", None),
        ("ROW(x BIGINT,y BOOLEAN)", (2, None)),
        ("ROW(x BIGINT,y BOOLEAN)", None),
    ],
)
def test_native_trino_text_source_validation_accepts_supported_scalar_and_nested_values(
    native, value
):
    condition = validation_condition("v", native)
    assert condition is not None
    assert (
        TrinoExpressionEngine().evaluate(parse_one(condition, read="trino"), {"v": value}) is True
    )


@pytest.mark.parametrize(
    "native",
    [
        "INTERVAL YEAR TO MONTH",
        "ARRAY(INTERVAL YEAR TO MONTH)",
        "MAP(BIGINT,INTERVAL YEAR TO MONTH)",
        "MAP(INTERVAL YEAR TO MONTH,BIGINT)",
        "ROW(x INTERVAL YEAR TO MONTH)",
    ],
)
def test_native_trino_text_source_validation_keeps_unknown_metadata_guard(native):
    assert native_text_expression("v", native) is None
    condition = validation_condition("v", native)
    if condition is not None:
        assert native.startswith("MAP(")
        for value in ({}, None):
            assert (
                TrinoExpressionEngine().evaluate(parse_one(condition, read="trino"), {"v": value})
                is True
            )
    with pytest.raises(InvalidSqlInputError, match="unavailable for the source codec"):
        preproject_native_text(
            SimpleNamespace(backend="trino", quote_identifier=lambda name: f'"{name}"'),
            "SELECT value FROM source",
            {"value": native},
            {"value": "VARCHAR"},
        )


@pytest.mark.parametrize(
    ("value", "valid"),
    [(dt.date.min, True), (dt.date.max, True), (None, True), ("10000-01-01", False)],
)
def test_native_trino_text_date_validation_preserves_source_reader_calendar_domain(value, valid):
    condition = validation_condition("v", "DATE")
    assert (
        TrinoExpressionEngine().evaluate(parse_one(condition, read="trino"), {"v": value}) is valid
    )
    if not valid:
        with pytest.raises(ValueError, match="incompatible with its declared native type") as error:
            _source("DATE", value)
        assert str(value) not in str(error.value)
