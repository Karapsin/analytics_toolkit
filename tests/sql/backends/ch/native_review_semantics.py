"""Persisted native review regressions use real SDK carriers and SQL evaluation."""

from __future__ import annotations

import json
import struct

import pytest
from analytics_toolkit.sql.backends.ch.native_json_metadata import (
    declared_json_paths,
    typed_json_paths,
)
from analytics_toolkit.sql.backends.ch.native_json_replay import native_json_replay_expression
from analytics_toolkit.sql.backends.ch.native_text_encoding import _Encoder, native_text_expression
from analytics_toolkit.sql.backends.ch.native_text_opaque import _json_value, source_json_serializer
from analytics_toolkit.sql.backends.ch.native_text_timestamps import (
    _dynamic_timestamp,
    _native_json_timestamp,
)
from analytics_toolkit.sql.connection.errors import InvalidSqlInputError
from analytics_toolkit.sql.core.exact_values import ExactTemporal, encode_value
from clickhouse_connect.datatypes import container
from clickhouse_connect.datatypes.registry import get_from_name

from tests.sql.backends.ch._support.exact_transport import http_query_context, http_source
from tests.sql.backends.ch.native_json_replay import ReplayEngine
from tests.sql.backends.ch.native_json_temporal_source import NativeJsonTemporalEngine
from tests.sql.backends.ch.native_json_timezone import _stock_datetime
from tests.sql.backends.ch.native_text_opaque import OpaqueExpressionEngine, StoredVariant
from tests.sql.backends.ch.native_text_read_formats import ReadFormatEngine


@pytest.mark.parametrize("ticks", [-900002500, -750002500, 1073741824000000580])
def test_native_json_timestamp_sql_matches_signed_fraction_and_single_quotient_rounding(ticks):
    carrier = _stock_datetime(ticks, "UTC")
    encoder = _Encoder({"driver": "native"})
    expression = _native_json_timestamp("payload", "DateTime64(9, 'UTC')", encoder)
    assert expression is not None
    actual = NativeJsonTemporalEngine(ExactTemporal(ticks, 9, "UTC")).run(
        encoder.finish(expression)
    )
    assert json.loads(actual) == encode_value(carrier)


@pytest.mark.parametrize("seconds", [1729989000, 1729992600])
def test_http_dynamic_repeated_hour_uses_actual_stock_named_or_fixed_descriptor(seconds):
    native = "DateTime64(9, 'Europe/Berlin')"
    ticks = seconds * 10**9
    carrier = get_from_name(native).read_column(
        http_source(struct.pack("<q", ticks)), 1, http_query_context()
    )[0]
    encoder = _Encoder({"driver": "http", "dynamic_default_timezone": "UTC"})
    expression = _dynamic_timestamp("payload", native, encoder, node=True)
    assert expression is not None
    actual = NativeJsonTemporalEngine(ExactTemporal(ticks, 9, "Europe/Berlin")).run(
        encoder.finish(expression)
    )
    assert json.loads(actual) == encode_value(carrier)


def test_serializer_claiming_standard_name_is_not_a_standard_codec(monkeypatch):
    def custom(_value):
        pytest.fail("Metadata admission must not invoke arbitrary row callbacks")

    custom.__module__ = "orjson"
    custom.__name__ = "dumps"
    monkeypatch.setattr(container, "any_to_json", custom)
    assert source_json_serializer() == "unsupported"


@pytest.mark.parametrize(
    ("native", "mode", "value", "expected"),
    [
        ("Int64", "string", 7, '"7"'),
        ("Nullable(Int64)", "string", None, '"None"'),
        ("UInt64", "signed", 2**64 - 1, "-1"),
    ],
)
def test_tuple_json_child_uses_decoded_numeric_carrier_once(native, mode, value, expected):
    encoder = _Encoder(
        {
            "driver": "http",
            "read_formats": {
                "int64": "string",
                "uint64": mode,
            },
        }
    )
    expression = _json_value("payload", native, "python", encoder)
    assert expression is not None
    assert ReadFormatEngine(value).run(encoder.finish(expression)) == expected


def test_typed_json_declarations_survive_nested_schema_and_null_finalizers():
    native = "JSON(day Date, n Nullable(Int64))"
    assert typed_json_paths(native) == {"day": "DATE", "n": "Nullable(Int64)"}
    assert declared_json_paths({"payload": f"Array({native})"}) == {
        ("payload", "array"): {"day": "DATE", "n": "Nullable(Int64)"}
    }
    context = {
        "driver": "http",
        "native_decoded_replay": True,
        "json_writer_serializer": "python",
        "read_formats": {"int64": "string"},
        "json_paths": {("payload",): {"n": ("Nullable(Int64)",)}},
    }
    expression = native_json_replay_expression(
        "payload", "JSON(n Nullable(Int64))", "JSON", context=context
    )
    assert expression is not None
    assert ReplayEngine({"n": None}).run(expression) == {"n": "None"}


