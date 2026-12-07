"""Opaque source carriers are checked through actual installed driver decoders."""

from __future__ import annotations

import json
import math
import struct
import sys
from dataclasses import dataclass
from datetime import date, datetime
from io import BytesIO

import pytest
from analytics_toolkit.sql.backends.ch.http_codec import exact_http_type
from analytics_toolkit.sql.backends.ch.native_codec import read_column
from analytics_toolkit.sql.backends.ch.native_text_encoding import _Encoder, native_text_expression
from analytics_toolkit.sql.backends.ch.native_text_key_context import (
    key_hashable_condition,
    key_identity_expression,
)
from analytics_toolkit.sql.backends.ch.native_text_opaque import (
    dynamic_member_sources,
    dynamic_type_sources,
    opaque_node_expression,
    opaque_top_expression,
    source_json_serializer,
)
from analytics_toolkit.sql.backends.native_scalars import NativeFloatNaN
from analytics_toolkit.sql.backends.type_resolution import ResolvedColumn, resolve_profile
from analytics_toolkit.sql.backends.value_profiles import ColumnProfile
from analytics_toolkit.sql.core.exact_values import ExactTemporal, OrderedMapPairs, encode_value
from clickhouse_connect import json_impl
from clickhouse_connect.datatypes import container
from clickhouse_connect.datatypes.registry import get_from_name
from clickhouse_connect.driver.exceptions import NotSupportedError
from clickhouse_driver import errors
from clickhouse_driver.columns.service import get_column_by_spec
from clickhouse_driver.reader import read_binary_bytes
from sqlglot import exp, parse_one

from tests.sql.backends.ch._support.exact_transport import (
    http_dynamic_wire,
    http_query_context,
    http_source,
    http_type_or_unsupported,
    native_context,
)
from tests.sql.backends.ch.native_text_key_identity import NumericKeyEngine


@dataclass(frozen=True)
class StoredVariant:
    member: str
    value: object


@pytest.mark.parametrize(
    ("expression", "values", "expected"),
    [
        ("arraySort(payload)", [3, 1, 2], [1, 2, 3]),
        ("arraySort(payload)", [], []),
        ("arraySort(x -> -x, payload)", [3, 1, 2], [3, 2, 1]),
    ],
)
def test_array_sort_oracle_accepts_normalized_and_lambda_parser_forms(expression, values, expected):
    assert OpaqueExpressionEngine(values).run(expression) == expected


