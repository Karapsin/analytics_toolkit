"""Reachability evidence for the installed SDK's additional source carriers."""

from __future__ import annotations

import json
import math
import struct
from datetime import timedelta
from types import SimpleNamespace

import pytest
from analytics_toolkit.sql.backends.ch.http_codec import ExactHTTPTransform, exact_http_type
from analytics_toolkit.sql.backends.ch.native_text_encoding import _Encoder, native_text_expression
from analytics_toolkit.sql.backends.ch.native_text_special import (
    special_node_expression,
    special_top_expression,
)
from analytics_toolkit.sql.backends.type_resolution import ResolvedColumn, resolve_profile
from analytics_toolkit.sql.backends.value_profiles import ColumnProfile
from clickhouse_connect.datatypes.registry import get_from_name
from clickhouse_connect.driver.exceptions import InternalError
from sqlglot import exp

from tests.sql.backends.ch._support.exact_transport import http_query_context, http_source
from tests.sql.backends.ch._support.native_text_engine import NativeTextEngine


class SpecialEngine(NativeTextEngine):
    def evaluate(self, node, environment):
        if isinstance(node, exp.Cast):
            assert node.args["to"].this == exp.DataType.Type.ARRAY
            return self.evaluate(node.this, environment)
        return super().evaluate(node, environment)

    def function(self, name, values):
        if name == "tofloat32":
            return struct.unpack("<f", struct.pack("<f", values[0]))[0]
        if name == "reinterpret" and hasattr(values[0], "ticks"):
            assert values[1] in {"FixedString(4)", "FixedString(8)"}
            width = 4 if values[1] == "FixedString(4)" else 8
            return values[0].ticks.to_bytes(width, "little", signed=True)
        if name == "reinterpret" and isinstance(values[0], bytes):
            assert values[1] in {"Int32", "Int64"}
            assert len(values[0]) == (4 if values[1] == "Int32" else 8)
            return int.from_bytes(values[0], "little", signed=True)
        return super().function(name, values)


@pytest.mark.parametrize(
    ("native", "payload"),
    [
        ("BFloat16", struct.pack("<H", 0x3FC0)),
        ("Time", struct.pack("<i", 1)),
        ("Time64(9)", struct.pack("<q", 1001)),
    ],
)
def test_special_nested_conversion_child_uses_empty_fallback_hints(native, payload):
    datatype = _source_dtype(native)
    if datatype is None:
        return
    decoded = datatype.read_column(http_source(payload), 1, http_query_context())[0]
    expected = ResolvedColumn("String", target_backend="ch").convert(decoded)
    expression = native_text_expression(
        "payload", native, context={"driver": "http", "_native_nested_conversion": True}
    )
    assert expression is not None
    assert SpecialEngine(_database_value(native, payload, decoded)).run(expression) == expected


def _database_value(native, payload, decoded):
    if native.startswith("Time"):
        return SimpleNamespace(ticks=struct.unpack("<i" if native == "Time" else "<q", payload)[0])
    return decoded


def _source_dtype(native):
    try:
        datatype = get_from_name(native)
    except InternalError as error:
        unsupported_message = str(error)
    else:
        return exact_http_type(datatype, exact_source_values=True)
    # Minimum-SDK jobs also check the genuine old factory boundary: those
    # SDKs cannot decode these newly registered source families at all.
    assert "Unrecognized ClickHouse type base" in unsupported_message
    assert any(name in unsupported_message for name in ("BFloat16", "QBit", "Time", "LineString"))
    return None


def _planes(words: tuple[int, ...], bits: int) -> bytes:
    # Independent Native wire fixture: one row with <=8 vector elements, each
    # bit-plane stores the corresponding element bits in little bit order.
    return bytes(
        sum(((word >> bit) & 1) << index for index, word in enumerate(words))
        for bit in range(bits - 1, -1, -1)
    )


