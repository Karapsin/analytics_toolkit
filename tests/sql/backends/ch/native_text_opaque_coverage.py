"""Behavioral coverage for opaque codecs' metadata and carrier boundaries."""

from __future__ import annotations

import json
import struct
from dataclasses import replace
from datetime import date
from ipaddress import IPv4Address, IPv6Address
from uuid import UUID

import pytest
from analytics_toolkit.sql.backends.ch import native_text_opaque as opaque
from analytics_toolkit.sql.backends.ch.http_codec import exact_http_type
from analytics_toolkit.sql.backends.ch.native_http_timezone import resolve_http_timezone
from analytics_toolkit.sql.backends.ch.native_text_encoding import _Encoder
from analytics_toolkit.sql.backends.type_resolution import ResolvedColumn
from analytics_toolkit.sql.core.exact_values import ExactTemporal, encode_value
from clickhouse_connect import json_impl
from clickhouse_connect.datatypes import container
from clickhouse_connect.datatypes.registry import get_from_name

from tests.sql.backends.ch._support.exact_transport import http_query_context, http_source
from tests.sql.backends.ch.native_text_opaque import OpaqueExpressionEngine, StoredVariant


def encoder(context=None):
    result = _Encoder({"driver": "http", **(context or {})})
    result.paths["payload"] = ("payload",)
    return result


def run(expression, value, codec):
    assert expression is not None
    return OpaqueExpressionEngine(value).run(codec.finish(expression))


def test_metadata_root_rejects_sql_expressions_instead_of_inventing_column_identity():
    with pytest.raises(ValueError, match="requires a column identifier"):
        opaque.source_path("concat(a, b)")


@pytest.mark.parametrize(
    ("native", "expected"),
    [
        ("SimpleAggregateFunction(any, Dynamic)", {("payload",): "payload"}),
        ("Nullable(Int64)", {}),
        ("LowCardinality(String)", {}),
        (
            "Variant(Int64, Array(Dynamic))",
            {
                (
                    "payload",
                    "variant",
                    "Array(Dynamic)",
                    "array",
                ): "arrayJoin(variantElement(payload, 'Array(Dynamic)'))"
            },
        ),
    ],
)
def test_dynamic_inventory_traverses_storage_wrappers_and_only_declared_members(native, expected):
    assert opaque.dynamic_type_sources("payload", native) == expected


@pytest.mark.parametrize(
    ("module", "name", "expected"),
    [
        ("ujson", "dumps", "unsupported"),
        ("application", "_ujson_to_json", "unsupported"),
        ("application", "custom_serializer", "unsupported"),
    ],
)
def test_serializer_metadata_does_not_call_the_selected_serializer(
    monkeypatch, module, name, expected
):
    def forbidden_callback(value):
        pytest.fail(f"metadata inspection invoked serializer with {value!r}")

    forbidden_callback.__module__ = module
    forbidden_callback.__name__ = name
    monkeypatch.setattr(container, "any_to_json", forbidden_callback)
    assert opaque.source_json_serializer() == expected


@pytest.mark.parametrize("serializer", ["python", "ujson", "orjson"])
def test_json_string_matches_ascii_surrogate_and_slash_contract(serializer):
    value = 'é🙂/\n"' + ("\x7f" if serializer == "python" else "")
    codec = encoder()
    expression = opaque._json_string("payload", serializer, codec)
    expected = json.dumps(value, ensure_ascii=serializer != "orjson", separators=(",", ":"))
    if serializer == "ujson":
        expected = expected.replace("/", "\\/")
    assert run(expression, value, codec) == expected
    assert opaque._json_literal(value, serializer) == opaque._literal(expected)


@pytest.mark.parametrize(
    ("native", "value", "expected"),
    [
        ("SimpleAggregateFunction(any, Int64)", 7, "7"),
        ("LowCardinality(String)", "é", '"\\u00e9"'),
        ("Nullable(String)", None, "null"),
        ("Nullable(String)", "x", '"x"'),
        ("Nothing", None, "null"),
        ("Array(Int64)", [1, -2], "[1,-2]"),
        ("Tuple(Int64, String)", (7, "x"), '[7,"x"]'),
    ],
)
def test_ordinary_json_codec_recurses_through_supported_carrier_shapes(native, value, expected):
    codec = encoder()
    assert run(opaque._json_value("payload", native, "python", codec), value, codec) == expected