class OpaqueExpressionEngine(NumericKeyEngine):
    def function(self, name, values):  # noqa: PLR0911 -- independent native SQL builtin dispatch.
        if name == "tofloat32":
            return struct.unpack("<f", struct.pack("<f", values[0]))[0]
        if name == "getsubcolumn":
            return values[0].get(values[1], StoredVariant("None", None))
        if name == "jsonallpaths":
            return list(values[0])
        if name == "has":
            return values[1] in values[0]
        if name == "arraysum":
            return sum(values[0])
        if name == "roundbankers":
            return round(values[0])
        if name == "trunc":
            return math.trunc(values[0])
        return super().function(name, values)

    def run(self, expression):
        # SQLGlot needs many Python frames per SQL level. Restore the process
        # setting after one oracle and retain real CH default AST budgets:
        # Core/Defines.h (262144 bytes), Core/Settings.cpp (depth1000/nodes50000).
        saved = sys.getrecursionlimit()
        try:
            sys.setrecursionlimit(max(saved, 5000))
            tree = parse_one(expression, read="clickhouse")
            assert len(expression.encode()) < 262144
            assert max(node.depth for node in tree.walk()) < 1000
            assert sum(1 for _ in tree.walk()) < 50000
            return self.evaluate(tree, self.environment)
        finally:
            sys.setrecursionlimit(saved)

    def evaluate(self, node, environment):  # noqa: C901, PLR0911, PLR0912 -- independent native SQL builtin interpreter.
        if isinstance(node, exp.Cast) and node.to.sql(dialect="clickhouse").lower() == "dynamic":
            return self.evaluate(node.this, environment)
        if isinstance(node, exp.ArrayContains):
            return self.evaluate(node.expression, environment) in self.evaluate(
                node.this, environment
            )
        if isinstance(node, getattr(exp, "Trunc", ())):
            return math.trunc(self.evaluate(node.this, environment))
        if isinstance(node, exp.Floor):
            return math.floor(self.evaluate(node.this, environment))
        if isinstance(node, exp.Length):
            value = self.evaluate(node.this, environment)
            return len(value.encode()) if isinstance(value, str) else len(value)
        if isinstance(node, exp.Substring):
            value = self.evaluate(node.this, environment)
            raw = value.encode() if isinstance(value, str) else value
            start = self.evaluate(node.args["start"], environment) - 1
            length = node.args.get("length")
            selected = (
                raw[start:]
                if length is None
                else raw[start : start + self.evaluate(length, environment)]
            )
            if isinstance(value, str):
                try:
                    return selected.decode()
                except UnicodeDecodeError:
                    return selected
            return selected
        if isinstance(node, exp.Typeof):
            selected = node.this.expressions[0]
            assert selected.name.lower() in {"variantelement", "dynamicelement"}
            return self.evaluate(selected.expressions[1], environment)
        if isinstance(node, exp.Anonymous):
            name = node.name.lower()
            if name in {"varianttype", "dynamictype"}:
                return self.evaluate(node.expressions[0], environment).member
            if name in {"variantelement", "dynamicelement"}:
                stored = self.evaluate(node.expressions[0], environment)
                member = self.evaluate(node.expressions[1], environment)
                assert member == stored.member
                return stored.value
            if name == "totypename":
                # Its type is determined by the extraction declaration, even
                # for unselected Variant branches; no cell is evaluated here.
                selected = node.expressions[0].expressions[0]
                assert selected.name.lower() == "variantelement"
                return self.evaluate(selected.expressions[1], environment)
        return super().evaluate(node, environment)


def _variant_carriers():
    native = "Variant(Int64, String, Array(Bool))"
    original = http_type_or_unsupported(native, "Variant")
    if original is None:
        return None
    datatype = exact_http_type(original, exact_source_values=True)
    members = [element.name for element in datatype.element_types]
    wire = struct.pack("<Q", 0) + bytes(
        [members.index("Int64"), members.index("String"), members.index("Array(Bool)"), 255]
    )
    payloads = {
        "Int64": struct.pack("<q", -7),
        "String": bytes([len("雪".encode())]) + "雪".encode(),
        "Array(Bool)": struct.pack("<Q", 3) + bytes([1, 0, 1]),
    }
    wire += b"".join(payloads[name] for name in members)
    carriers = datatype.read_column(http_source(wire), 4, http_query_context())
    stored = [
        StoredVariant("Int64", -7),
        StoredVariant("String", "雪"),
        StoredVariant("Array(Bool)", [True, False, True]),
        StoredVariant("None", None),
    ]
    return native, carriers, stored


def test_http_variant_sql_matches_actual_driver_source_carriers():
    variant = _variant_carriers()
    if variant is None:
        return
    native, carriers, stored = variant
    mapping = ResolvedColumn(
        target_type="String", target_backend="ch", source_type=native, source_backend="ch"
    )
    encoder = _Encoder({"driver": "http"})
    top = opaque_top_expression("payload", native, encoder=encoder)
    node = opaque_node_expression("payload", native, encoder=encoder)
    for carrier, value in zip(carriers, stored):
        assert OpaqueExpressionEngine(value).run(top) == mapping.convert(carrier)
        assert OpaqueExpressionEngine(value).run(node) == json.dumps(
            encode_value(carrier), ensure_ascii=False, separators=(",", ":")
        )


