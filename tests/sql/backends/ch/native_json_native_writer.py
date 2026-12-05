"""Native JSON replay is proved through the real SDK's OBJECT_V2 writer."""

from __future__ import annotations

import json
import math
import struct
from io import BytesIO
from types import SimpleNamespace

import pytest
from analytics_toolkit.sql.backends.ch.insert import normalize_typed_row
from analytics_toolkit.sql.backends.ch.native_codec import read_column
from analytics_toolkit.sql.backends.ch.native_json_native_writer import native_json_writer_leaf_sql
from analytics_toolkit.sql.backends.ch.native_text_encoding import _Encoder
from analytics_toolkit.sql.backends.type_resolution import resolve_profile
from analytics_toolkit.sql.backends.value_profiles import ColumnProfile
from clickhouse_driver import errors
from clickhouse_driver.bufferedwriter import BufferedSocketWriter
from clickhouse_driver.columns.service import get_column_by_spec, write_column
from clickhouse_driver.varint import write_varint
from clickhouse_driver.writer import write_binary_str, write_binary_uint64

from tests.sql.backends.ch._support.exact_transport import BinaryNativeSource, native_context
from tests.sql.backends.ch.native_text_float_repr import FloatExpressionEngine
from tests.sql.backends.ch.native_text_opaque import OpaqueExpressionEngine


class _MapPairs(list):
    def items(self):
        return list(self)

    def keys(self):
        return [key for key, _value in self]

    def values(self):
        return [value for _key, value in self]


def _source_carrier(member, value):
    stream = BytesIO()
    write_binary_uint64(2, stream)
    write_varint(1, stream)
    write_binary_str("value", stream)
    write_binary_uint64(2, stream)
    write_varint(1, stream)
    write_binary_str(member, stream)
    write_binary_uint64(0, stream)
    stream.write(bytes([int(member > "SharedVariant")]))
    _source_value(stream, member, value)
    stream.write(struct.pack("<Q", 0))
    return read_column(native_context(), "JSON", 1, BinaryNativeSource(stream.getvalue()))[0]


def _source_value(stream, member, value):
    if member.startswith("Map("):
        chunks = []
        output = BufferedSocketWriter(SimpleNamespace(sendall=chunks.append), 1024)
        column = get_column_by_spec(member, {"context": native_context()})
        column.write_data([value], output)
        output.flush()
        stream.write(b"".join(chunks))
    elif member.startswith("Array("):
        write_binary_uint64(len(value), stream)
        child = member[6:-1]
        if child.startswith("Nullable("):
            stream.write(bytes(int(item is None) for item in value))
            child = child[9:-1]
        for item in value:
            _source_value(
                stream,
                child,
                "" if item is None and child == "String" else 0 if item is None else item,
            )
    elif member == "String":
        write_binary_str(value, stream)
    else:
        formats = {"Int64": "q", "UInt64": "Q", "Bool": "?", "Float32": "f", "Float64": "d"}
        stream.write(struct.pack("<" + formats[member], value))


class NativeWriterExpressionEngine(OpaqueExpressionEngine, FloatExpressionEngine):
    def function(self, name, values):
        if name == "accuratecast":
            assert values[1] == "Int64"
            if not -(2**63) <= values[0] < 2**63:
                message = "Native JSON Int64 writer range"
                raise ValueError(message)
            return int(values[0])
        return super().function(name, values)


def _sql_leaf(member, stored):
    encoder = _Encoder({"driver": "native"})
    encoded = native_json_writer_leaf_sql("payload", member, encoder=encoder)
    assert encoded is not None
    return NativeWriterExpressionEngine(stored).run(encoder.finish(encoded))


def _profile_and_prepare(carrier):
    profile = ColumnProfile(native_type="JSON", source_backend="ch")
    profile.add(carrier)
    mapping = resolve_profile(
        profile,
        "ch",
        source_type="JSON",
        source_backend="ch",
        authoritative_type="JSON",
        allow_pending_native_assignment=True,
    )
    assert not mapping.native_assignment_required
    assert not mapping.text_fallback
    return normalize_typed_row(
        ("payload",), (mapping.convert(carrier),), {"payload": "JSON"}, native_transport=True
    )[0]


