"""Decoded HTTP JSON replay SQL agrees with actual reader/profile/writer output."""

from __future__ import annotations

import json
import struct

import pytest
from analytics_toolkit.sql.backends.ch.http_codec import exact_http_type
from analytics_toolkit.sql.backends.ch.insert import normalize_typed_row
from analytics_toolkit.sql.backends.ch.native_json_replay import (
    capture_json_writer_metadata,
    native_json_replay_expression,
)
from analytics_toolkit.sql.backends.type_resolution import resolve_profile
from analytics_toolkit.sql.backends.value_profiles import ColumnProfile
from analytics_toolkit.sql.connection.errors import InvalidSqlInputError
from clickhouse_connect import json_impl
from clickhouse_connect.datatypes import base
from clickhouse_connect.datatypes import format as source_formats
from clickhouse_connect.datatypes.registry import get_from_name
from clickhouse_connect.driver.insert import InsertContext
from clickhouse_driver.reader import read_binary_bytes
from sqlglot import exp

from tests.sql.backends.ch._support.exact_transport import (
    http_dynamic_module,
    http_query_context,
    http_source,
)
from tests.sql.backends.ch.native_json_native_writer import (
    _native_writer_readback,
    _profile_and_prepare,
    _source_carrier,
)
from tests.sql.backends.ch.native_text_opaque import (
    NativeJSONBuffer,
    OpaqueExpressionEngine,
    StoredVariant,
    _native_json_wire,
)
from tests.sql.backends.ch.native_text_read_formats import ReadFormatEngine

dynamic = http_dynamic_module()


def _legacy_writer_unavailable():
    if dynamic is not None:
        return False
    assert capture_json_writer_metadata("http") == {
        "json_writer_serializer": "unsupported",
        "json_writer_format": "native",
    }
    return True


class ReplayEngine(OpaqueExpressionEngine, ReadFormatEngine):
    def function(self, name, values):
        if name == "accuratecast":
            assert values[1] == "Int64"
            if not -(2**63) <= values[0] < 2**63:
                message = "Native JSON Int64 writer range"
                raise ValueError(message)
            return int(values[0])
        return super().function(name, values)

    def evaluate(self, node, environment):
        if isinstance(node, exp.Cast) and node.args["to"].this == exp.DataType.Type.JSON:
            return json.loads(self.evaluate(node.this, environment))
        return super().evaluate(node, environment)


def _serializer(function):
    return (
        "orjson"
        if function.__module__ == "orjson"
        else "ujson"
        if "ujson" in function.__name__
        else "python"
    )


def _writer_value(value):
    value = normalize_typed_row(["payload"], (value,), {"payload": "JSON"}, native_transport=False)[
        0
    ]
    column = get_from_name("JSON")
    context = InsertContext(
        "_json_replay_proof", ["payload"], [column], data=[[value]], column_oriented=False
    )
    context.start_column("payload")
    encoded = bytearray()
    column.write_column([value], encoded, context)
    reader = NativeJSONBuffer(encoded)
    assert int.from_bytes(reader.read(8), "little") == 1
    result = json.loads(read_binary_bytes(reader))
    assert not reader.read()
    return result


def _old_writer(wire):
    source = exact_http_type(get_from_name("JSON"), exact_source_values=True).read_column(
        http_source(wire), 1, http_query_context()
    )[0]
    profile = ColumnProfile(native_type="JSON", source_backend="ch")
    profile.add(source)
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
    return _writer_value(mapping.convert(source))


def _formats(monkeypatch, modes):
    monkeypatch.setattr(base, "ch_read_formats", dict(base.ch_read_formats))
    monkeypatch.setattr(source_formats, "ch_read_formats", base.ch_read_formats)
    for native, mode in modes.items():
        source_formats.set_read_format(native, mode)


def _context(types, modes, column="payload", path=None):
    return {
        "driver": "http",
        "native_decoded_replay": True,
        "json_writer_serializer": _serializer(dynamic.any_to_json) if dynamic else "python",
        "registered_formats": {native.lower(): mode for native, mode in modes.items()},
        "json_paths": {(path or (column,)): {key: (native,) for key, native in types.items()}},
        **({"_native_copy_path": path} if path is not None else {}),
    }