@pytest.mark.parametrize(
    ("native", "context"),
    [
        ("String", {"strings_as_bytes": True}),
        ("FixedString(2)", {}),
        ("Array(IPv4)", {}),
        ("Tuple(IPv4, Int64)", {}),
        ("Tuple(named Int64)", {}),
        ("Nullable(IPv4)", {}),
        ("Map(String, Int64)", {}),
    ],
)
def test_ordinary_json_requires_a_supported_serializer_carrier(native, context):
    # Python's ordinary JSON encoder cannot serialize bytes or IP objects;
    # named nested Tuple=json values are already bytes at the outer serializer.
    assert opaque._json_value("payload", native, "python", encoder(context)) is None


@pytest.mark.parametrize("source_format", ["native", "int"])
def test_enum_json_uses_the_actual_selected_enum_carrier(source_format):
    native = "Enum8('first'=1, 'second'=2)"
    datatype = get_from_name(native)
    carrier = datatype.read_column(
        http_source(b"\x02"),
        1,
        http_query_context(query_formats={"Enum8": source_format}),
    )[0]
    codec = encoder({"read_formats": {"enum8": source_format}})
    result = run(opaque._json_value("payload", native, "python", codec), carrier, codec)
    assert result == json.dumps(carrier)


@pytest.mark.parametrize("serializer", ["python", "orjson"])
def test_named_tuple_json_unnamed_child_matches_real_source_and_string_mapping(
    monkeypatch, serializer
):
    serializer_function = json_impl._pyjson_to_json
    if serializer == "orjson":
        assert json_impl.orjson is not None
        serializer_function = json_impl.orjson.dumps
    monkeypatch.setattr(container, "any_to_json", serializer_function)
    native = "Tuple(pair Tuple(Int64, String), tail Int64)"
    wire = struct.pack("<q", 7) + b"\x01x" + struct.pack("<q", 9)
    carrier = exact_http_type(get_from_name(native), exact_source_values=True).read_column(
        http_source(wire), 1, http_query_context(query_formats={"Tuple": "json"})
    )[0]
    codec = encoder({"tuple_format": "json", "json_serializer": serializer})
    expression = opaque._tuple_json("payload", native, codec)
    mapping = ResolvedColumn(
        target_type="String", target_backend="ch", source_type=native, source_backend="ch"
    )
    assert run(expression, ((7, "x"), 9), codec).encode() == mapping.convert(carrier)


@pytest.mark.parametrize(
    ("native", "context"),
    [
        ("Tuple(x Int64)", {"driver": "native"}),
        ("Tuple(x Int64)", {"tuple_format": "native"}),
        ("Tuple(x Int64)", {"json_serializer": "custom"}),
        ("String", {}),
        ("Tuple()", {}),
        ("Tuple(Int64)", {}),
        ("Tuple(ip IPv4)", {}),
    ],
)
def test_named_tuple_json_refuses_missing_mode_or_unserializable_children(native, context):
    codec = encoder({"tuple_format": "json", "json_serializer": "python", **context})
    assert opaque._tuple_json("payload", native, codec) is None


@pytest.mark.parametrize(
    ("native", "context", "expected"),
    [
        (
            "DateTime64(9, 'Europe/Paris')",
            {"dynamic_column_timezones": {"payload": "Asia/Tokyo"}},
            "Asia/Tokyo",
        ),
        ("DateTime64(9, 'Europe/Paris')", {}, "Europe/Paris"),
        ("DateTime", {"dynamic_default_timezone": None}, None),
        ("DateTime", {"dynamic_default_timezone": "UTC", "dynamic_utc_naive": True}, None),
        ("DateTime", {"dynamic_default_timezone": "UTC", "dynamic_utc_naive": False}, "UTC"),
    ],
)
def test_dynamic_timezone_precedence_is_bound_to_original_source_column(native, context, expected):
    codec = encoder({"dynamic_default_timezone": "Europe/Berlin", **context})
    assert opaque._dynamic_zone("payload", native, codec) == expected


def test_timestamp_encoders_require_the_effective_source_timezone_receipt():
    codec = encoder()
    assert opaque._dynamic_timestamp("payload", "DateTime64(9)", codec, node=True) is None
    assert opaque._native_json_timestamp("payload", "DateTime64(9)", codec) is None


