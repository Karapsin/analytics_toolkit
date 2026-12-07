"""Mapping certificates require complete metadata and match decoded Python keys."""

from __future__ import annotations

import json
import struct
from datetime import date
from fractions import Fraction
from ipaddress import IPv4Address

import pytest
from analytics_toolkit.sql.backends.ch.http_codec import exact_http_type
from analytics_toolkit.sql.backends.ch.native_text_encoding import _Encoder
from analytics_toolkit.sql.backends.ch.native_text_key_context import (
    key_hashable_condition,
    key_identity_expression,
    key_nan_condition,
)
from analytics_toolkit.sql.backends.ch.native_text_opaque import source_json_serializer
from analytics_toolkit.sql.core.exact_values import ExactTemporal, encode_value
from clickhouse_connect.datatypes.registry import get_from_name

from tests.sql.backends.ch._support.exact_transport import (
    http_dynamic_wire,
    http_query_context,
    http_source,
    http_type_or_unsupported,
)
from tests.sql.backends.ch._support.native_text_engine import NativeTextEngine
from tests.sql.backends.ch.native_text_key_identity import _fraction
from tests.sql.backends.ch.native_text_opaque import OpaqueExpressionEngine, StoredVariant
from tests.sql.backends.ch.native_text_read_formats import ReadFormatEngine


class KeyContextEngine(ReadFormatEngine, OpaqueExpressionEngine):
    def function(self, name, values):
        if name == "reinterpret" and values[1] in {"FixedString(4)", "Int32"}:
            return NativeTextEngine.function(self, name, values)
        return super().function(name, values)


def _encoder(context=None):
    encoder = _Encoder({"driver": "http", **(context or {})})
    encoder.paths["payload"] = ("payload",)
    return encoder


@pytest.mark.parametrize(
    "native",
    [
        "Dynamic",
        "Nullable(Dynamic)",
        "LowCardinality(Dynamic)",
        "Tuple(Dynamic)",
        "Variant(Dynamic, Int64)",
    ],
)
def test_missing_nested_inventory_prevents_partial_key_certificates(native):
    # An incomplete checkpoint receipt must not certify a key merely because
    # the surrounding wrapper/tuple is already known.
    for compile_policy in (key_hashable_condition, key_nan_condition, key_identity_expression):
        assert compile_policy("payload", native, _encoder()) is None


@pytest.mark.parametrize("members", [(), ("None",)])
def test_null_only_dynamic_inventory_has_exact_null_identity_and_no_nan(members):
    encoder = _encoder({"dynamic_types": {("payload",): members}})
    value = StoredVariant("None", None)
    assert (
        OpaqueExpressionEngine(value).run(key_hashable_condition("payload", "Dynamic", encoder))
        is True
    )
    assert (
        OpaqueExpressionEngine(value).run(key_nan_condition("payload", "Dynamic", encoder)) is False
    )
    assert json.loads(
        OpaqueExpressionEngine(value).run(key_identity_expression("payload", "Dynamic", encoder))
    ) == ["null"]


@pytest.mark.parametrize("negative_zero", [False, True])
def test_point_alias_key_matches_actual_tuple_hashability_and_zero_equality(negative_zero):
    datatype = http_type_or_unsupported("Point", "Point")
    if datatype is None:
        return
    left = -0.0 if negative_zero else 0.0
    carrier = exact_http_type(datatype, exact_source_values=True).read_column(
        http_source(struct.pack("<2d", left, 1.0)), 1, http_query_context()
    )[0]
    assert carrier == (0.0, 1.0)
    assert hash(carrier) == hash((0.0, 1.0))
    encoder = _encoder()
    assert (
        KeyContextEngine((left, 1.0)).run(key_hashable_condition("payload", "Point", encoder))
        is True
    )
    assert (
        KeyContextEngine((left, 1.0)).run(key_nan_condition("payload", "Point", encoder)) is False
    )
    identity = KeyContextEngine((left, 1.0)).run(
        key_identity_expression("payload", "Point", encoder)
    )
    other = KeyContextEngine((0.0, 1.0)).run(
        key_identity_expression("payload", "Tuple(Float64, Float64)", _encoder())
    )
    assert identity == other


def test_empty_unnamed_tuple_is_a_hashable_non_nan_key():
    carrier = ()
    assert hash(carrier) == hash(())
    encoder = _encoder()
    assert KeyContextEngine(()).run(key_hashable_condition("payload", "Tuple()", encoder)) is True
    assert KeyContextEngine(()).run(key_nan_condition("payload", "Tuple()", encoder)) is False
    assert json.loads(
        KeyContextEngine(()).run(key_identity_expression("payload", "Tuple()", encoder))
    ) == encode_value(carrier)