@pytest.mark.parametrize(
    ("native", "payload", "expected", "nullable"),
    [
        ("BFloat16", struct.pack("<H", 0x3FC0), ["float", "0x1.8000000000000p+0"], False),
        ("BFloat16", struct.pack("<H", 0x7FC1), None, True),
        (
            "QBit(Float32, 3)",
            _planes((0x3FC00000, 0x80000000, 0x7FC00011), 32),
            [
                "array",
                [["float", "0x1.8000000000000p+0"], ["float", "-0x0.0p+0"], ["float", "nan"]],
            ],
            False,
        ),
        (
            "QBit(Float64, 2)",
            _planes((0x3FF8000000000000, 0x8000000000000000), 64),
            ["array", [["float", "0x1.8000000000000p+0"], ["float", "-0x0.0p+0"]]],
            False,
        ),
        (
            "QBit(BFloat16, 2)",
            _planes((0x3FC0, 0x7FC1), 16),
            ["array", [["float", "0x1.8000000000000p+0"], ["float", "nan"]]],
            False,
        ),
        ("Time", struct.pack("<i", -1), ["timedelta", -1, 86399, 0], False),
        ("Time64(9)", struct.pack("<q", -1001), ["timedelta", -1, 86399, 999999], False),
        (
            "Point",
            struct.pack("<2Q", 0x7FF8000000000011, 0x3FF8000000000000),
            ["tuple", [["float", "nan"], ["float", "0x1.8000000000000p+0"]]],
            False,
        ),
        (
            "LineString",
            struct.pack("<Q2d", 1, 1.5, 2.0),
            [
                "array",
                [["tuple", [["float", "0x1.8000000000000p+0"], ["float", "0x1.0000000000000p+1"]]]],
            ],
            False,
        ),
        (
            "MultiLineString",
            struct.pack("<2Q2d", 1, 1, 1.5, 2.0),
            [
                "array",
                [
                    [
                        "array",
                        [
                            [
                                "tuple",
                                [
                                    ["float", "0x1.8000000000000p+0"],
                                    ["float", "0x1.0000000000000p+1"],
                                ],
                            ]
                        ],
                    ]
                ],
            ],
            False,
        ),
    ],
)
def test_registered_source_decoder_profile_and_string_resolution_are_reachable(
    native, payload, expected, nullable
):

    datatype = _source_dtype(native)
    if datatype is None:
        return
    decoded = datatype.read_column(http_source(payload), 1, http_query_context())[0]
    if native == "BFloat16":
        assert isinstance(decoded, float)
        assert math.isnan(decoded) if nullable else decoded == 1.5
    if native == "Time":
        assert decoded == timedelta(seconds=-1)
    if native == "Time64(9)":
        assert decoded == timedelta(microseconds=-1)
    profile = ColumnProfile(native_type=native, source_backend="ch")
    profile.add(decoded)
    assert profile.text_encoding_valid
    resolution = resolve_profile(
        profile,
        "ch",
        source_type=native,
        source_backend="ch",
        authoritative_type="Nullable(String)" if nullable else "String",
    )
    converted = resolution.convert(decoded)
    expression = native_text_expression("payload", native, context={"driver": "http"})
    assert expression is not None
    assert SpecialEngine(_database_value(native, payload, decoded)).run(expression) == converted
    if expected is None:
        assert converted is None
    else:
        assert json.loads(converted) == {"v": 1, "backend": "ch", "type": native, "value": expected}


