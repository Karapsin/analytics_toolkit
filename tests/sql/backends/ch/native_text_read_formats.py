"""Standard global HTTP formats retain the actual old decoded carrier."""

from __future__ import annotations

import math
import struct
from types import SimpleNamespace

import pytest
from analytics_toolkit.sql.backends.ch.http_codec import exact_http_type
from analytics_toolkit.sql.backends.ch.native_text_encoding import native_text_expression
from analytics_toolkit.sql.backends.ch.native_text_read_formats import (
    effective_source_carrier,
    numeric_format_node_expression,
    numeric_format_top_expression,
    scalar_numeric_format,
    selected_source_context,
)
from analytics_toolkit.sql.backends.type_resolution import resolve_profile
from analytics_toolkit.sql.backends.value_profiles import ColumnProfile
from analytics_toolkit.sql.core.exact_values import OrderedMapPairs
from clickhouse_connect.datatypes import base
from clickhouse_connect.datatypes.format import set_read_format
from clickhouse_connect.datatypes.registry import get_from_name

from tests.sql.backends.ch._support.exact_transport import http_query_context, http_source
from tests.sql.backends.ch.native_text_float_repr import FloatExpressionEngine


class ReadFormatEngine(FloatExpressionEngine):
    def function(self, name, values):
        if name == "tostring" and values[0] is None:
            return None
        if name == "reinterpretasint64":
            if values[0] is None:
                return None
            return values[0] - 2**64 if values[0] >= 2**63 else values[0]
        if name == "reinterpret":
            value, native = values
            if native == "FixedString(8)":
                return value.ticks.to_bytes(8, "little", signed=True)
            if isinstance(value, bytes):
                assert native == "Int64"
                return int.from_bytes(value, "little", signed=True)
        return super().function(name, values)


@pytest.fixture
def source_formats(monkeypatch):
    # Exercise the actual process-global public setting and restore its mutable
    # registry even if the old decoder or profile raises.
    monkeypatch.setattr(base, "ch_read_formats", dict(base.ch_read_formats))
    monkeypatch.setattr("clickhouse_connect.datatypes.format.ch_read_formats", base.ch_read_formats)

    def select(formats):
        for native, mode in formats.items():
            set_read_format(native, mode)

    return select


def _old_conversion(native, payload):
    datatype = exact_http_type(get_from_name(native), exact_source_values=True)
    decoded = datatype.read_column(http_source(payload), 1, http_query_context())[0]
    profile = ColumnProfile(native_type=native, source_backend="ch")
    profile.add(decoded)
    assert profile.text_encoding_valid
    resolution = resolve_profile(
        profile,
        "ch",
        source_backend="ch",
        source_type=native,
        authoritative_type="Nullable(String)",
    )
    return decoded, resolution.convert(decoded)


@pytest.mark.parametrize(
    "case",
    [
        ("Int8", b"\xff", -1, {"Int8": "string"}, "-1"),
        ("UInt64", struct.pack("<Q", 2**64 - 1), 2**64 - 1, {"UInt64": "string"}, str(2**64 - 1)),
        ("UInt64", struct.pack("<Q", 2**64 - 1), 2**64 - 1, {"UInt64": "signed"}, -1),
        ("UInt64", struct.pack("<Q", 2**63), 2**63, {"UInt64": "signed"}, -(2**63)),
        ("UInt64", struct.pack("<Q", 2**63 - 1), 2**63 - 1, {"UInt64": "signed"}, 2**63 - 1),
        ("Nullable(Int64)", b"\x01" + struct.pack("<q", 0), None, {"Int64": "string"}, "None"),
        ("Nullable(Float64)", b"\x01" + struct.pack("<d", 0), None, {"Float64": "string"}, "None"),
        ("Nullable(UInt64)", b"\x01" + struct.pack("<Q", 0), None, {"UInt64": "string"}, "None"),
        ("Nullable(UInt64)", b"\x01" + struct.pack("<Q", 0), None, {"UInt64": "signed"}, None),
        ("Nullable(Int128)", b"\x01" + bytes(16), None, {"Int128": "string"}, None),
        (
            "Int256",
            (-(2**255)).to_bytes(32, "little", signed=True),
            -(2**255),
            {"Int256": "string"},
            str(-(2**255)),
        ),
        (
            "Float32",
            struct.pack("<f", 0.1),
            struct.unpack("<f", struct.pack("<f", 0.1))[0],
            {"Float32": "string"},
            "0.10000000149011612",
        ),
        ("Float64", struct.pack("<d", 1e-5), 1e-5, {"Float64": "string"}, "1e-05"),
        ("Float64", struct.pack("<d", -0.0), -0.0, {"Float64": "string"}, "-0.0"),
        ("Float64", struct.pack("<d", float("nan")), float("nan"), {"Float64": "string"}, "nan"),
    ],
)
def test_global_numeric_format_matches_old_sdk_profile_and_assignment(case, source_formats):
    native, payload, stored, formats, carrier = case
    source_formats(formats)
    decoded, expected = _old_conversion(native, payload)
    assert decoded == carrier
    context = {
        "driver": "http",
        "registered_formats": {key.lower(): mode for key, mode in formats.items()},
    }
    expression = native_text_expression("payload", native, context=context)
    assert expression is not None
    assert ReadFormatEngine(stored).run(expression) == expected


