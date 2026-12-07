"""Nested String leaves retain decoder provenance while old fallback hints are empty."""

from __future__ import annotations

import json
import struct

import pytest
from analytics_toolkit.sql.backends.ch.http_codec import exact_http_type
from analytics_toolkit.sql.backends.ch.native_text_encoding import native_text_expression
from analytics_toolkit.sql.backends.ch.native_text_opaque import source_json_serializer
from analytics_toolkit.sql.backends.type_resolution import resolve_profile
from analytics_toolkit.sql.backends.value_profiles import ColumnProfile
from clickhouse_connect.datatypes.registry import get_from_name

from tests.sql.backends.ch._support.exact_transport import (
    http_dynamic_module,
    http_query_context,
    http_source,
    http_type_or_unsupported,
)
from tests.sql.backends.ch.native_text_opaque import OpaqueExpressionEngine, StoredVariant

_PATH = ("original", "array")


def _string(value):
    raw = value.encode()
    assert len(raw) < 128
    return bytes([len(raw)]) + raw


def _mapping(source_type, carrier):
    profile = ColumnProfile(native_type=source_type, source_backend="ch")
    profile.add(carrier)
    result = resolve_profile(
        profile,
        "ch",
        source_type=source_type,
        source_backend="ch",
        authoritative_type="Array(String)",
        allow_pending_native_assignment=True,
    )
    assert not result.native_assignment_required
    return result


def _context(**options):
    return {
        "driver": "http",
        "_native_nested_conversion": True,
        "_native_copy_path": _PATH,
        **options,
    }


def test_nested_json_leaf_uses_original_path_and_empty_fallback_hints():
    if http_dynamic_module() is None:
        assert http_type_or_unsupported("Dynamic", "Dynamic") is None
        return
    native = "Array(JSON)"
    prefix = struct.pack("<Q", 2) + b"\x01" + _string("a")
    prefix += struct.pack("<Q", 2) + b"\x01" + _string("Int64") + struct.pack("<Q", 0)
    body = b"\x00" + struct.pack("<qQ", 7, 1) + _string("z") + b"\x09\x0a" + struct.pack("<q", 2)
    wire = prefix + struct.pack("<Q", 1) + body
    source = exact_http_type(get_from_name(native), exact_source_values=True).read_column(
        http_source(wire), 1, http_query_context()
    )[0]
    expected = _mapping(native, source).convert(source)[0]
    context = _context(json_paths={_PATH: {"a": ("Int64",), "z": ("Int64",)}})
    expression = native_text_expression("element", "JSON", context=context)
    assert expression is not None
    engine = OpaqueExpressionEngine(None)
    engine.environment = {
        "element": {"z": StoredVariant("Int64", 2), "a": StoredVariant("Int64", 7)}
    }
    actual = engine.run(expression)
    assert actual == expected
    assert json.loads(actual)["backend"] == json.loads(actual)["type"] == ""


@pytest.mark.parametrize(
    ("member", "payload", "database_value"),
    [
        ("Bool", b"\x01", True),
        ("Float64", struct.pack("<d", 1.5), 1.5),
        ("Array(Int64)", struct.pack("<Qqq", 2, 2, 1), [2, 1]),
    ],
)
def test_nested_dynamic_leaf_keeps_actual_member_codec_with_empty_hints(
    member, payload, database_value
):
    native = "Array(Dynamic)"
    datatype = http_type_or_unsupported(native, "Dynamic")
    if datatype is None:
        return
    prefix = struct.pack("<Q", 2) + b"\x01" + _string(member) + struct.pack("<Q", 0)
    wire = prefix + struct.pack("<Q", 1) + b"\x00" + payload
    source = exact_http_type(datatype, exact_source_values=True).read_column(
        http_source(wire), 1, http_query_context()
    )[0]
    expected = _mapping(native, source).convert(source)[0]
    expression = native_text_expression(
        "element", "Dynamic", context=_context(dynamic_types={_PATH: (member,)})
    )
    assert expression is not None
    engine = OpaqueExpressionEngine(None)
    engine.environment = {"element": StoredVariant(member, database_value)}
    actual = engine.run(expression)
    assert actual == expected
    assert json.loads(actual)["backend"] == json.loads(actual)["type"] == ""


def test_nested_named_tuple_json_bytes_retain_actual_ch_string_exemption():
    native = "Array(Tuple(id Int64))"
    source = exact_http_type(get_from_name(native), exact_source_values=True).read_column(
        http_source(struct.pack("<Qq", 1, 7)),
        1,
        http_query_context(query_formats={"Tuple": "json"}),
    )[0]
    expected = _mapping(native, source).convert(source)[0]
    assert isinstance(expected, bytes)
    context = _context(tuple_format="json", json_serializer=source_json_serializer())
    expression = native_text_expression("element", "Tuple(id Int64)", context=context)
    assert expression is not None
    engine = OpaqueExpressionEngine(None)
    engine.environment = {"element": (7,)}
    assert engine.run(expression).encode() == expected