def test_native_opaque_type_guards_match_actual_driver_factory_rejections():
    for native in ("Dynamic", "Variant(Int64, String)", "AggregateFunction(sum, Int64)"):
        with pytest.raises(errors.UnknownTypeError):
            get_column_by_spec(native, {"context": native_context()}, use_numpy=False)
        assert (
            opaque_top_expression("payload", native, encoder=_Encoder({"driver": "native"})) is None
        )
        assert (
            opaque_node_expression("payload", native, encoder=_Encoder({"driver": "native"}))
            is None
        )


def test_http_aggregate_function_guard_matches_real_unsupported_decoder():
    datatype = http_type_or_unsupported("AggregateFunction(sum, Int64)", "AggregateFunction")
    if datatype is None:
        return
    with pytest.raises(NotSupportedError, match="deserialization not supported"):
        datatype.read_column(http_source(b""), 1, http_query_context())
    assert (
        native_text_expression(
            "payload", "AggregateFunction(sum, Int64)", context={"driver": "http"}
        )
        is None
    )


def _native_json_wire(  # noqa: PLR0913 -- independent Native stream fixture fields.
    promoted,
    shared,
    *,
    dynamic_type="Int64",
    dynamic_payload=None,
    shared_payload=None,
    discriminator=0,
):
    def string(value):
        encoded = value.encode() if isinstance(value, str) else value
        assert len(encoded) < 128
        return bytes([len(encoded)]) + encoded

    dynamic_name, dynamic_value = promoted
    shared_name, shared_value = shared
    prefix = struct.pack("<Q", 2) + b"\x01" + string(dynamic_name)
    prefix += struct.pack("<Q", 2) + b"\x01" + string(dynamic_type) + struct.pack("<Q", 0)
    dynamic_payload = (
        struct.pack("<q", dynamic_value) if dynamic_payload is None else dynamic_payload
    )
    shared_payload = (
        b"\x0a" + struct.pack("<q", shared_value) if shared_payload is None else shared_payload
    )
    body = bytes([discriminator]) + dynamic_payload + struct.pack("<Q", 1)
    body += string(shared_name) + string(shared_payload)
    return prefix + body


class NativeJSONBuffer(BytesIO):
    def read_one(self):
        return self.read(1)[0]

    def read_strings(self, count, encoding=None):
        values = tuple(read_binary_bytes(self) for _ in range(count))
        return values if encoding is None else tuple(value.decode(encoding) for value in values)


def test_json_actual_source_order_depends_on_transport_block_path_promotion():
    first = read_column(
        native_context(), "JSON", 1, NativeJSONBuffer(_native_json_wire(("a", 1), ("z", 2)))
    )[0]
    second = read_column(
        native_context(), "JSON", 1, NativeJSONBuffer(_native_json_wire(("z", 2), ("a", 1)))
    )[0]
    assert first == second == {"a": 1, "z": 2}
    mapping = ResolvedColumn(
        target_type="String", target_backend="ch", source_type="JSON", source_backend="ch"
    )
    assert mapping.convert(first) != mapping.convert(second)
    assert list(first) == ["a", "z"]
    assert list(second) == ["z", "a"]
    context = {
        "driver": "native",
        "json_paths": {("payload",): {"z": ("Int64",), "a": ("Int64",)}},
    }
    expression = native_text_expression("payload", "JSON", context=context)
    expected = mapping.convert(dict(sorted(first.items())))
    for carrier in (first, second):
        stored = {name: StoredVariant("Int64", item) for name, item in carrier.items()}
        assert OpaqueExpressionEngine(stored).run(expression) == expected


def test_selected_http_json_serializer_is_metadata_only_and_identifiable():
    any_to_json = container.any_to_json
    expected = "orjson" if any_to_json.__module__ == "orjson" else source_json_serializer()
    assert source_json_serializer() == expected
    assert isinstance(any_to_json({"v": 1}), bytes)