@pytest.mark.parametrize(
    ("native", "payload", "formats", "expected"),
    [
        ("UInt64", struct.pack("<Q", 2**64 - 1), {"UInt64": "signed"}, "-1"),
        ("Float64", struct.pack("<d", 1.0), {"Float64": "string"}, "1.0"),
        ("Nullable(Float64)", b"\x01" + struct.pack("<d", 0), {"Float64": "string"}, "None"),
        ("Nullable(Int32)", b"\x01" + struct.pack("<i", 0), {"Int32": "string"}, "None"),
        (
            "Array(Int128)",
            struct.pack("<Q", 1) + (42).to_bytes(16, "little", signed=True),
            {"Int128": "string"},
            ["array", [["str", "42"]]],
        ),
        ("Time64(9)", struct.pack("<q", -1001), {"Time64": "string"}, "-000:00:00.000001001"),
        ("Time64(9)", struct.pack("<q", 1001), {"Time64": "int"}, "1001"),
        (
            "Time64(9)",
            struct.pack("<q", 1001),
            {"Time64": "time"},
            ["time", "00:00:00.000001", None, 0],
        ),
    ],
)
def test_selected_source_format_profile_and_string_conversion_are_reachable(
    native, payload, formats, expected
):

    datatype = _source_dtype(native)
    if datatype is None:
        return
    context = http_query_context(query_formats=formats)
    decoded = datatype.read_column(http_source(payload), 1, context)[0]
    profile = ColumnProfile(native_type=native, source_backend="ch")
    profile.add(decoded)
    assert profile.text_encoding_valid
    resolution = resolve_profile(
        profile, "ch", source_type=native, source_backend="ch", authoritative_type="String"
    )
    converted = resolution.convert(decoded)
    if native.startswith("Time"):
        source_formats = {name.lower(): mode for name, mode in formats.items()}
        expression = native_text_expression(
            "payload", native, context={"driver": "http", "registered_formats": source_formats}
        )
        assert expression is not None
        assert SpecialEngine(_database_value(native, payload, decoded)).run(expression) == converted
    if isinstance(expected, str):
        assert converted == expected
    else:
        assert json.loads(converted) == {"v": 1, "backend": "ch", "type": native, "value": expected}


def test_existing_http_interval_transport_artifact_is_admitted_by_old_string_pipeline():

    # The server's SerializationInterval extends SerializationNumber<Int64>.
    # Legacy HTTP SDKs instead register IntervalDay as an Int32 class.
    # This valid two-row Native block therefore consumes the first Int64 as
    # two decoded cells; the final all-zero Int64 appears as empty blocks.
    logical_values = (2**32 + 5, 0)
    wire = b"\x01\x02\x07payload\x0bIntervalDay" + struct.pack("<2q", *logical_values)
    transform = ExactHTTPTransform(SimpleNamespace())
    transform.exact_source_values = True
    result = transform.parse_response(http_source(wire), http_query_context())
    decoded = [row[0] for row in result.result_rows]
    width = get_from_name("IntervalDay").byte_size
    assert width in (4, 8)
    if width == 4:
        assert decoded == [5, 1]
    else:
        assert decoded == [4294967301, 0]
    profile = ColumnProfile(native_type="IntervalDay", source_backend="ch")
    for value in decoded:
        profile.add(value)
    resolution = resolve_profile(
        profile, "ch", source_type="IntervalDay", source_backend="ch", authoritative_type="String"
    )
    if width == 4:
        assert [resolution.convert(value) for value in decoded] == ["5", "1"]
        assert tuple(decoded) != logical_values
    else:
        assert [resolution.convert(value) for value in decoded] == ["4294967301", "0"]
        assert tuple(decoded) == logical_values


