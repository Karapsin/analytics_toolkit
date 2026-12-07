"""Scalar and nested SQL conversions reproduce actual source decoder carriers."""

from __future__ import annotations

import re
import struct
from ipaddress import IPv4Address, IPv6Address

import pytest
from analytics_toolkit.sql.backends.ch.http_codec import exact_http_type
from analytics_toolkit.sql.backends.ch.native_source_carrier import (
    requires_native_carrier_checkpoint,
)
from analytics_toolkit.sql.backends.native_copy_precision import native_copy_expression
from analytics_toolkit.sql.backends.native_copy_validation import validate_native_copy
from analytics_toolkit.sql.backends.nested_types import nested_descriptor
from analytics_toolkit.sql.backends.type_resolution import (
    ColumnProfile,
    parse_native_type,
    resolve_profile,
)
from analytics_toolkit.sql.connection.errors import InvalidSqlInputError
from clickhouse_connect.datatypes.registry import get_from_name
from sqlglot import exp

from tests.sql.backends.ch._support.exact_transport import http_query_context, http_source
from tests.sql.backends.native_copy_text_policy import TextProofEngine, _legacy_assignment


def _ip_number(value, version):
    try:
        return int((IPv4Address if version == 4 else IPv6Address)(value))
    except ValueError:
        return None


def install_ip_primitives(connection):
    connection.create_function("IPv4StringToNumOrNull", 1, lambda value: _ip_number(value, 4))
    connection.create_function(
        "IPv6StringToNumOrNull", 1, lambda value: None if _ip_number(value, 6) is None else b"valid"
    )


class CarrierProofEngine(TextProofEngine):
    def evaluate(self, node, environment):
        if isinstance(node, exp.Cast):
            return self.cast_value(
                self.evaluate(node.this, environment), node.to.sql(dialect="clickhouse")
            )
        if isinstance(node, exp.In):
            return self.evaluate(node.this, environment) in [
                self.evaluate(item, environment) for item in node.expressions
            ]
        if isinstance(node, exp.Reverse):
            return self.evaluate(node.this, environment)[::-1]
        if isinstance(node, exp.Concat):
            values = [self.evaluate(item, environment) for item in node.expressions]
            return (
                b"".join(value if isinstance(value, bytes) else value.encode() for value in values)
                if any(isinstance(value, bytes) for value in values)
                else "".join(values)
            )
        if isinstance(node, exp.RegexpLike):
            return bool(
                re.search(
                    self.evaluate(node.expression, environment),
                    self.evaluate(node.this, environment),
                )
            )
        return super().evaluate(node, environment)

    def cast_value(self, value, native):
        if value is None:
            return None
        kind, children = nested_descriptor(native)
        if kind == "array":
            return [self.cast_value(item, children[0][1]) for item in value]
        name = parse_native_type(native).base.name
        if name.startswith(("uint", "int")):
            return int(value)
        if name == "string":
            return value if isinstance(value, bytes) else str(value)
        if name in {"ipv4", "ipv6"}:
            return str((IPv4Address if name == "ipv4" else IPv6Address)(value))
        return value

    def function(self, name, values):
        value = values[0] if values else None
        simple = {
            "translateutf8": lambda: (
                value.decode("utf-8") if isinstance(value, bytes) else value
            ).translate(str.maketrans(values[1], values[2])),
            "replaceregexpall": lambda: re.sub(
                values[1],
                values[2].replace("\\\\", "\\"),
                value.decode("utf-8") if isinstance(value, bytes) else value,
            ),
            "arrayall": lambda: all(value(item) for item in values[1]),
            "reverse": lambda: value[::-1],
            "reinterpretasuint32": lambda: int.from_bytes(value, "little"),
            "ipv4numtostring": lambda: str(IPv4Address(value)),
            "ipv6numtostring": lambda: str(IPv6Address(value)),
            "tofixedstring": lambda: value.ljust(values[1], b"\0"),
            "splitbychar": lambda: values[1].split(value),
        }
        if name in simple:
            return simple[name]()
        if name in {"ipv4stringtonumornull", "ipv6stringtonumornull"}:
            return _ip_number(value, 4 if name.startswith("ipv4") else 6)
        if name == "arrayelement" and values[1] < 0:
            return value[values[1]]
        return super().function(name, values)


def _http_carrier(native, wire):
    return exact_http_type(get_from_name(native), exact_source_values=True).read_column(
        http_source(wire), 1, http_query_context()
    )[0]


def _old_mapping(carrier, source, target):
    profile = ColumnProfile(native_type=source, source_backend="ch")
    profile.add(carrier)
    return resolve_profile(
        profile, "ch", source_type=source, source_backend="ch", authoritative_type=target
    )


