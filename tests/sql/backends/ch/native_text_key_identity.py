"""Numeric key SQL is checked against exact arithmetic and real SDK carriers."""

from __future__ import annotations

import math
import re
import struct
from decimal import Decimal
from fractions import Fraction

import pytest
from analytics_toolkit.sql.backends.ch.http_codec import exact_http_type
from analytics_toolkit.sql.backends.ch.native_text_key_identity import key_identity
from analytics_toolkit.sql.backends.native_scalars import NativeFloatNaN
from clickhouse_connect.datatypes.registry import get_from_name
from sqlglot import exp

from tests.sql.backends.ch._support.exact_transport import (
    http_dynamic_wire,
    http_query_context,
    http_source,
    http_type_or_unsupported,
)
from tests.sql.backends.ch._support.native_text_engine import NativeTextEngine


class NumericKeyEngine(NativeTextEngine):
    """Documented arrayFold/UInt256 primitives, independent of identity policy."""

    def evaluate(self, node, environment):
        if isinstance(node, exp.Struct):
            return tuple(self.evaluate(item, environment) for item in node.expressions)
        if isinstance(node, exp.RegexpReplace):
            return re.sub(
                self.evaluate(node.expression, environment),
                self.evaluate(node.args["replacement"], environment),
                self.evaluate(node.this, environment),
            )
        return super().evaluate(node, environment)

    def function(self, name, values):
        if name == "arrayfold":
            operation, *arrays, accumulator = values
            for items in zip(*arrays):
                accumulator = operation(accumulator, *items)
                assert 0 <= accumulator[0] < 2**256
            return accumulator
        if name == "touint256":
            result = int(values[0])
            assert 0 <= result < 2**256
            return result
        if name == "tuple":
            return tuple(values)
        if name == "replaceregexpall":
            return re.sub(values[1], values[2], str(values[0]))
        return super().function(name, values)


def _fraction(token):
    if token == "numeric:0":
        return Fraction(0)
    prefix, coefficient, power2, power5 = token.split(":")
    assert prefix == "numeric"
    coefficient = int(coefficient)
    assert coefficient % 2
    assert coefficient % 5
    return coefficient * Fraction(2) ** int(power2) * Fraction(5) ** int(power5)


_FINITE = [
    ("Bool", False),
    ("Bool", True),
    ("Int8", -1),
    ("UInt8", 1),
    ("UInt64", 2**53 - 1),
    ("UInt64", 2**53),
    ("UInt64", 2**53 + 1),
    ("UInt256", 2**255),
    ("UInt256", 2**256 - 1),
    ("Int256", -(2**255)),
    ("Int256", 2**255 - 1),
    ("Decimal(9,2)", Decimal("1.00")),
    ("Decimal32(2)", Decimal("-1.00")),
    ("Decimal64(2)", Decimal("-0.00")),
    ("Decimal128(20)", Decimal("0.10000000000000000000")),
    ("Decimal256(76)", Decimal("1e-76")),
    ("Decimal(76,0)", Decimal("9" * 76)),
    (
        "Decimal(76,38)",
        Decimal("12345678901234567890123456789012345678.00000000000000000000000000000000000001"),
    ),
    ("Float32", struct.unpack("<f", struct.pack("<f", 0.1))[0]),
    ("Float64", -0.0),
    ("Float64", 0.0),
    ("Float64", 1.0),
    ("Float64", -1.0),
    ("Float64", 0.5),
    ("Float64", 0.1),
    ("Float64", float(2**53)),
    ("Float64", float(2**53 + 1)),
    ("Float64", float(2**255)),
    ("Float64", float(-(2**255))),
    ("Float64", float(2**256 - 1)),
    ("Float64", float.fromhex("0x0.0000000000001p-1022")),
    ("Float64", float.fromhex("0x1.0000000000000p-1022")),
    ("Float64", float.fromhex("0x1.fffffffffffffp+1023")),
]


@pytest.mark.parametrize(("native", "value"), _FINITE)
def test_finite_sql_identity_is_the_exact_python_rational(native, value):
    expression = key_identity("payload", native)
    assert expression is not None
    token = NumericKeyEngine(value).run(expression)
    assert _fraction(token) == Fraction(value)


def test_numeric_identity_equality_matches_every_finite_python_key_pair():
    identities = [
        NumericKeyEngine(value).run(key_identity("payload", native)) for native, value in _FINITE
    ]
    for left, (_left_type, left_value) in enumerate(_FINITE):
        for right, (_right_type, right_value) in enumerate(_FINITE):
            assert (identities[left] == identities[right]) == (left_value == right_value)


@pytest.mark.parametrize(
    ("value", "token"),
    [
        (float("inf"), "numeric:+inf"),
        (float("-inf"), "numeric:-inf"),
        (float("nan"), "numeric:nan"),
        (NativeFloatNaN(float("nan")), "numeric:nan"),
    ],
)
def test_nonfinite_tokens_keep_infinity_sign_and_defer_nan_identity_to_caller(value, token):
    expression = key_identity("payload", "Float64")
    assert NumericKeyEngine(value).run(expression) == token
    if math.isnan(value):
        assert value != value  # noqa: PLR0124 -- NaN key equality, not an isnan test.


@pytest.mark.parametrize(
    "native", ["String", "Array(UInt64)", "Tuple(Int64)", "Dynamic", "Variant(Int64, Float64)"]
)
def test_nonnumeric_members_require_the_callers_hashability_and_recursive_dispatch(native):
    assert key_identity("payload", native) is None


def _dynamic_carrier(native, payload):
    wire = http_dynamic_wire(native, payload)
    datatype = exact_http_type(get_from_name("Dynamic"), exact_source_values=True)
    return datatype.read_column(http_source(wire), 1, http_query_context())[0]


@pytest.mark.parametrize(
    ("native", "wire"),
    [
        ("Bool", b"\x01"),
        ("Int64", struct.pack("<q", 1)),
        ("UInt64", struct.pack("<Q", 2**53 + 1)),
        ("UInt256", (2**256 - 1).to_bytes(32, "little")),
        ("Int256", (-(2**255)).to_bytes(32, "little", signed=True)),
        ("Float64", struct.pack("<d", 1.0)),
        ("Float64", struct.pack("<d", 0.1)),
        ("Float32", struct.pack("<f", 0.1)),
        ("Decimal(9,2)", (100).to_bytes(4, "little", signed=True)),
        ("Decimal(76,4)", (10**75 + 1).to_bytes(32, "little", signed=True)),
    ],
)
def test_dynamic_numeric_identity_matches_actual_http_python_carrier(native, wire):
    if http_type_or_unsupported("Dynamic", "Dynamic") is None:
        return
    carrier = _dynamic_carrier(native, wire)
    token = NumericKeyEngine(carrier).run(key_identity("payload", native))
    assert _fraction(token) == Fraction(carrier)
