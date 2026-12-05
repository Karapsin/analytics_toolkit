"""SQL Python-float notation agrees with the old HTTP SDK's actual carrier."""

from __future__ import annotations

import math
import struct
from decimal import ROUND_HALF_EVEN, Decimal, localcontext
from functools import lru_cache

import pytest
from analytics_toolkit.sql.backends.ch.http_codec import exact_http_type
from analytics_toolkit.sql.backends.ch.native_text_float_repr import python_float_text_expression
from analytics_toolkit.sql.backends.type_resolution import resolve_profile
from analytics_toolkit.sql.backends.value_profiles import ColumnProfile
from clickhouse_connect.datatypes.registry import get_from_name
from sqlglot import exp, parse_one

from tests.sql.backends.ch._support.exact_transport import http_query_context, http_source
from tests.sql.backends.ch._support.native_text_engine import NativeTextEngine


def _shortest_decimal(value: float) -> Decimal:
    """Independent exact nearest-even search for a round-tripping coefficient.

    This is a primitive fake of Dragonbox's mathematical contract, not Python
    repr/str and not the production SQL normalization algorithm.
    """
    exact = Decimal.from_float(abs(value))
    with localcontext() as context:
        context.prec = 1100
        for count in range(1, 18):
            quantum = Decimal(1).scaleb(exact.adjusted() - count + 1)
            rounded = exact.quantize(quantum, rounding=ROUND_HALF_EVEN)
            candidates = [rounded - quantum, rounded, rounded + quantum]
            valid = [
                candidate
                for candidate in candidates
                if candidate > 0 and float(candidate) == abs(value)
            ]
            if valid:
                # Power-of-two rounding intervals can be asymmetric. Search
                # both adjacent decimal candidates before choosing nearest/even.
                closest = min(
                    valid,
                    key=lambda candidate: (
                        abs(candidate - exact),
                        candidate.as_tuple().digits[-1] % 2,
                    ),
                )
                return closest.normalize()
    pytest.fail("binary64 must round-trip with at most 17 significant digits")


def _clickhouse_float_text(value: float) -> str:
    if math.isnan(value):
        return "nan"
    sign = "-" if math.copysign(1, value) < 0 else ""
    if math.isinf(value):
        return sign + "inf"
    if value == 0:
        return sign + "0"
    shortest = _shortest_decimal(value)
    exponent = shortest.adjusted()
    if -6 <= exponent <= 20:
        return sign + format(shortest, "f")
    digits = "".join(map(str, shortest.as_tuple().digits))
    fraction = "." + digits[1:] if len(digits) > 1 else ""
    return sign + digits[0] + fraction + "e" + str(exponent)


class FloatExpressionEngine(NativeTextEngine):
    def run(self, expression):
        return self.evaluate(self._parsed(expression), self.environment)

    @staticmethod
    @lru_cache(maxsize=8)
    def _parsed(expression):
        return parse_one(expression, read="clickhouse")

    def evaluate(self, node, environment):
        if isinstance(node, exp.Greatest):
            return max(self.evaluate(item, environment) for item in [node.this, *node.expressions])
        return super().evaluate(node, environment)

    def function(self, name, values):
        if name == "tostring" and isinstance(values[0], float):
            return _clickhouse_float_text(values[0])
        if name == "toint32orzero":
            return int(values[0]) if values[0] else 0
        if name == "arrayelement" and values[1] > len(values[0]):
            return ""
        primitives = {
            "splitbychar": lambda separator, value: value.split(separator),
            "replaceall": lambda value, pattern, replacement: value.replace(pattern, replacement),
            "repeat": lambda value, count: value * count,
            "isinfinite": math.isinf,
        }
        primitive = primitives.get(name)
        return primitive(*values) if primitive is not None else super().function(name, values)


def _adjacent(value, direction):
    bits = struct.unpack("<Q", struct.pack("<d", value))[0]
    return struct.unpack("<d", struct.pack("<Q", bits + direction))[0]


def _old_http_string_carrier(native, value):
    binary = struct.pack("<f" if native == "Float32" else "<d", value)
    context = http_query_context(query_formats={native.lower() + "*": "string"})
    datatype = exact_http_type(get_from_name(native))
    carrier = datatype.read_column(http_source(binary), 1, context)[0]
    stored = struct.unpack("<f" if native == "Float32" else "<d", binary)[0]
    profile = ColumnProfile(native_type=native, source_backend="ch")
    profile.add(carrier)
    mapping = resolve_profile(
        profile,
        "ch",
        source_backend="ch",
        source_type=native,
        authoritative_type="String",
    )
    return stored, carrier, mapping.convert(carrier)


@pytest.mark.parametrize(
    "value",
    [
        0.0,
        -0.0,
        1.0,
        -1.0,
        1.5,
        0.1,
        1e-4,
        1e-5,
        1e-6,
        1e-7,
        1e-8,
        1e15,
        1e16,
        1e17,
        1e20,
        1e21,
        1e22,
        1e23,
        2e16 + 8,
        1.2345678901234568e18,
        float.fromhex("0x1.fffffffffffffp+51"),
        float.fromhex("0x1.fffffffffffffp+52"),
        float.fromhex("0x1.0000000000000p+53"),
        float.fromhex("0x1.0000000000001p+53"),
        float.fromhex("0x1.0000000000000p-1022"),
        float.fromhex("0x0.0000000000001p-1022"),
        float.fromhex("0x1.fffffffffffffp+1023"),
        2.9802322387695312e-8,
        _adjacent(1e-4, -1),
        _adjacent(1e-4, 1),
        _adjacent(1e16, -1),
        _adjacent(1e16, 1),
        float("inf"),
        -float("inf"),
        float("nan"),
        struct.unpack(">d", bytes.fromhex("fff8000000000042"))[0],
    ],
)
def test_float64_sql_matches_old_sdk_profile_and_string_conversion(value):
    stored, carrier, expected = _old_http_string_carrier("Float64", value)
    assert carrier == str(stored)
    expression = python_float_text_expression("payload")
    assert FloatExpressionEngine(stored).run(expression) == expected


@pytest.mark.parametrize(
    "value",
    [
        0.0,
        -0.0,
        0.1,
        -0.1,
        1e-4,
        1e-5,
        1e15,
        1e16,
        2**24 + 2,
        float.fromhex("0x1p-149"),
        float.fromhex("0x1.fffffep+127"),
        float("inf"),
        -float("inf"),
        float("nan"),
    ],
)
def test_float32_sql_formats_promoted_driver_float_rather_than_native_float32_digits(value):
    stored, carrier, expected = _old_http_string_carrier("Float32", value)
    assert carrier == str(stored)
    assert FloatExpressionEngine(stored).run(python_float_text_expression("payload")) == expected


@pytest.mark.parametrize(
    ("value", "native_text", "python_text"),
    [
        (1.0, "1", "1.0"),
        (-0.0, "-0", "-0.0"),
        (1e-5, "0.00001", "1e-05"),
        (1e16, "10000000000000000", "1e+16"),
        (1e22, "1e22", "1e+22"),
    ],
)
def test_fake_primitive_exercises_real_native_and_python_notation_differences(
    value, native_text, python_text
):
    assert _clickhouse_float_text(value) == native_text
    assert FloatExpressionEngine(value).run(python_float_text_expression("payload")) == python_text