@pytest.mark.parametrize("serializer", ["python", "orjson"])
def test_http_named_tuple_json_matches_real_sdk_bytes_and_string_target_conversion(
    serializer, monkeypatch
):
    if serializer == "orjson":
        if json_impl.orjson is None:
            return
        serializer_function = json_impl._to_json["orjson"]
    else:
        serializer_function = json_impl._pyjson_to_json
    monkeypatch.setattr(container, "any_to_json", serializer_function)
    assert source_json_serializer() == serializer
    native = "Tuple(id Int64, txt String, flags Array(Bool))"
    text = "雪🙂/\x1f"
    raw = text.encode()
    wire = struct.pack("<q", 7) + bytes([len(raw)]) + raw + struct.pack("<Q", 3) + bytes([1, 0, 1])
    datatype = exact_http_type(get_from_name(native), exact_source_values=True)
    carrier = datatype.read_column(
        http_source(wire), 1, http_query_context(query_formats={"Tuple": "json"})
    )[0]
    assert isinstance(carrier, bytes)
    context = {
        "driver": "http",
        "tuple_format": "json",
        "json_serializer": source_json_serializer(),
    }
    stored = (7, text, [True, False, True])
    expression = native_text_expression("payload", native, context=context)
    mapping = ResolvedColumn(
        target_type="String", target_backend="ch", source_type=native, source_backend="ch"
    )
    actual = OpaqueExpressionEngine(stored).run(expression)
    assert (
        actual.encode()
        == mapping.convert(carrier)
        == serializer_function({"id": 7, "txt": text, "flags": [True, False, True]})
    )
    node = opaque_node_expression("payload", native, encoder=_Encoder(context))
    assert json.loads(OpaqueExpressionEngine(stored).run(node)) == encode_value(carrier)


def test_orjson_named_tuple_datetime_uses_actual_exact_temporal_dataclass_carrier(monkeypatch):
    if json_impl.orjson is None:
        return
    monkeypatch.setattr(container, "any_to_json", json_impl._to_json["orjson"])
    assert source_json_serializer() == "orjson"
    native = "Tuple(t DateTime64(3))"
    datatype = exact_http_type(get_from_name(native), exact_source_values=True)
    carrier = datatype.read_column(
        http_source(struct.pack("<q", -1)), 1, http_query_context(query_formats={"Tuple": "json"})
    )[0]
    context = {
        "driver": "http",
        "tuple_format": "json",
        "json_serializer": source_json_serializer(),
    }
    expression = native_text_expression("payload", native, context=context)
    actual = OpaqueExpressionEngine((ExactTemporal(-1, 3, "UTC"),)).run(expression)
    mapping = ResolvedColumn(
        target_type="String", target_backend="ch", source_type=native, source_backend="ch"
    )
    assert actual.encode() == mapping.convert(carrier)


@pytest.mark.parametrize(
    ("member", "payload", "expected"),
    [
        ("Int64", struct.pack("<q", 7), "7"),
        ("Float64", struct.pack("<d", float("nan")), None),
        ("DateTime64(9)", struct.pack("<q", 1), "1970-01-01T00:00:00"),
    ],
)
def test_http_dynamic_actual_source_members_are_created_after_exact_type_clone(
    member, payload, expected
):
    original = http_type_or_unsupported("Dynamic", "Dynamic")
    if original is None:
        return
    encoded = member.encode()
    wire = struct.pack("<Q", 2) + bytes([1, len(encoded)]) + encoded + struct.pack("<Q", 0)
    wire += b"\x00" + payload
    datatype = exact_http_type(original, exact_source_values=True)
    carrier = datatype.read_column(http_source(wire), 1, http_query_context())[0]
    mapping = ResolvedColumn(
        target_type="String", target_backend="ch", source_type="Dynamic", source_backend="ch"
    )
    assert mapping.convert(carrier) == expected
    if member == "Float64":
        assert math.isnan(carrier)
        assert not isinstance(carrier, NativeFloatNaN)
    elif member == "DateTime64(9)":
        assert isinstance(carrier, datetime)
        assert not isinstance(carrier, ExactTemporal)