def _native_writer_readback(prepared):
    chunks = []
    output = BufferedSocketWriter(SimpleNamespace(sendall=chunks.append), 1024)
    context = native_context()
    write_column(context, "payload", "JSON", [prepared], output)
    output.flush()
    wire = BinaryNativeSource(b"".join(chunks))
    assert wire.getvalue()[:8] == struct.pack("<Q", 2)
    column = get_column_by_spec("JSON", {"context": context})
    column.read_state_prefix(wire)
    members = dict(
        zip(
            column.sorted_dynamic_paths,
            (tuple(child.variant_specs) for child in column.dynamic_columns),
        )
    )
    result = column.read_data(1, wire)[0]
    assert not wire.read()
    return result, members


@pytest.mark.parametrize(
    ("member", "value", "written_type", "python_type"),
    [
        ("Int64", 7, "Int64", int),
        ("Int64", -7, "Int64", int),
        ("Int64", -(2**63), "Int64", int),
        ("Int64", 2**63 - 1, "Int64", int),
        ("UInt64", 7, "Int64", int),
        ("String", '7 / snow雪 "quote"', "String", str),
        ("Bool", True, "Bool", bool),
        ("Bool", False, "Bool", bool),
        ("Float64", 1.0, "Float64", float),
        ("Float64", -0.0, "Float64", float),
        ("Float64", 1.5, "Float64", float),
        ("Float32", 0.1, "Float64", float),
    ],
)
def test_native_json_replay_actual_source_profile_v2_writer_preserves_primitive_categories(
    member, value, written_type, python_type
):
    source = _source_carrier(member, value)
    prepared = _profile_and_prepare(source)
    result, members = _native_writer_readback(prepared)
    assert result == source
    assert type(result["value"]) is python_type
    assert members == {"value": (written_type,)}
    sql_value = json.loads(_sql_leaf(member, source["value"]))
    assert sql_value == result["value"]
    assert type(sql_value) is python_type
    if isinstance(value, float):
        assert result["value"].hex() == source["value"].hex()
        assert sql_value.hex() == result["value"].hex()


@pytest.mark.parametrize("value", [float("inf"), -float("inf")])
def test_native_json_replay_actual_profile_and_v2_writer_preserve_infinity(value):
    source = _source_carrier("Float64", value)
    prepared = _profile_and_prepare(source)
    result, members = _native_writer_readback(prepared)
    assert math.isinf(result["value"])
    assert math.copysign(1, result["value"]) == math.copysign(1, value)
    assert members == {"value": ("Float64",)}
    with pytest.raises(ValueError, match="requires explicit SQL conversion"):
        _sql_leaf("Float64", value)


def test_native_json_replay_ordinary_nan_is_normalized_to_none_then_omitted_by_v2_writer():
    source = _source_carrier("Float64", float("nan"))
    assert math.isnan(source["value"])
    prepared = _profile_and_prepare(source)
    assert prepared == {"value": None}
    assert _native_writer_readback(prepared) == ({}, {})


def test_native_json_replay_old_map_leaf_decodes_to_dict_then_v2_writer_flattens_paths():
    member = "Map(String, Int64)"
    source = _source_carrier(member, {"x": 7})
    assert source == {"value": {"x": 7}}
    assert type(source["value"]) is dict
    prepared = _profile_and_prepare(source)
    assert prepared == {"value": {"x": 7}}
    assert _native_writer_readback(prepared) == (
        {"value": {"x": 7}},
        {"value.x": ("Int64",)},
    )
    assert json.loads(_sql_leaf(member, {"x": 7})) == {"x": 7}


@pytest.mark.parametrize(
    ("member", "stored", "expected", "paths"),
    [
        (
            "Map(String, Int64)",
            _MapPairs([("x", 7), ("y", 9), ("x", 8)]),
            {"x": 8, "y": 9},
            {"value.x": ("Int64",), "value.y": ("Int64",)},
        ),
        (
            "Map(String, Nullable(Int64))",
            {"x": None, "y": 7},
            {"y": 7},
            {"value.y": ("Int64",)},
        ),
        (
            "Map(String, UInt64)",
            _MapPairs([("x", 2**64 - 1), ("x", 7)]),
            {"x": 7},
            {"value.x": ("Int64",)},
        ),
        (
            "Map(String, Float64)",
            {"x": float("nan"), "y": 1.5},
            {"y": 1.5},
            {"value.y": ("Float64",)},
        ),
        (
            "Map(String, Array(Nullable(Int64)))",
            {"x": [7, None]},
            {"x": [7, 0]},
            {"value.x": ("Array(Nullable(Int64))",)},
        ),
    ],
)
def test_native_json_replay_map_sql_matches_real_dict_dedup_null_and_array_rules(
    member, stored, expected, paths
):
    source = _source_carrier(member, stored)
    prepared = _profile_and_prepare(source)
    replayed, members = _native_writer_readback(prepared)
    assert replayed == {"value": expected}
    assert members == paths
    sql_value = json.loads(_sql_leaf(member, stored))
    assert sql_value == expected
    assert list(sql_value) == list(expected)