@pytest.mark.parametrize(
    ("native", "payload", "database", "formats"),
    [
        ("Array(BFloat16)", struct.pack("<Q2H", 2, 0x7FC1, 0x3FC0), [float("nan"), 1.5], {}),
        (
            "Array(Nullable(Time64(9)))",
            struct.pack("<Q", 2) + b"\x00\x01" + struct.pack("<2q", 1001, 0),
            [SimpleNamespace(ticks=1001), None],
            {},
        ),
        (
            "Array(Time)",
            struct.pack("<Qi", 1, 90061),
            [SimpleNamespace(ticks=90061)],
            {"time": "string"},
        ),
        (
            "Array(Time64(3))",
            struct.pack("<Qq", 1, 1001),
            [SimpleNamespace(ticks=1001)],
            {"time64": "int"},
        ),
        (
            "Array(Time64(6))",
            struct.pack("<Qq", 1, 1234567),
            [SimpleNamespace(ticks=1234567)],
            {"time64": "time"},
        ),
    ],
)
def test_special_nested_source_codec_profile_and_sql_agree(native, payload, database, formats):
    context = http_query_context(query_formats=formats)
    datatype = _source_dtype(native)
    if datatype is None:
        return
    decoded = datatype.read_column(http_source(payload), 1, context)[0]
    profile = ColumnProfile(native_type=native, source_backend="ch")
    profile.add(decoded)
    resolution = resolve_profile(
        profile, "ch", source_type=native, source_backend="ch", authoritative_type="String"
    )
    source_context = {"driver": "http", "registered_formats": formats}
    # The real collector captures every registered class; absence here means
    # the fixture uses the SDK default for the scalar family.
    if not formats:
        source_context.pop("registered_formats")
    expression = native_text_expression("payload", native, context=source_context)
    assert expression is not None
    assert SpecialEngine(database).run(expression) == resolution.convert(decoded)


@pytest.mark.parametrize(
    ("native", "ticks", "mode"),
    [
        ("Time64(3)", 2**63 - 1, "string"),
        ("Time64(6)", -(2**63) + 1, "native"),
        ("Time64(9)", -1, "native"),
        ("Time", -(2**31), "string"),
    ],
)
def test_special_duration_boundaries_retain_sdk_formatting(native, ticks, mode):
    payload = struct.pack("<i" if native == "Time" else "<q", ticks)
    formats = {native.split("(")[0].lower(): mode}
    datatype = _source_dtype(native)
    if datatype is None:
        return
    decoded = datatype.read_column(
        http_source(payload), 1, http_query_context(query_formats=formats)
    )[0]
    profile = ColumnProfile(native_type=native, source_backend="ch")
    profile.add(decoded)
    resolution = resolve_profile(
        profile, "ch", source_type=native, source_backend="ch", authoritative_type="String"
    )
    expression = native_text_expression(
        "payload", native, context={"driver": "http", "registered_formats": formats}
    )
    assert expression is not None
    assert SpecialEngine(SimpleNamespace(ticks=ticks)).run(expression) == resolution.convert(
        decoded
    )


@pytest.mark.parametrize(
    ("native", "ticks", "mode", "message"),
    [
        ("Time64(3)", 2**63 - 1, "native", "timedelta"),
        ("Time", -1, "time", "time domain"),
        ("Time64(9)", 86400 * 10**9, "time", "time domain"),
    ],
)
def test_special_sql_rejects_domains_the_existing_decoder_cannot_represent(
    native, ticks, mode, message
):
    expression = native_text_expression(
        "payload",
        native,
        context={"driver": "http", "registered_formats": {native.split("(")[0].lower(): mode}},
    )
    assert expression is not None
    with pytest.raises(ValueError, match=message):
        SpecialEngine(SimpleNamespace(ticks=ticks)).run(expression)


def test_special_helper_retains_old_factory_and_declaration_boundaries():

    assert (
        special_top_expression("payload", "BFloat16", encoder=_Encoder({"driver": "native"}))
        is None
    )
    assert (
        special_node_expression(
            "payload",
            "BFloat16",
            encoder=_Encoder({"driver": "http", "registered_formats": {"string": "native"}}),
        )
        is None
    )
    encoder = _Encoder({"driver": "http"})
    for native in [
        "Float64",
        "Time64(1)",
        "Time64()",
        "QBit()",
        "QBit(Unknown, 2)",
        "QBit(Float32, 0)",
        "QBit(Float32, bad)",
    ]:
        assert special_top_expression("payload", native, encoder=encoder) is None
        assert special_node_expression("payload", native, encoder=encoder) is None
