"""Dictionary-presence planning follows SDK carriers and rejects missing metadata."""

from __future__ import annotations

import struct

import pytest
from analytics_toolkit.sql.backends.ch.http_codec import exact_http_type
from analytics_toolkit.sql.backends.ch.native_codec import read_column
from analytics_toolkit.sql.backends.ch.native_json_containers import has_dictionary
from analytics_toolkit.sql.backends.ch.native_text_encoding import _Encoder
from clickhouse_connect.datatypes.registry import get_from_name

from tests.sql.backends.ch._support.exact_transport import (
    BinaryNativeSource,
    http_query_context,
    http_source,
    native_context,
)
from tests.sql.backends.ch._support.native_text_engine import NativeTextEngine
from tests.sql.backends.ch.native_text_opaque import OpaqueExpressionEngine, StoredVariant


@pytest.mark.parametrize("value", [None, 7])
def test_nullable_scalar_carrier_never_triggers_json_tuple_list_normalization(value):
    wire = bytes([value is None]) + struct.pack("<q", value or 0)
    carrier = read_column(native_context(), "Nullable(Int64)", 1, BinaryNativeSource(wire))[0]
    assert carrier == value
    expression = has_dictionary("payload", "Nullable(Int64)", encoder=_Encoder())
    assert expression is not None
    assert NativeTextEngine(value).run(expression) is False


def test_point_alias_remains_a_tuple_without_dictionary_descendants():
    carrier = read_column(
        native_context(), "Point", 1, BinaryNativeSource(struct.pack("<2d", 1.5, 2.0))
    )[0]
    assert carrier == (1.5, 2.0)
    expression = has_dictionary("payload", "Point", encoder=_Encoder())
    assert expression is not None
    assert NativeTextEngine(carrier).run(expression) is False


def test_selected_native_named_tuple_dictionary_codec_requires_json_list_normalization():
    context = native_context()
    context.settings = {"allow_experimental_object_type": True}
    context.client_settings = {**context.client_settings, "namedtuple_as_json": True}
    carrier = read_column(context, "Tuple(id Int64)", 1, BinaryNativeSource(struct.pack("<q", 7)))[
        0
    ]
    assert carrier == {"id": 7}
    expression = has_dictionary(
        "payload", "Tuple(id Int64)", encoder=_Encoder({"named_tuples_as_map": True})
    )
    assert expression is not None
    assert NativeTextEngine((7,)).run(expression) is True


def test_variant_runtime_dictionary_presence_matches_actual_http_carriers():
    native = "Variant(Int64, Map(String, Int64))"
    datatype = exact_http_type(get_from_name(native), exact_source_values=True)
    members = [element.name for element in datatype.element_types]
    wire = struct.pack("<Q", 0) + bytes(
        [members.index("Int64"), members.index("Map(String, Int64)")]
    )
    payloads = {
        "Int64": struct.pack("<q", 7),
        "Map(String, Int64)": struct.pack("<Q", 1) + b"\x01x" + struct.pack("<q", 8),
    }
    wire += b"".join(payloads[member] for member in members)
    carriers = datatype.read_column(http_source(wire), 2, http_query_context())
    assert carriers == [7, {"x": 8}]
    expression = has_dictionary("payload", native, encoder=_Encoder({"driver": "http"}))
    assert expression is not None
    stored = [StoredVariant("Int64", 7), StoredVariant("Map(String, Int64)", {"x": 8})]
    for database, carrier in zip(stored, carriers):
        assert OpaqueExpressionEngine(database).run(expression) == isinstance(carrier, dict)


@pytest.mark.parametrize("native", ["Nullable(Dynamic)", "Tuple(Dynamic, Int64)"])
def test_incomplete_dynamic_metadata_does_not_claim_a_safe_container_shape(native):
    encoder = _Encoder({"driver": "http"})
    encoder.paths["payload"] = ("payload",)
    # A missing inventory cannot be replaced by false, including beneath NULL
    # and tuple wrappers: the same compiled expression serves every source row.
    assert has_dictionary("payload", native, encoder=encoder) is None