def _dynamic_carrier(member, payload, extra_prefix=b""):
    wire = http_dynamic_wire(member, payload, extra_prefix)
    datatype = exact_http_type(get_from_name("Dynamic"), exact_source_values=True)
    return datatype.read_column(http_source(wire), 1, http_query_context())[0]


@pytest.mark.parametrize(
    ("member", "wire", "stored"),
    [
        ("Int64", struct.pack("<q", 7), 7),
        ("Float64", struct.pack("<d", float("nan")), float("nan")),
        ("Float64", struct.pack("<d", -0.0), -0.0),
        ("DateTime64(9)", struct.pack("<q", 1), ExactTemporal(1, 9, "UTC")),
        ("DateTime64(9)", struct.pack("<q", -1), ExactTemporal(-1, 9, "UTC")),
        ("Array(Bool)", struct.pack("<Q", 3) + bytes([1, 0, 1]), [True, False, True]),
        ("Array(Float64)", struct.pack("<Qdd", 2, float("nan"), 1.5), [float("nan"), 1.5]),
        ("Tuple(x Int64, y String)", struct.pack("<q", 7) + b"\x01a", (7, "a")),
        (
            "Map(Int64, String)",
            struct.pack("<Qqqq", 3, 1, 2, 1) + b"\x05first\x03two\x04last",
            OrderedMapPairs(((1, "first"), (2, "two"), (1, "last"))),
        ),
    ],
)
def test_dynamic_sql_dispatch_uses_frozen_member_inventory_and_actual_sdk_carrier(
    member, wire, stored
):
    if http_type_or_unsupported("Dynamic", "Dynamic") is None:
        return
    carrier = _dynamic_carrier(member, wire)
    context = {
        "driver": "http",
        "dynamic_types": {("payload",): (member,)},
        "dynamic_default_timezone": None,
        "dynamic_tz_mode": "naive_utc",
    }
    expression = native_text_expression("payload", "Dynamic", context=context)
    assert expression is not None
    mapping = ResolvedColumn(
        target_type="String", target_backend="ch", source_type="Dynamic", source_backend="ch"
    )
    assert OpaqueExpressionEngine(StoredVariant(member, stored)).run(expression) == mapping.convert(
        carrier
    )


def test_nested_dynamic_inventory_paths_expand_actual_observed_container_members():
    root = ("payload",)
    assert dynamic_type_sources("payload", "Array(Dynamic)") == {
        ("payload", "array"): "arrayJoin(payload)"
    }
    member = "Array(Dynamic)"
    expanded = dynamic_member_sources(root, "payload", member)
    key = ("payload", "dynamic", member, "array")
    assert expanded == {key: "arrayJoin(dynamicElement(payload, 'Array(Dynamic)'))"}
    if http_type_or_unsupported("Dynamic", "Dynamic") is None:
        return
    inner_prefix = struct.pack("<Q", 2) + b"\x01\x05Int64" + struct.pack("<Q", 0)
    carrier = _dynamic_carrier(
        member, struct.pack("<Q", 1) + b"\x00" + struct.pack("<q", 7), inner_prefix
    )
    context = {"driver": "http", "dynamic_types": {root: (member,), key: ("Int64",)}}
    expression = native_text_expression("payload", "Dynamic", context=context)
    stored = StoredVariant(member, [StoredVariant("Int64", 7)])
    expected = ResolvedColumn(
        target_type="String", target_backend="ch", source_type="Dynamic", source_backend="ch"
    ).convert(carrier)
    assert OpaqueExpressionEngine(stored).run(expression) == expected