@pytest.mark.parametrize("label", [None, "Dynamic"])
@pytest.mark.parametrize(
    ("native", "value", "expected"),
    [
        ("SimpleAggregateFunction(any, Int64)", 7, 7),
        ("LowCardinality(String)", "text", "text"),
        ("Nullable(Int64)", None, None),
        ("Nullable(Int64)", 7, 7),
        ("DateTime64(9)", ExactTemporal(-7, 9), -7),
    ],
)
def test_dynamic_value_retains_raw_decoder_wrappers_and_integer_timestamp_mode(
    native, value, expected, label
):
    codec = encoder({"read_formats": {"datetime64": "int"}})
    expression = opaque._dynamic_value("payload", native, codec, source_label=label, depth=0)
    actual = run(expression, value, codec)
    assert (
        json.loads(actual) == encode_value(expected)
        if label is None
        else actual == (None if expected is None else str(expected))
    )


@pytest.mark.parametrize("label", [None, "Dynamic"])
def test_dynamic_numeric_string_mode_precedes_physical_numeric_tags(label):
    codec = encoder({"read_formats": {"int64": "string"}})
    expression = opaque._dynamic_value("payload", "Int64", codec, source_label=label, depth=0)
    actual = run(expression, 7, codec)
    assert actual == ('["str","7"]' if label is None else "7")


@pytest.mark.parametrize("label", [None, "Dynamic"])
@pytest.mark.parametrize("stored", [StoredVariant("Int64", 7), StoredVariant("None", None)])
def test_raw_dynamic_variant_decoder_handles_present_and_null_members(label, stored):
    codec = encoder()
    expression = opaque._dynamic_variant(
        "payload", "Variant(Int64, String)", codec, source_label=label, depth=0
    )
    actual = run(expression, stored, codec)
    expected = (
        encode_value(stored.value)
        if label is None
        else (None if stored.value is None else str(stored.value))
    )
    assert (json.loads(actual) if label is None else actual) == expected


@pytest.mark.parametrize(
    "native",
    [
        "Nullable(JSON)",
        "Array(JSON)",
        "Tuple(Int64, JSON)",
        "Variant(Int64, JSON)",
        "Map(String, JSON)",
        "Tuple(named Int64)",
    ],
)
def test_raw_dynamic_conversion_fails_closed_without_child_carrier_metadata(native):
    codec = encoder({"tuple_format": "json"})
    assert opaque._dynamic_value("payload", native, codec, source_label=None, depth=0) is None


def test_native_json_tuple_requires_a_positive_container_carrier_classification(monkeypatch):
    codec = encoder({"driver": "native"})
    codec.paths["payload"] = ("payload", "json", "nested")
    monkeypatch.setattr(opaque, "has_dictionary", lambda *args, **kwargs: None)
    assert (
        opaque._dynamic_value("payload", "Tuple(Int64)", codec, source_label=None, depth=0) is None
    )


def test_dynamic_member_with_unbound_timestamp_codec_has_no_native_cast_fallback():
    codec = encoder({"dynamic_types": {("payload",): ("DateTime64(9)",)}})
    assert opaque.opaque_node_expression("payload", "Dynamic", encoder=codec) is None


def test_json_string_mode_is_not_confused_with_a_decoded_object_carrier():
    codec = encoder({"read_formats": {"json": "string"}, "json_paths": {("payload",): {}}})
    assert opaque.opaque_node_expression("payload", "JSON", encoder=codec) is None


def test_opaque_json_node_and_raw_dynamic_json_use_sorted_object_nodes():
    codec = encoder({"json_paths": {("payload",): {"z": ("String",), "a": ("Int64",)}}})
    stored = {"z": StoredVariant("String", "x"), "a": StoredVariant("Int64", 7)}
    expected = encode_value({"a": 7, "z": "x"})
    expression = opaque.opaque_node_expression("payload", "JSON", encoder=codec)
    assert json.loads(run(expression, stored, codec)) == expected
    expression = opaque._dynamic_value("payload", "JSON", codec, source_label="JSON", depth=0)
    assert json.loads(run(expression, stored, codec))["value"] == expected


