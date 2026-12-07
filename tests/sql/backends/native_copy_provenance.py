"""Nested text retains decoder provenance while matching old conversion hints."""

from __future__ import annotations

import struct
from copy import deepcopy
from types import SimpleNamespace

import pytest
from analytics_toolkit.sql.backends.ch.http_codec import exact_http_type
from analytics_toolkit.sql.backends.native_copy_precision import native_copy_expression
from analytics_toolkit.sql.backends.native_copy_validation import native_copy_condition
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
from tests.sql.backends.ch.native_text_opaque import (
    OpaqueExpressionEngine,
    StoredVariant,
    _native_json_wire,
)


class NestedOpaqueEngine(OpaqueExpressionEngine):
    def evaluate(self, node, environment):
        if isinstance(node, exp.Cast):
            target = parse_native_type(node.to.sql(dialect="clickhouse")).base
            if target.name == "dynamic":
                # The shared oracle models the JSON leaf's Dynamic carrier.
                # This helper only strips the final converted container cast.
                return super().evaluate(node, environment)
            assert target.name in {"array", "map", "tuple"}
            assert all(
                parse_native_type(native).base.name == "string"
                for _, native in nested_descriptor(target.original)[1]
            )
            return self.evaluate(node.this, environment)
        return super().evaluate(node, environment)

    def function(self, name, values):
        if name == "mapfromarrays":
            return dict(zip(*values))
        return super().function(name, values)


def _adapter():
    return SimpleNamespace(backend="ch", quote_identifier=lambda name: f'"{name}"')


def test_nested_oracle_preserves_dynamic_leaf_carriers():
    stored = StoredVariant("Int64", 7)
    assert NestedOpaqueEngine(stored).run("CAST(payload AS Dynamic)") is stored


@pytest.mark.parametrize("target", ["Array(Int64)", "Map(String, Int64)", "Tuple(Int64)"])
def test_nested_oracle_still_rejects_nontext_container_targets(target):
    with pytest.raises(AssertionError):
        NestedOpaqueEngine(None).run(f"CAST(payload AS {target})")


def _old_conversion(source, wire, *, target="Array(String)", formats=None):
    carrier = exact_http_type(get_from_name(source), exact_source_values=True).read_column(
        http_source(wire), 1, http_query_context(query_formats=formats)
    )[0]
    profile = ColumnProfile(native_type=source, source_backend="ch")
    profile.add(carrier)
    mapping = resolve_profile(
        profile,
        "ch",
        source_type=source,
        source_backend="ch",
        authoritative_type=target,
        allow_pending_native_assignment=True,
    )
    assert not mapping.native_assignment_required
    assert not mapping.text_fallback
    return carrier, mapping.convert(carrier)


def _json_array_wire():
    source = _native_json_wire(("a", 1), ("z", 2))
    # Array prefix delegates the JSON/Dynamic type prefix, then its offsets
    # precede the flattened JSON row data.
    prefix = 8 + 1 + 2 + 8 + 1 + 6 + 8
    return source[:prefix] + struct.pack("<Q", 1) + source[prefix:]


def _dynamic_array_wire():
    native = b"Map(String, Int64)"
    prefix = struct.pack("<Q", 2) + bytes([1, len(native)]) + native + struct.pack("<Q", 0)
    body = b"\x00" + struct.pack("<Q", 2) + b"\x01a\x01z" + struct.pack("<qq", 1, 2)
    return prefix + struct.pack("<Q", 1) + body


def _opaque_parts(kind):
    if kind == "JSON":
        raw = _native_json_wire(("a", 1), ("z", 2))
        prefix = 8 + 1 + 2 + 8 + 1 + 6 + 8
        return raw[:prefix], raw[prefix:]
    raw = _dynamic_array_wire()
    prefix = 8 + 1 + 1 + len(b"Map(String, Int64)") + 8
    return raw[:prefix], raw[prefix + 8 :]


def _leaf_context(kind, path):
    if kind == "JSON":
        return {"driver": "http", "json_paths": {path: {"a": ("Int64",), "z": ("Int64",)}}}
    return {"driver": "http", "dynamic_types": {path: ("Map(String, Int64)",)}}


def _stored_leaf(kind):
    if kind == "JSON":
        return {"a": StoredVariant("Int64", 1), "z": StoredVariant("Int64", 2)}
    return StoredVariant("Map(String, Int64)", {"a": 1, "z": 2})