def test_static_container_dynamic_paths_match_encoder_lambda_provenance():
    native = "Tuple(values Array(Dynamic), marker Map(String, Dynamic))"
    paths = dynamic_type_sources("`payload`", native)
    left = ("payload", "tuple", 1, "array")
    right = ("payload", "tuple", 2, "mapvalue")
    assert set(paths) == {left, right}
    context = {"driver": "http", "dynamic_types": {left: ("Int64",), right: ("String",)}}
    stored = ([StoredVariant("Int64", 7)], {"label": StoredVariant("String", "a")})
    expression = native_text_expression("payload", native, context=context)
    assert expression is not None
    expected = ResolvedColumn(
        target_type="String", target_backend="ch", source_type=native, source_backend="ch"
    ).convert({"values": [7], "marker": {"label": "a"}})
    assert OpaqueExpressionEngine(stored).run(expression) == expected


def test_dynamic_missing_inventory_stays_guarded_but_observed_null_only_is_supported():
    assert native_text_expression("payload", "Dynamic", context={"driver": "http"}) is None
    context = {"driver": "http", "dynamic_types": {("payload",): ("None",)}}
    assert (
        OpaqueExpressionEngine(StoredVariant("None", None)).run(
            native_text_expression("payload", "Dynamic", context=context)
        )
        is None
    )


@pytest.mark.parametrize("key_type", ["Dynamic", "Variant(Bool, Int64)"])
def test_real_exact_map_mixed_numeric_keys_preserve_python_collisions(key_type):
    native = f"Map({key_type}, String)"
    original = http_type_or_unsupported(native, "Dynamic", "Variant")
    if original is None:
        return
    if key_type == "Dynamic":
        prefix = struct.pack("<Q", 2) + b"\x02\x04Bool\x05Int64" + struct.pack("<Q", 0)
    else:
        prefix = struct.pack("<Q", 0)
    wire = prefix + struct.pack("<Q", 2) + bytes([0, 1, 1]) + struct.pack("<q", 1)
    wire += b"\x05first\x06second"
    datatype = exact_http_type(original, exact_source_values=True)
    carrier = datatype.read_column(http_source(wire), 1, http_query_context())[0]
    assert isinstance(carrier, OrderedMapPairs)
    context = {"driver": "http", "dynamic_types": {("payload", "mapkey"): ("Bool", "Int64")}}
    stored = OrderedMapPairs(
        ((StoredVariant("Bool", True), "first"), (StoredVariant("Int64", 1), "second"))
    )
    expression = native_text_expression("payload", native, context=context)
    mapping = ResolvedColumn(
        target_type="String", target_backend="ch", source_type=native, source_backend="ch"
    )
    assert OpaqueExpressionEngine(stored).run(expression) == mapping.convert(carrier)


def test_dynamic_member_map_datetime_keys_reproduce_sdk_microsecond_collisions():
    if http_type_or_unsupported("Dynamic", "Dynamic") is None:
        return
    member = "Map(DateTime64(9), Int64)"
    wire = struct.pack("<Qqqqq", 2, 1, 2, 10, 20)
    carrier = _dynamic_carrier(member, wire)
    assert carrier == {datetime(1970, 1, 1): 20}  # noqa: DTZ001 -- exact SDK UTC-naive carrier oracle.
    stored = OrderedMapPairs(((ExactTemporal(1, 9, "UTC"), 10), (ExactTemporal(2, 9, "UTC"), 20)))
    context = {
        "driver": "http",
        "dynamic_types": {("payload",): (member,)},
        "dynamic_default_timezone": None,
    }
    expression = native_text_expression("payload", "Dynamic", context=context)
    expected = ResolvedColumn(
        target_type="String", target_backend="ch", source_type="Dynamic", source_backend="ch"
    ).convert(carrier)
    assert OpaqueExpressionEngine(StoredVariant(member, stored)).run(expression) == expected