def test_opaque_http_variant_top_uses_the_source_type_label():
    codec = encoder()
    expression = opaque.opaque_top_expression(
        "payload", "Variant(Int64, String)", encoder=codec, source_label="source variant"
    )
    assert run(expression, StoredVariant("Int64", 7), codec) == "7"


@pytest.mark.parametrize(
    ("native", "value"),
    [
        ("Date", date(2024, 2, 29)),
        ("Date32", date(1900, 1, 1)),
        ("UUID", UUID("01234567-89ab-cdef-0123-456789abcdef")),
    ],
)
def test_orjson_supported_calendar_and_uuid_carriers_match_real_serializer(native, value):
    assert json_impl.orjson is not None
    codec = encoder()
    actual = run(opaque._json_value("payload", native, "orjson", codec), value, codec)
    assert actual.encode() == json_impl.orjson.dumps(value)


@pytest.mark.parametrize(
    ("native", "value"),
    [
        ("Date", date(2024, 2, 29)),
        ("IPv4", IPv4Address("192.0.2.1")),
        ("IPv6", IPv6Address("2001:db8::1")),
    ],
)
def test_selected_string_carriers_are_json_strings_in_the_tuple_serializer(native, value):
    codec = encoder({"read_formats": {native.lower(): "string"}})
    actual = run(opaque._json_value("payload", native, "python", codec), value, codec)
    assert actual == json.dumps(str(value))


def test_ipv4_integer_mode_matches_the_actual_http_decoder():
    address = IPv4Address("192.0.2.1")
    carrier = get_from_name("IPv4").read_column(
        http_source(struct.pack("<I", int(address))),
        1,
        http_query_context(query_formats={"IPv4": "int"}),
    )[0]
    codec = encoder({"read_formats": {"ipv4": "int"}})
    actual = run(opaque._json_value("payload", "IPv4", "python", codec), address, codec)
    assert actual == json.dumps(carrier)


def test_explicit_fixed_string_unicode_carrier_is_serializable():
    codec = encoder({"fixed_strings_as_bytes": False})
    actual = run(opaque._json_value("payload", "FixedString(2)", "python", codec), "é", codec)
    assert actual == json.dumps("é")


class TimezoneExpressionEngine(OpaqueExpressionEngine):
    def function(self, name, values):
        if name == "totimezone":
            return replace(values[0], timezone=values[1])
        if name == "timezoneoffset":
            return int(values[0].calendar_datetime().utcoffset().total_seconds())
        return super().function(name, values)


@pytest.mark.parametrize("zone", [None, "UTC", "Europe/Berlin"])
@pytest.mark.parametrize("node", [True, False])
def test_dynamic_timestamp_node_and_top_match_truncated_source_datetime(zone, node):
    codec = encoder({"dynamic_default_timezone": zone, "dynamic_utc_naive": False})
    value = ExactTemporal(1700000000123456789, 9, zone)
    carrier = value.calendar_datetime()
    if zone is not None:
        carrier = carrier.astimezone(resolve_http_timezone(zone))
    expression = opaque._dynamic_timestamp("payload", "DateTime64(9)", codec, node=node)
    assert expression is not None
    actual = TimezoneExpressionEngine(value).run(codec.finish(expression))
    if node:
        assert json.loads(actual) == encode_value(carrier)
    else:
        expected = carrier if zone is None else value.calendar_datetime(utc=True)
        assert actual == expected.isoformat()


@pytest.mark.parametrize("native", ["Tuple(Int64)", "Tuple(Map(String, Int64))"])
def test_native_json_tuple_normalization_only_changes_tuples_containing_dictionaries(native):
    codec = encoder({"driver": "native"})
    codec.paths["payload"] = ("payload", "json", "nested")
    value = (7,) if native == "Tuple(Int64)" else ({"key": 7},)
    expected = value if native == "Tuple(Int64)" else list(value)
    expression = opaque._dynamic_value("payload", native, codec, source_label=None, depth=0)
    assert json.loads(run(expression, value, codec)) == encode_value(expected)


def test_json_leaf_missing_its_recursive_dynamic_inventory_fails_closed():
    codec = encoder({"driver": "native", "json_paths": {("payload",): {"a": ("Dynamic",)}}})
    assert opaque.opaque_node_expression("payload", "JSON", encoder=codec) is None