def test_native_json_replay_map_dotted_key_matches_old_v2_unescaped_path():
    member = "Map(String, Int64)"
    source = _source_carrier(member, {"x.y": 7})
    assert source == {"value": {"x.y": 7}}
    prepared = _profile_and_prepare(source)
    assert _native_writer_readback(prepared) == (
        {"value": {"x": {"y": 7}}},
        {"value.x.y": ("Int64",)},
    )
    # JSONExtractTree.cpp:1743-49 appends raw key to the dotted path when
    # owned normalization fixes json_type_escape_dots_in_keys=0.
    assert json.loads(_sql_leaf(member, {"x.y": 7})) == {"x.y": 7}


@pytest.mark.parametrize(
    "native",
    [
        "Map(Int64, Int64)",
        "Map(String, Tuple(Int64))",
        "Map(String, Map(String, Int64))",
        "Array(Map(String, Int64))",
        "Map(String, Array(Map(String, Int64)))",
    ],
)
def test_native_json_replay_unproved_map_containers_remain_uncertified(native):
    encoder = _Encoder({"driver": "native"})
    assert native_json_writer_leaf_sql("payload", native, encoder=encoder) is None


@pytest.mark.parametrize("value", [2**63, 2**64 - 1])
def test_native_json_replay_old_v2_writer_rejects_integer_outside_int64_range(value):
    source = _source_carrier("UInt64", value)
    prepared = _profile_and_prepare(source)
    with pytest.raises(errors.TypeMismatchError, match="Column payload"):
        _native_writer_readback(prepared)
    with pytest.raises(ValueError, match="Native JSON Int64 writer range"):
        _sql_leaf("UInt64", source["value"])


@pytest.mark.parametrize(
    ("member", "value", "expected", "written_type"),
    [
        ("Array(Int64)", [7, -7], [7, -7], "Array(Nullable(Int64))"),
        ("Array(Nullable(Int64))", [7, None, -7], [7, 0, -7], "Array(Nullable(Int64))"),
        ("Array(Nullable(Int64))", [None, None], [None, None], "Array(Nullable(String))"),
        ("Array(Int64)", [], [], "Array(Nullable(String))"),
        (
            "Array(Nullable(Float64))",
            [1.5, None, float("nan")],
            [1.5, 0.0, 0.0],
            "Array(Nullable(Float64))",
        ),
        (
            "Array(Nullable(Float64))",
            [None, float("nan")],
            [None, None],
            "Array(Nullable(String))",
        ),
        ("Array(Nullable(Bool))", [True, None, False], [True, False], "Array(Nullable(Bool))"),
        ("Array(Nullable(Bool))", [None, None], [None, None], "Array(Nullable(String))"),
        ("Array(Nullable(String))", ["a", None], ["a", None], "Array(Nullable(String))"),
    ],
)
def test_native_json_replay_array_sql_matches_actual_preparation_and_v2_writer(
    member, value, expected, written_type
):
    source = _source_carrier(member, value)
    prepared = _profile_and_prepare(source)
    replayed, members = _native_writer_readback(prepared)
    assert replayed == {"value": expected}
    # This is actual binary writer metadata. On CH v26.3.15.4-lts,
    # JSONExtractTree.cpp:1529 invokes SchemaInferenceUtils.cpp:1333,1357:
    # recursive Nothing -> String plus schema-nullability preserves the
    # all-null/empty Array(Nullable(String)) under default format settings.
    # Live integration separately checks the server's destination subtype.
    assert members == {"value": (written_type,)}
    sql_value = json.loads(_sql_leaf(member, source["value"]))
    assert sql_value == expected
    assert [type(item) for item in sql_value] == [type(item) for item in expected]