def test_empty_map_with_unhashable_key_type_remains_a_python_dict():
    native = "Map(Array(Int64), String)"
    datatype = exact_http_type(get_from_name(native), exact_source_values=True)
    # The SDK's optional C buffer dereferences its input even for read_array(0)
    # at synthetic EOF; use its real Python buffer for this zero-child fixture.
    carrier = datatype.read_column(
        http_source(struct.pack("<Q", 0), python_buffer=True), 1, http_query_context()
    )[0]
    assert carrier == {}
    expression = native_text_expression("payload", native, context={"driver": "http"})
    assert OpaqueExpressionEngine({}).run(expression) == ResolvedColumn(
        target_type="String", target_backend="ch", source_type=native, source_backend="ch"
    ).convert(carrier)


def test_http_geo_actual_sdk_plain_nan_is_preserved_without_native_float_tag():
    native = "Point"
    original = http_type_or_unsupported(native, "Point")
    if original is None:
        return
    stored = (float("nan"), 1.5)
    datatype = exact_http_type(original, exact_source_values=True)
    carrier = datatype.read_column(
        http_source(struct.pack("<dd", *stored)), 1, http_query_context()
    )[0]
    assert math.isnan(carrier[0])
    assert not isinstance(carrier[0], NativeFloatNaN)
    expression = native_text_expression("payload", native, context={"driver": "http"})
    expected = ResolvedColumn(
        target_type="String", target_backend="ch", source_type=native, source_backend="ch"
    ).convert(carrier)
    assert OpaqueExpressionEngine(stored).run(expression) == expected


def test_nested_geo_and_regular_float_keep_distinct_actual_decoder_nan_carriers():
    native = "Tuple(Point, Float64)"
    original = http_type_or_unsupported(native, "Point")
    if original is None:
        return
    wire = struct.pack("<ddd", float("nan"), 1.5, float("nan"))
    datatype = exact_http_type(original, exact_source_values=True)
    carrier = datatype.read_column(http_source(wire), 1, http_query_context())[0]
    assert not isinstance(carrier[0][0], NativeFloatNaN)
    assert isinstance(carrier[1], NativeFloatNaN)
    stored = ((float("nan"), 1.5), NativeFloatNaN(float("nan")))
    expression = native_text_expression("payload", native, context={"driver": "http"})
    expected = ResolvedColumn(
        target_type="String", target_backend="ch", source_type=native, source_backend="ch"
    ).convert(carrier)
    assert OpaqueExpressionEngine(stored).run(expression) == expected


@pytest.mark.parametrize("words", [(0, 0x8000), (0x7FC1, 0x7FC2)])
def test_bfloat_map_keys_match_actual_plain_float_nan_and_zero_carriers(words):
    native = "Map(BFloat16, String)"
    original = http_type_or_unsupported(native, "BFloat16")
    if original is None:
        return
    wire = struct.pack("<QHH", 2, *words) + b"\x05first\x06second"
    datatype = exact_http_type(original, exact_source_values=True)
    carrier = datatype.read_column(http_source(wire), 1, http_query_context())[0]
    stored = OrderedMapPairs(
        (struct.unpack("<f", struct.pack("<I", word << 16))[0], label)
        for word, label in zip(words, ("first", "second"))
    )
    expression = native_text_expression("payload", native, context={"driver": "http"})
    expected = ResolvedColumn(
        target_type="String", target_backend="ch", source_type=native, source_backend="ch"
    ).convert(carrier)
    assert OpaqueExpressionEngine(stored).run(expression) == expected


def test_qbit_map_keys_are_unhashable_source_lists_even_inside_tuple_keys():
    encoder = _Encoder({"driver": "http"})
    for native in ("QBit(Float32, 2)", "Tuple(Array(Float64), Int64)"):
        expression = key_hashable_condition("payload", native, encoder)
        assert OpaqueExpressionEngine(([1.0, 2.0], 7)).run(expression) is False
    assert (
        key_identity_expression("payload", "QBit(Float32, 2)", encoder) == "'unhashable-source-key'"
    )