@pytest.mark.parametrize(
    ("native", "payload", "stored", "formats"),
    [
        (
            "Array(Nullable(Float64))",
            struct.pack("<Q", 3) + b"\x00\x01\x00" + struct.pack("<3d", -0.0, 0.0, 1e-5),
            [-0.0, None, 1e-5],
            {"Float64": "string"},
        ),
        (
            "Array(UInt64)",
            struct.pack("<Q2Q", 2, 2**64 - 1, 2**63),
            [2**64 - 1, 2**63],
            {"UInt64": "signed", "Int64": "string"},
        ),
        (
            "Map(Float64, String)",
            struct.pack("<Q2d", 2, -0.0, 0.0) + b"\x01a\x01b",
            OrderedMapPairs(((-0.0, "a"), (0.0, "b"))),
            {"Float64": "string"},
        ),
        (
            "Map(Float64, String)",
            struct.pack("<Q2d", 2, math.nan, math.nan) + b"\x01a\x01b",
            OrderedMapPairs(((math.nan, "a"), (math.nan, "b"))),
            {"Float64": "string"},
        ),
        ("Array(Int64)", struct.pack("<Qq", 1, 7), [7], {"Int64": "string", "String": "bytes"}),
        (
            "Array(Nullable(Int128))",
            struct.pack("<Q", 2) + b"\x01\x00" + bytes(16) + (7).to_bytes(16, "little"),
            [None, 7],
            {"Int128": "string"},
        ),
    ],
)
def test_global_formats_preserve_nested_carriers_and_python_key_identity(
    native, payload, stored, formats, source_formats
):
    source_formats(formats)
    _decoded, expected = _old_conversion(native, payload)
    context = {
        "driver": "http",
        "registered_formats": {key.lower(): mode for key, mode in formats.items()},
    }
    expression = native_text_expression("payload", native, context=context)
    assert expression is not None
    assert ReadFormatEngine(stored).run(expression) == expected


@pytest.mark.parametrize("driver", ["native", "http"])
@pytest.mark.parametrize("value", [-(2**63), -1, 0, 2**32 + 5, 2**63 - 1])
def test_interval_uses_approved_logical_int64_instead_of_sdk_int32_artifact(driver, value):
    expression = native_text_expression("payload", "IntervalDay", context={"driver": driver})
    assert expression is not None
    assert ReadFormatEngine(SimpleNamespace(ticks=value)).run(expression) == str(value)


def test_interval_nested_string_mode_and_metadata_views():
    context = {"driver": "http", "registered_formats": {"intervalday": "string"}}
    expression = native_text_expression("payload", "Array(IntervalDay)", context=context)
    expected = (
        '{"v":1,"backend":"ch","type":"Array(IntervalDay)",'
        '"value":["array",[["str","4294967301"]]]}'
    )
    assert ReadFormatEngine([SimpleNamespace(ticks=2**32 + 5)]).run(expression) == expected
    assert effective_source_carrier("payload", "Int64", {}) is None
    assert scalar_numeric_format("UInt64", {"driver": "http"}) is None
    assert scalar_numeric_format("Bool", context) is None
    view = effective_source_carrier(
        "payload",
        "LowCardinality(Int64)",
        {"driver": "http", "read_formats": {"int64": "string"}},
    )
    assert view is not None
    assert view[0] == "String"


def test_selected_column_policy_is_local_and_applied_once():
    context = {
        "driver": "http",
        "registered_formats": {"int64": "native"},
        "source_columns": {"payload": {"registered_formats": {"int64": "string"}}},
    }
    selected = selected_source_context('source."payload"', context)
    assert selected["registered_formats"]["int64"] == "string"
    assert selected_source_context("unrelated", selected) is selected
    assert selected_source_context("payload + 1", context) is context
    assert selected_source_context("unrelated", context) is context
    assert context["registered_formats"]["int64"] == "native"
    expression = native_text_expression('source."payload"', "Array(Int64)", context=context)
    assert '["str","7"]' in ReadFormatEngine([7]).run(expression)


def test_unformatted_direct_helpers_leave_dispatch_unchanged():
    encoder = SimpleNamespace(context={})
    assert numeric_format_node_expression("payload", "Bool", encoder=encoder) is None
    assert numeric_format_top_expression("payload", "Bool", encoder=encoder) is None