@pytest.mark.parametrize("raw", ["%61", "a"])
@pytest.mark.parametrize("replay", [False, True])
def test_percent_decoded_key_aliases_in_disjoint_rows_never_lose_their_field(raw, replay):
    context = {
        "driver": "http",
        "native_decoded_replay": True,
        "json_writer_serializer": "python",
        "json_paths": {("payload",): {"%61": ("Int64",), "a": ("Int64",)}},
    }
    stored = {raw: StoredVariant("Int64", 7)}
    if replay:
        expression = native_json_replay_expression("payload", "JSON", "JSON", context=context)
        assert ReplayEngine(stored).run(expression) == {"a": 7}
    else:
        expression = native_text_expression("payload", "JSON", context=context)
        assert json.loads(OpaqueExpressionEngine(stored).run(expression))["value"] == [
            "map",
            [[["str", "a"], ["int", "7"]]],
        ]


@pytest.mark.parametrize("replay", [False, True])
def test_same_row_key_collision_fails_instead_of_guessing_the_historical_winner(replay):
    context = {
        "driver": "http",
        "native_decoded_replay": True,
        "json_writer_serializer": "python",
        "json_paths": {("payload",): {"%61": ("Int64",), "a": ("Int64",)}},
    }
    stored = {"%61": StoredVariant("Int64", 1), "a": StoredVariant("Int64", 2)}
    expression = (
        native_json_replay_expression("payload", "JSON", "JSON", context=context)
        if replay
        else native_text_expression("payload", "JSON", context=context)
    )
    with pytest.raises(ValueError, match="key collision requires explicit SQL conversion"):
        (ReplayEngine(stored) if replay else OpaqueExpressionEngine(stored)).run(expression)


@pytest.mark.parametrize(
    ("native", "wire", "mode"),
    [
        ("Int64", struct.pack("<q", 7), "string"),
        ("UInt64", struct.pack("<Q", 2**64 - 1), "signed"),
        ("Nullable(Int64)", b"\x01" + struct.pack("<q", 0), "string"),
        ("Float64", struct.pack("<d", 1.5), "string"),
    ],
)
def test_named_tuple_json_bytes_match_the_actual_formatted_sdk_child(native, wire, mode):
    source_type = f"Tuple(id {native})"
    family = (native[9:-1] if native.startswith("Nullable(") else native).lower()
    carrier = get_from_name(source_type).read_column(
        http_source(wire), 1, http_query_context(query_formats={"Tuple": "json", family: mode})
    )[0]
    assert isinstance(carrier, bytes)
    context = {
        "driver": "http",
        "tuple_format": "json",
        "json_serializer": source_json_serializer(),
        "read_formats": {family: mode},
    }
    expression = native_text_expression("payload", source_type, context=context)
    assert expression is not None
    # The SQL source is the physical tuple; the serializer receives the frozen
    # decoded child mode and publishes the same byte sequence as the old reader.
    stored = (
        None
        if native.startswith("Nullable")
        else struct.unpack(
            "<d" if native == "Float64" else "<Q" if native == "UInt64" else "<q", wire
        )[0],
    )
    assert ReplayEngine(stored).run(expression).encode() == carrier


def test_typed_json_array_uses_fixed_sdk_child_values_instead_of_dynamic_null_fallback():
    carrier = get_from_name("Array(Int64)").read_column(
        http_source(struct.pack("<Qqq", 2, 7, -2)), 1, http_query_context()
    )[0]
    assert carrier == [7, -2]
    context = {
        "driver": "http",
        "native_decoded_replay": True,
        "json_writer_serializer": "python",
        "json_paths": {("payload",): {"items": ("Array(Int64)",)}},
    }
    expression = native_json_replay_expression(
        "payload", "JSON(items Array(Int64))", "JSON", context=context
    )
    assert expression is not None
    assert ReplayEngine({"items": carrier}).run(expression) == {"items": carrier}


def test_deep_json_path_metadata_never_escapes_as_an_unhandled_python_recursion_error():
    context = {
        "driver": "http",
        "native_decoded_replay": True,
        "json_writer_serializer": "python",
        "json_paths": {("payload",): {".".join(["x"] * 2000): ("Int64",)}},
    }
    assert native_text_expression("payload", "JSON", context=context) is None
    with pytest.raises(InvalidSqlInputError, match="explicit SQL conversion before writing"):
        native_json_replay_expression("payload", "JSON", "JSON", context=context)