@pytest.mark.parametrize("kind", ["JSON", "Dynamic"])
def test_array_opaque_text_matches_actual_old_sdk_profile_and_empty_child_labels(kind):
    source = f"Array({kind})"
    wire = _json_array_wire() if kind == "JSON" else _dynamic_array_wire()
    carrier, expected = _old_conversion(source, wire)
    assert carrier == [{"a": 1, "z": 2}]
    assert expected[0].startswith('{"v":1,"backend":"","type":"","value":["map",')
    context = {"driver": "http"}
    if kind == "JSON":
        context["json_paths"] = {("payload", "array"): {"a": ("Int64",), "z": ("Int64",)}}
        stored = [{"a": StoredVariant("Int64", 1), "z": StoredVariant("Int64", 2)}]
    else:
        context["dynamic_types"] = {("payload", "array"): ("Map(String, Int64)",)}
        stored = [StoredVariant("Map(String, Int64)", {"a": 1, "z": 2})]
    snapshot = deepcopy(context)
    expression = native_copy_expression(
        _adapter(), "payload", source, "Array(String)", context=context
    )
    assert NestedOpaqueEngine(stored).run(expression) == expected
    assert context == snapshot


def test_nested_float_uses_old_blank_labels_while_string_bytes_keep_raw_exemption():
    _carrier, expected = _old_conversion("Array(Float64)", struct.pack("<Qd", 1, 1.5))
    expression = native_copy_expression(
        _adapter(), "payload", "Array(Float64)", "Array(String)", context={"driver": "http"}
    )
    assert NestedOpaqueEngine([1.5]).run(expression) == expected
    raw = b"\xff"
    carrier, expected = _old_conversion(
        "Array(String)", struct.pack("<Q", 1) + b"\x01" + raw, formats={"String": "bytes"}
    )
    assert carrier == expected == [raw]
    context = {
        "driver": "http",
        "source_columns": {
            "payload": {"strings_as_bytes": True},
            "_atk_nested_item": {"strings_as_bytes": False},
        },
    }
    snapshot = deepcopy(context)
    expression = native_copy_expression(
        _adapter(), "payload", "Array(String)", "Array(String)", context=context
    )
    assert NestedOpaqueEngine([raw]).run(expression) == expected
    assert context == snapshot


@pytest.mark.parametrize("kind", ["JSON", "Dynamic"])
@pytest.mark.parametrize("container", ["Map", "Tuple"])
def test_map_and_tuple_opaque_children_use_original_decoder_paths(kind, container):
    prefix, body = _opaque_parts(kind)
    if container == "Map":
        source, target = f"Map(String,{kind})", "Map(String,String)"
        wire = prefix + struct.pack("<Q", 1) + b"\x05outer" + body
        stored = {"outer": _stored_leaf(kind)}
        path = ("payload", "mapvalue")
    else:
        source, target = f"Tuple({kind},Int64)", "Tuple(String,String)"
        wire = prefix + body + struct.pack("<q", 7)
        stored = (_stored_leaf(kind), 7)
        path = ("payload", "tuple", 1)
    carrier, expected = _old_conversion(source, wire, target=target)
    if container == "Map":
        assert carrier == {"outer": {"a": 1, "z": 2}}
    else:
        assert carrier == ({"a": 1, "z": 2}, 7)
    context = _leaf_context(kind, path)
    snapshot = deepcopy(context)
    expression = native_copy_expression(_adapter(), "payload", source, target, context=context)
    assert NestedOpaqueEngine(stored).run(expression) == expected
    assert context == snapshot


@pytest.mark.parametrize("kind", ["JSON", "Dynamic"])
def test_http_named_tuple_conversion_looks_up_target_names_and_preserves_source_paths(kind):
    prefix, body = _opaque_parts(kind)
    source, target = f"Tuple(a Int64,b {kind})", "Tuple(b String,a String)"
    wire = prefix + struct.pack("<q", 7) + body
    carrier, expected = _old_conversion(source, wire, target=target)
    assert carrier == {"a": 7, "b": {"a": 1, "z": 2}}
    assert expected[0].startswith('{"v":1,"backend":"","type":"","value":["map",')
    assert expected[1] == "7"
    context = _leaf_context(kind, ("payload", "tuple", 2))
    expression = native_copy_expression(_adapter(), "payload", source, target, context=context)
    assert NestedOpaqueEngine((7, _stored_leaf(kind))).run(expression) == expected
    with pytest.raises(ValueError, match="Row fields"):
        _old_conversion(source, wire, target="Tuple(c String,a String)")
    with pytest.raises(InvalidSqlInputError, match="Row fields"):
        native_copy_expression(
            _adapter(), "payload", source, "Tuple(c String,a String)", context=context
        )


@pytest.mark.parametrize("kind", ["JSON", "Dynamic"])
@pytest.mark.parametrize("compiler", [native_copy_expression, native_copy_condition])
def test_missing_child_metadata_cannot_fall_back_to_native_cast(kind, compiler):
    with pytest.raises(InvalidSqlInputError, match="cannot fall back to Python"):
        compiler(
            _adapter(), "payload", f"Array({kind})", "Array(String)", context={"driver": "http"}
        )