@pytest.mark.parametrize("driver", ["native", "http"])
def test_json_object_keys_are_sorted_recursively_after_transport_order_policy(driver):
    stored = {
        "z": StoredVariant("Int64", 9),
        "a.z": StoredVariant("String", "last"),
        "a.a": StoredVariant("Bool", True),
    }
    context = {
        "driver": driver,
        "json_paths": {("payload",): {name: (item.member,) for name, item in stored.items()}},
    }
    expression = native_text_expression("payload", "JSON", context=context)
    expected = ResolvedColumn(
        target_type="String", target_backend="ch", source_type="JSON", source_backend="ch"
    ).convert({"a": {"a": True, "z": "last"}, "z": 9})
    assert OpaqueExpressionEngine(stored).run(expression) == expected
    assert OpaqueExpressionEngine(dict(reversed(list(stored.items())))).run(expression) == expected


def test_native_json_arrays_and_declared_map_leaf_order_are_preserved():
    stored = {
        "z": StoredVariant("Array(Int64)", [3, 1, 2]),
        "a": StoredVariant("Map(String, Int64)", {"z": 9, "a": 1}),
    }
    context = {
        "driver": "native",
        "json_paths": {("payload",): {name: (item.member,) for name, item in stored.items()}},
    }
    expression = native_text_expression("payload", "JSON", context=context)
    expected = ResolvedColumn(
        target_type="String", target_backend="ch", source_type="JSON", source_backend="ch"
    ).convert({"a": {"z": 9, "a": 1}, "z": [3, 1, 2]})
    assert OpaqueExpressionEngine(stored).run(expression) == expected


def test_json_empty_missing_paths_and_unsettled_http_rich_carriers_stay_explicit():
    context = {"driver": "native", "json_paths": {("payload",): {}}}
    expression = native_text_expression("payload", "JSON", context=context)
    expected = ResolvedColumn(
        target_type="String", target_backend="ch", source_type="JSON", source_backend="ch"
    ).convert({})
    assert OpaqueExpressionEngine({}).run(expression) == expected
    assert native_text_expression("payload", "JSON", context={"driver": "native"}) is None
    context = {"driver": "http", "json_paths": {("payload",): {"day": ("Date",)}}}
    assert native_text_expression("payload", "JSON", context=context) is None


def test_nested_qbit_structural_declaration_is_already_rejected_by_old_profile():
    profile = ColumnProfile(native_type="Tuple(QBit(Float32, 2), Int64)", source_backend="ch")
    with pytest.raises(ValueError, match="structural storage type"):
        profile.add(([1.0, 2.0], 7))


@pytest.mark.parametrize(
    ("member", "wire_value", "stored_value"),
    [
        ("Date", struct.pack("<H", 1), date(1970, 1, 2)),
        ("Tuple(Int64, String)", struct.pack("<q", 7) + b"\x01s", (7, "s")),
    ],
)
def test_native_json_stable_rich_leaf_matches_actual_old_source_pipeline(
    member, wire_value, stored_value
):
    wire = _native_json_wire(
        ("z", 0),
        ("marker", 0),
        dynamic_type=member,
        dynamic_payload=wire_value,
        discriminator=1 if member.startswith("Tuple") else 0,
    )
    carrier = read_column(native_context(), "JSON", 1, NativeJSONBuffer(wire))[0]
    profile = ColumnProfile(native_type="JSON", source_backend="ch")
    profile.add(carrier)
    mapping = resolve_profile(
        profile, "ch", source_type="JSON", source_backend="ch", authoritative_type="String"
    )
    context = {
        "driver": "native",
        "json_paths": {("payload",): {"z": (member,), "marker": ("Int64",)}},
    }
    expression = native_text_expression("payload", "JSON", context=context)
    stored = {"z": StoredVariant(member, stored_value), "marker": StoredVariant("Int64", 0)}
    assert OpaqueExpressionEngine(stored).run(expression) == mapping.convert(
        dict(sorted(carrier.items()))
    )