@pytest.mark.parametrize("column", ["payload", "_atk_text_1"])
def test_decoded_json_numeric_string_replay_matches_actual_sdk_writer(monkeypatch, column):
    if _legacy_writer_unavailable():
        return
    modes = {"Int64": "string"}
    _formats(monkeypatch, modes)
    expected = _old_writer(_native_json_wire(("a", 7), ("z", 2)))
    assert expected == {"a": "7", "z": "2"}
    context = _context({"a": "Int64", "z": "Int64"}, modes, column)
    expression = native_json_replay_expression(f"`{column}`", "JSON", "JSON", context=context)
    assert expression is not None
    stored = {"a": StoredVariant("Int64", 7), "z": StoredVariant("Int64", 2)}
    engine = ReplayEngine(None)
    engine.environment = {column: stored}
    assert engine.run(expression) == expected


def test_signed_uint64_replay_does_not_apply_unrelated_int64_string_mode(monkeypatch):
    if _legacy_writer_unavailable():
        return
    modes = {"UInt64": "signed", "Int64": "string"}
    _formats(monkeypatch, modes)
    maximum = 2**64 - 1
    wire = _native_json_wire(
        ("a", 7), ("z", 0), shared_payload=b"\x04" + struct.pack("<Q", maximum)
    )
    expected = _old_writer(wire)
    assert expected == {"a": "7", "z": -1}
    context = _context({"a": "Int64", "z": "UInt64"}, modes)
    expression = native_json_replay_expression("payload", "JSON", "JSON", context=context)
    assert (
        ReplayEngine({"a": StoredVariant("Int64", 7), "z": StoredVariant("UInt64", maximum)}).run(
            expression
        )
        == expected
    )


@pytest.mark.parametrize("serializer", ["selected", "python"])
def test_replay_preserves_stable_primitive_siblings_and_selected_writer(monkeypatch, serializer):
    if _legacy_writer_unavailable():
        return
    if serializer == "python":
        monkeypatch.setattr(dynamic, "any_to_json", json_impl._pyjson_to_json)
    modes = {"Int64": "string"}
    _formats(monkeypatch, modes)

    def string(value):
        raw = value.encode() if isinstance(value, str) else value
        assert len(raw) < 128
        return bytes([len(raw)]) + raw

    declarations = (("a", "Int64"), ("b", "Bool"), ("f", "Float64"))
    prefix = struct.pack("<Q", 2) + b"\x03" + b"".join(string(name) for name, _ in declarations)
    prefix += b"".join(
        struct.pack("<Q", 2) + b"\x01" + string(native) + struct.pack("<Q", 0)
        for _, native in declarations
    )
    text = "雪/\x00"
    body = b"\x00" + struct.pack("<q", 7) + b"\x00\x01" + b"\x00" + struct.pack("<d", 1.25)
    body += struct.pack("<Q", 1) + string("s") + string(b"\x15" + string(text))
    expected = _old_writer(prefix + body)
    assert expected == {"a": "7", "b": True, "f": 1.25, "s": text}
    context = _context({"a": "Int64", "b": "Bool", "f": "Float64", "s": "String"}, modes)
    expression = native_json_replay_expression("payload", "JSON", "JSON", context=context)
    stored = {
        "a": StoredVariant("Int64", 7),
        "b": StoredVariant("Bool", True),
        "f": StoredVariant("Float64", 1.25),
        "s": StoredVariant("String", text),
    }
    assert ReplayEngine(stored).run(expression) == expected


def test_raw_and_unrelated_lanes_do_not_acquire_replay_metadata():
    for source, target, context in (
        ("JSON", "JSON", None),
        ("JSON", "JSON", {"driver": "http", "native_decoded_replay": False}),
        ("String", "JSON", {"driver": "http", "native_decoded_replay": True}),
        ("JSON", "String", {"driver": "http", "native_decoded_replay": True}),
    ):
        assert native_json_replay_expression("payload", source, target, context=context) is None


@pytest.mark.parametrize("missing", ["json_writer_serializer", "json_paths"])
def test_missing_replay_metadata_fails_before_returning_native_assignment(missing):
    context = _context({"a": "Int64"}, {"Int64": "string"})
    context.pop(missing)
    with pytest.raises(InvalidSqlInputError, match="frozen"):
        native_json_replay_expression("payload", "JSON", "JSON", context=context)