def test_json_format_named_tuple_key_has_the_real_bytes_or_text_identity():
    native = "Tuple(id Int64, text String)"
    wire = struct.pack("<q", 7) + b"\x03a/b"
    carrier = get_from_name(native).read_column(
        http_source(wire), 1, http_query_context(query_formats={"Tuple": "json"})
    )[0]
    assert isinstance(carrier, (str, bytes))
    encoder = _encoder({"tuple_format": "json", "json_serializer": source_json_serializer()})
    assert (
        KeyContextEngine((7, "a/b")).run(key_hashable_condition("payload", native, encoder)) is True
    )
    identity = key_identity_expression("payload", native, encoder)
    assert json.loads(KeyContextEngine((7, "a/b")).run(identity)) == encode_value(carrier)


@pytest.mark.parametrize("value", [None, 2**64 - 1])
@pytest.mark.parametrize("numeric", [False, True])
def test_signed_nullable_uint_identity_preserves_null_before_integer_certificate(value, numeric):
    native = "Nullable(UInt64)"
    wire = bytes([value is None]) + struct.pack("<Q", value or 0)
    carrier = get_from_name(native).read_column(
        http_source(wire), 1, http_query_context(query_formats={"UInt64": "signed"})
    )[0]
    encoder = _encoder({"registered_formats": {"uint64": "signed"}})
    result = KeyContextEngine(value).run(
        key_identity_expression("payload", native, encoder, numeric=numeric)
    )
    if value is None:
        assert carrier is None
        assert json.loads(result) == ["null"]
    elif numeric:
        assert _fraction(result) == Fraction(carrier)
    else:
        assert json.loads(result) == encode_value(carrier)


@pytest.mark.parametrize(
    ("native", "wire", "stored"),
    [
        ("Enum8('yes'=1)", b"\x01", 1),
        ("Date", struct.pack("<H", 1), date(1970, 1, 2)),
        ("Date32", struct.pack("<i", -1), date(1969, 12, 31)),
        ("IPv4", struct.pack("<I", 0xC0000201), IPv4Address("192.0.2.1")),
        ("DateTime", struct.pack("<I", 1), ExactTemporal(1, 0, "UTC")),
        ("DateTime64(9)", struct.pack("<q", -1), ExactTemporal(-1, 9, "UTC")),
    ],
)
def test_numeric_key_identity_matches_actual_integer_read_format(native, wire, stored):
    datatype = http_type_or_unsupported("Dynamic", "Dynamic")
    if datatype is None:
        return
    family = native.split("(")[0].lower()
    carrier = exact_http_type(datatype, exact_source_values=True).read_column(
        http_source(http_dynamic_wire(native, wire)),
        1,
        http_query_context(query_formats={family + "*": "int"}),
    )[0]
    encoder = _encoder({"read_formats": {family: "int"}})
    result = KeyContextEngine(stored).run(
        key_identity_expression("payload", native, encoder, decoded=True, numeric=True)
    )
    assert _fraction(result) == Fraction(carrier)


def test_dynamic_timestamp_key_requires_timezone_metadata_before_a_certificate():
    assert key_identity_expression("payload", "DateTime64(9)", _encoder(), decoded=True) is None


@pytest.mark.parametrize("numeric", [False, True])
def test_bfloat_key_ignores_unrelated_float32_string_format(numeric):
    # The existing special-carrier SDK oracle establishes its plain float
    # finalizer. Exercise key equality independently of optional type factories.
    carrier = struct.unpack("<f", struct.pack("<I", 0x3FC00000))[0]
    assert carrier == 1.5
    encoder = _encoder({"registered_formats": {"float32": "string"}})
    result = KeyContextEngine(1.5).run(
        key_identity_expression("payload", "BFloat16", encoder, numeric=numeric)
    )
    if numeric:
        assert _fraction(result) == Fraction(carrier)
    else:
        assert json.loads(result) == encode_value(carrier)


@pytest.mark.parametrize("text", ["1", "\x00雪"])
def test_mixed_numeric_key_dispatch_keeps_actual_dynamic_strings_distinct(text):
    datatype = http_type_or_unsupported("Dynamic", "Dynamic")
    if datatype is None:
        return
    payload = text.encode()
    carrier = exact_http_type(datatype, exact_source_values=True).read_column(
        http_source(http_dynamic_wire("String", bytes([len(payload)]) + payload)),
        1,
        http_query_context(),
    )[0]
    expression = key_identity_expression(
        "payload", "String", _encoder(), decoded=True, numeric=True
    )
    token = KeyContextEngine(text).run(expression)
    assert json.loads(token) == encode_value(carrier)
    integer = key_identity_expression("payload", "Int64", _encoder(), numeric=True)
    assert token != KeyContextEngine(1).run(integer)
