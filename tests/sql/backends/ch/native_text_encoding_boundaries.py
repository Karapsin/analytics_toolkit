"""Exact source aliases and incomplete metadata keep the compiler fail-closed."""

from __future__ import annotations

import struct

import pytest
from analytics_toolkit.sql.backends.ch import native_text_encoding as encoding
from analytics_toolkit.sql.backends.ch.http_codec import exact_http_type
from analytics_toolkit.sql.backends.ch.native_codec import read_column
from analytics_toolkit.sql.backends.ch.native_text_opaque import source_json_serializer
from analytics_toolkit.sql.backends.type_resolution import resolve_profile
from analytics_toolkit.sql.backends.value_profiles import ColumnProfile
from clickhouse_connect import json_impl
from clickhouse_connect.datatypes import container
from clickhouse_connect.datatypes.registry import get_from_name

from tests.sql.backends.ch._support.exact_transport import (
    BinaryNativeSource,
    http_query_context,
    http_source,
    native_context,
)
from tests.sql.backends.ch._support.native_text_engine import NativeTextEngine
from tests.sql.backends.ch.native_text_opaque import OpaqueExpressionEngine


def _old_string_assignment(native, carrier):
    profile = ColumnProfile(native_type=native, source_backend="ch")
    profile.add(carrier)
    resolution = resolve_profile(
        profile, "ch", source_backend="ch", source_type=native, authoritative_type="String"
    )
    return resolution.convert(carrier)


@pytest.mark.parametrize("failed_analysis", ["nan", "hashable", "identity"])
def test_map_metadata_analysis_failure_cannot_publish_partial_sql(monkeypatch, failed_analysis):
    native = "Map(Int64, Bool)"
    datatype = exact_http_type(get_from_name(native), exact_source_values=True)
    carrier = datatype.read_column(
        http_source(struct.pack("<QqB", 1, 7, 1)), 1, http_query_context()
    )[0]
    context = {"driver": "http"}
    expression = encoding.native_text_expression("payload", native, context=context)
    assert NativeTextEngine({7: True}).run(expression) == _old_string_assignment(native, carrier)

    analyzer = {
        "nan": "key_nan_condition",
        "hashable": "key_hashable_condition",
        "identity": "key_identity_expression",
    }[failed_analysis]
    inspected = []

    def unavailable(_column, source_type, *_args, **_kwargs):
        inspected.append(source_type)

    monkeypatch.setattr(encoding, analyzer, unavailable)
    assert encoding.native_text_expression("payload", native, context=context) is None
    assert inspected == ["Int64"]


def test_unimplemented_native_target_charset_returns_no_executable_expression():
    # The certified charset contract is intentionally finite. A Bool source
    # needs no String decoder, so this exercises the destination-codec guard.
    assert (
        encoding.native_text_expression(
            "payload", "Bool", context={"driver": "native", "strings_encoding": "latin-1"}
        )
        is None
    )


def test_nested_point_alias_retains_real_native_source_tuple_values():
    native = "Array(Point)"
    stored = [(1.5, -2.0), (0.0, 1.0)]
    # Tuple children are columnar inside the Array's flattened value stream.
    wire = struct.pack("<Q4d", 2, 1.5, 0.0, -2.0, 1.0)
    carrier = read_column(native_context(), native, 1, BinaryNativeSource(wire))[0]
    assert carrier == stored
    expression = encoding.native_text_expression("payload", native, context={"driver": "native"})
    assert expression is not None
    assert NativeTextEngine(stored).run(expression) == _old_string_assignment(native, carrier)


def test_named_tuple_json_inside_array_uses_actual_sdk_serializer(monkeypatch):
    monkeypatch.setattr(container, "any_to_json", json_impl._pyjson_to_json)
    native = "Array(Tuple(id Int64))"
    datatype = exact_http_type(get_from_name(native), exact_source_values=True)
    carrier = datatype.read_column(
        http_source(struct.pack("<Q2q", 2, 7, -1)),
        1,
        http_query_context(query_formats={"Tuple": "json"}),
    )[0]
    context = {
        "driver": "http",
        "tuple_format": "json",
        "json_serializer": source_json_serializer(),
    }
    expression = encoding.native_text_expression("payload", native, context=context)
    assert expression is not None
    assert OpaqueExpressionEngine([(7,), (-1,)]).run(expression) == _old_string_assignment(
        native, carrier
    )