def test_replayed_json_child_uses_original_metadata_path_and_null_policy():
    path = ("original", "array")
    context = _context({"a": "Int64"}, {"Int64": "string"}, "element", path)
    expression = native_json_replay_expression("element", "JSON", "JSON", context=context)
    engine = ReplayEngine(None)
    engine.environment = {"element": {"a": StoredVariant("Int64", 7)}}
    assert engine.run(expression) == {"a": "7"}
    engine.environment = {"element": None}
    assert engine.run(expression) is None


def test_writer_metadata_uses_actual_function_identity_and_invokes_no_callback(monkeypatch):
    if _legacy_writer_unavailable():
        assert capture_json_writer_metadata("native")["json_writer_serializer"] == "native_v2"
        return
    calls = []

    def untrusted(value):
        calls.append(value)
        message = "custom serializer must not run"
        raise AssertionError(message)

    untrusted.__module__ = "orjson"
    untrusted.__name__ = "dumps"
    monkeypatch.setattr(dynamic, "any_to_json", untrusted)
    metadata = capture_json_writer_metadata("http")
    assert metadata["json_writer_serializer"] == "unsupported"
    assert not calls
    assert capture_json_writer_metadata("native")["json_writer_serializer"] == "native_v2"


@pytest.mark.parametrize("writer_mode", ["native", "string"])
def test_json_string_read_mode_fails_in_standard_old_insert_sampling(monkeypatch, writer_mode):
    if _legacy_writer_unavailable():
        return
    _formats(monkeypatch, {"Int64": "string", "JSON": "string"})
    monkeypatch.setattr(dynamic, "any_to_json", json_impl._pyjson_to_json)
    monkeypatch.setattr(base, "ch_write_formats", dict(base.ch_write_formats))
    monkeypatch.setattr(source_formats, "ch_write_formats", base.ch_write_formats)
    source_formats.set_write_format("JSON", writer_mode)
    wire = _native_json_wire(("a", 7), ("z", 2))
    with pytest.raises(TypeError, match="serializable"):
        _old_writer(wire)
    context = _context({"a": "Int64", "z": "Int64"}, {"Int64": "string", "JSON": "string"})
    context.update(capture_json_writer_metadata("http"))
    assert context["json_writer_format"] == writer_mode
    with pytest.raises(InvalidSqlInputError, match="standard JSON insert path"):
        native_json_replay_expression("payload", "JSON", "JSON", context=context)


def test_empty_and_nested_json_replay_keeps_only_present_paths():
    context = _context({"a.b": "Int64", "a.z": "String"}, {"Int64": "string"})
    expression = native_json_replay_expression("payload", "JSON", "JSON", context=context)
    assert ReplayEngine({"a.b": StoredVariant("Int64", 7)}).run(expression) == {"a": {"b": "7"}}
    context = _context({}, {})
    expression = native_json_replay_expression("payload", "JSON", "JSON", context=context)
    assert ReplayEngine({}).run(expression) == {}


def test_unproved_json_replay_carrier_fails_before_generating_assignment():
    context = _context({"a": "Date"}, {})
    with pytest.raises(InvalidSqlInputError, match="unproved writer carrier"):
        native_json_replay_expression("payload", "JSON", "JSON", context=context)


def test_writer_metadata_captures_selected_standard_binding_without_data(monkeypatch):
    if _legacy_writer_unavailable():
        return
    monkeypatch.setattr(dynamic, "any_to_json", json_impl._pyjson_to_json)
    metadata = capture_json_writer_metadata("http")
    assert metadata["json_writer_serializer"] == "python"
    assert metadata["json_writer_format"] in {"native", "string"}


@pytest.mark.parametrize(
    ("member", "value"),
    [("Int64", 7), ("Float32", 0.1), ("Array(Nullable(Int64))", [7, None, -7])],
)
def test_whole_native_json_replay_matches_actual_normalized_binary_writer(member, value):
    source = _source_carrier(member, value)
    expected, _members = _native_writer_readback(_profile_and_prepare(source))
    context = {
        "driver": "native",
        "native_decoded_replay": True,
        "json_writer_serializer": "native_v2",
        "json_writer_format": "native",
        "json_paths": {("payload",): {"value": (member,)}},
    }
    expression = native_json_replay_expression("payload", "JSON", "JSON", context=context)
    assert expression is not None
    assert (
        ReplayEngine({"value": StoredVariant(member, source["value"])}).run(expression) == expected
    )