def test_http_fixed_string_binary_integer_rejection_applies_inside_arrays():
    source, target = "Array(FixedString(4))", "Array(Int64)"
    raw = b"42\0\0"
    carrier = _http_carrier(source, struct.pack("<Q", 1) + raw)
    assert carrier == [raw]
    with pytest.raises(ValueError, match="integer"):
        _old_mapping(carrier, source, target)
    engine = CarrierProofEngine([raw])
    with pytest.raises(InvalidSqlInputError, match="not lossless"):
        validate_native_copy(
            engine.adapter(),
            engine,
            "checkpoint",
            {"payload": source},
            {"payload": target},
            context={"driver": "http"},
        )


@pytest.mark.parametrize(
    ("raw", "target"),
    [
        (b"\x7f\0\0\x01", "IPv4"),
        (b"\x7f\0\0\x01", "IPv6"),
        (IPv6Address("2001:db8::1").packed, "IPv6"),
    ],
)
def test_http_packed_fixed_string_ip_uses_the_same_old_address_bytes(raw, target):
    source = f"FixedString({len(raw)})"
    carrier = _http_carrier(source, raw)
    expected = _old_mapping(carrier, source, target).convert(carrier)
    engine = CarrierProofEngine(raw)
    validate_native_copy(
        engine.adapter(),
        engine,
        "checkpoint",
        {"payload": source},
        {"payload": target},
        context={"driver": "http"},
    )
    expression = native_copy_expression(
        engine.adapter(), "payload", source, target, context={"driver": "http"}
    )
    actual = (IPv4Address if target == "IPv4" else IPv6Address)(engine.run(expression))
    assert actual.packed == expected.packed


@pytest.mark.parametrize(
    ("value", "target"),
    [("127.000.0.1", "IPv4"), ("::ffff:127.000.0.1", "IPv6"), ("fe80::1%eth0", "IPv6")],
)
def test_strict_text_ip_rejections_are_preserved_before_native_assignment(value, target):
    with pytest.raises(ValueError, match=r"(?:ClickHouse|scope)"):
        _old_mapping(value, "String", target).convert(value)
    engine = CarrierProofEngine(value)
    with pytest.raises(InvalidSqlInputError, match="not lossless"):
        validate_native_copy(
            engine.adapter(), engine, "checkpoint", {"payload": "String"}, {"payload": target}
        )


@pytest.mark.parametrize("target", ["VARCHAR(11)", "CHAR(11)"])
def test_binary_carrier_text_alias_uses_base64_once_in_projection_and_width(target):
    carrier, profile, wire = _legacy_assignment(b"\x98", "String", target)
    assert carrier == b"\x98"
    assert profile.maximum_text_length == 11
    assert wire == b"\x0bbase64:mA=="
    engine = CarrierProofEngine(b"\x98")
    context = {"driver": "native", "strings_encoding": "cp1251"}
    validate_native_copy(
        engine.adapter(),
        engine,
        "checkpoint",
        {"payload": "String"},
        {"payload": target},
        context=context,
    )
    expression = native_copy_expression(
        engine.adapter(), "payload", "String", target, context=context
    )
    assert engine.run(expression) == "base64:mA=="


def test_binary_carrier_text_alias_width_includes_the_base64_prefix():
    with pytest.raises(ValueError, match="text length"):
        _legacy_assignment(b"\x98", "String", "VARCHAR(4)")
    engine = CarrierProofEngine(b"\x98")
    with pytest.raises(InvalidSqlInputError, match="not lossless"):
        validate_native_copy(
            engine.adapter(),
            engine,
            "checkpoint",
            {"payload": "String"},
            {"payload": "VARCHAR(4)"},
            context={"driver": "native", "strings_encoding": "cp1251"},
        )


@pytest.mark.parametrize(
    ("source", "target", "context", "expected"),
    [
        (
            "FixedString(1)",
            "FixedString(1)",
            {"driver": "native", "strings_encoding": "cp1251"},
            True,
        ),
        (
            "FixedString(1)",
            "FixedString(3)",
            {"driver": "native", "strings_encoding": "cp1251"},
            False,
        ),
        (
            "FixedString(2)",
            "FixedString(2)",
            {"driver": "http", "fixed_strings_as_bytes": False},
            True,
        ),
        (
            "FixedString(2)",
            "FixedString(4)",
            {"driver": "http", "fixed_strings_as_bytes": False},
            False,
        ),
        ("FixedString(2)", "FixedString(2)", {"driver": "http"}, False),
        ("FixedString(2)", "FixedString(2)", {"driver": "native"}, False),
        ("FixedString(2)", "String", {"driver": "native", "strings_encoding": "cp1251"}, False),
        (
            "Array(Map(String,Tuple(FixedString(1))))",
            "Array(Map(String,Tuple(FixedString(1))))",
            {"driver": "native", "strings_encoding": "cp1251"},
            True,
        ),
        (
            "Array(Map(String,Tuple(FixedString(1))))",
            "Array(Map(String,Tuple(FixedString(1))))",
            {"driver": "native", "strings_encoding": "cp1251", "strings_as_bytes": True},
            False,
        ),
    ],
)
def test_carrier_checkpoint_filter_uses_only_expanding_decoded_domains(
    source, target, context, expected
):
    assert requires_native_carrier_checkpoint(source, target, context) is expected
