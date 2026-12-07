"""Generated ClickHouse expressions reproduce the established exact source codec."""

from __future__ import annotations

import struct
from datetime import date
from decimal import Decimal
from io import BytesIO
from ipaddress import IPv4Address, IPv6Address
from types import SimpleNamespace
from uuid import UUID

import pytest
from analytics_toolkit.sql.backends.ch.http_codec import exact_http_type
from analytics_toolkit.sql.backends.ch.native_codec import read_column
from analytics_toolkit.sql.backends.ch.native_text_encoding import _Encoder, native_text_expression
from analytics_toolkit.sql.backends.native_scalars import NativeFloatNaN
from analytics_toolkit.sql.backends.type_resolution import ResolvedColumn
from analytics_toolkit.sql.core.exact_values import ExactTemporal, OrderedMapPairs, typed_text
from clickhouse_connect.datatypes.registry import get_from_name
from clickhouse_driver.bufferedreader import BufferedSocketReader
from clickhouse_driver.bufferedwriter import BufferedSocketWriter
from clickhouse_driver.columns.service import write_column

from tests.sql.backends.ch._support.exact_transport import (
    http_query_context,
    http_source,
    native_context,
)
from tests.sql.backends.ch._support.native_text_engine import NativeTextEngine


def test_literal_metadata_is_shared_without_shadowing_the_source(monkeypatch):
    def metadata_top(encoder, expression, _native):
        first = encoder.constant("'!'")
        second = encoder.constant("'!'")
        assert first == second
        return f"concat({expression}, {first}, {second})"

    monkeypatch.setattr(_Encoder, "top", metadata_top)
    expression = native_text_expression('"_atk_text_1"', "String", context={"driver": "http"})
    assert expression is not None
    assert expression.count("'!'") == 1
    engine = NativeTextEngine(None)
    engine.environment = {"_atk_text_1": "payload"}
    assert engine.run(expression) == "payload!!"


def test_metadata_constants_and_data_lambdas_have_distinct_reserved_names():
    encoder = _Encoder(reserved={"_atk_text_1", "_atk_text_2"})
    first = encoder.constant("[1,2]")
    second = encoder.constant("[3,4]")
    assert first == "_atk_text_3"
    assert second == "_atk_text_4"
    assert encoder.variable() == "_atk_text_5"


@pytest.mark.parametrize(
    ("native", "value"),
    [("Bool", True), ("Float64", 1.5), ("Array(Bool)", [True, False])],
)
def test_nested_conversion_child_preserves_empty_fallback_source_hints(native, value):
    expected = ResolvedColumn("String", target_backend="ch").convert(value)
    expression = native_text_expression(
        "payload", native, context={"driver": "native", "_native_nested_conversion": True}
    )
    assert expression is not None
    assert NativeTextEngine(value).run(expression) == expected


def test_nested_conversion_keeps_physical_source_metadata_path(monkeypatch):
    expected_path = ("root", "array", "mapvalue")

    def metadata_top(encoder, expression, native, source_label=None):
        assert encoder.paths[expression] == expected_path
        assert native == "Dynamic"
        assert source_label == ""
        return "'metadata path retained'"

    monkeypatch.setattr(_Encoder, "top", metadata_top)
    expression = native_text_expression(
        "_atk_copy_item",
        "Dynamic",
        context={
            "driver": "http",
            "_native_nested_conversion": True,
            "_native_copy_path": expected_path,
        },
    )
    assert NativeTextEngine(None).run(expression) == "metadata path retained"


@pytest.mark.parametrize(
    ("native", "value"),
    [
        ("Bool", True),
        ("Bool", False),
        ("Float64", 1.5),
        ("Float64", -0.0),
        ("Float64", 0.0),
        ("Float64", float("inf")),
        ("Float64", -float("inf")),
        ("Float64", float.fromhex("0x0.0000000000001p-1022")),
        ("Float64", float.fromhex("0x1.fffffffffffffp+1023")),
        ("Float64", NativeFloatNaN(struct.unpack(">d", bytes.fromhex("fff8000000000011"))[0])),
        ("Float32", 1.5),
        ("Nullable(Float64)", None),
        ("Nullable(Float64)", 1.5),
        ("LowCardinality(Bool)", True),
        ("Array(Int64)", []),
        ("Array(Int64)", [0, -1, 2**63 - 1]),
        ("Array(Nullable(Bool))", [True, None, False]),
        (
            "Tuple(Int64, Array(String))",
            (1, ["é", "雪", "a/b", "\\u2028", "\u2028", "\u2029", '\x00\x01\b\f\n\r\t"\\']),
        ),
        ("Tuple()", ()),
        ("Map(Int64, String)", {1: "a", 2: "b"}),
        ("Map(Int64, String)", {}),
        ("Map(Int64, String)", OrderedMapPairs(((1, "a"), (1, "b")))),
        ("Map(Array(Int64), String)", OrderedMapPairs((([1, 2], "a"), ([], "b")))),
        ("Map(Tuple(Int64, Int64), String)", {(1, 2): "a", (0, 0): "b"}),
        ("Array(Decimal(10, 3))", [Decimal("1.23"), Decimal("-0.01")]),
        ("Array(Date)", [date(2024, 1, 2)]),
        ("Array(UUID)", [UUID("12345678-1234-5678-1234-567812345678")]),
        ("Array(IPv4)", [IPv4Address("192.0.2.1")]),
        (
            "Array(IPv6)",
            [
                IPv6Address("::ffff:192.0.2.1"),
                IPv6Address("2001:db8:0:0:1:0:0:1"),
                IPv6Address("::"),
            ],
        ),
        ("Array(DateTime64(9))", [ExactTemporal(-1, 9, "UTC"), ExactTemporal(1, 9, "UTC")]),
        ("Int256", 2**255 - 1),
        ("Decimal(18, 3)", Decimal("1.23")),
        ("Date32", date(1900, 1, 1)),
        ("UUID", UUID("12345678-1234-5678-1234-567812345678")),
        ("DateTime64(9)", ExactTemporal(-1, 9, "UTC")),
        ("DateTime64(3)", ExactTemporal(1_700_000_000_123, 3, "UTC")),
        ("DateTime64(0)", ExactTemporal(253402300800, 0, "UTC")),
        ("DateTime64(0)", ExactTemporal(-62167219200, 0, "UTC")),
        ("Point", (1.5, 2.0)),
    ],
)
def test_native_expression_matches_exact_python_oracle(native, value):
    expression = native_text_expression("payload", native, context={"driver": "native"})
    assert expression is not None
    expected = typed_text(value, source_backend="ch", source_type=native)
    assert NativeTextEngine(value).run(expression) == expected


@pytest.mark.parametrize("driver", ["native", "http"])
def test_named_tuple_uses_actual_source_transport_carrier(driver):
    native = "Tuple(id Int64, enabled Bool)"
    stored = (7, True)
    carrier = stored if driver == "native" else {"id": 7, "enabled": True}
    expression = native_text_expression("payload", native, context={"driver": driver})
    assert expression is not None
    assert NativeTextEngine(stored).run(expression) == typed_text(
        carrier, source_backend="ch", source_type=native
    )


def test_ambiguous_or_unsupported_source_codec_keeps_guard():
    assert native_text_expression("payload", "Tuple(id Int64)") is None
    assert native_text_expression("payload", "AggregateFunction(sum, Int64)") is None
    assert (
        native_text_expression("payload", "String", context={"strings_encoding": "shift_jis"})
        is None
    )


def test_native_bytes_remain_raw_for_top_level_string_and_tagged_when_nested():
    context = {"driver": "native", "strings_as_bytes": True}
    value = b"abc\xff"
    expression = native_text_expression("payload", "String", context=context)
    assert NativeTextEngine(value).run(expression) == value
    expression = native_text_expression("payload", "Array(String)", context=context)
    assert NativeTextEngine([value]).run(expression) == typed_text(
        [value], source_backend="ch", source_type="Array(String)"
    )


@pytest.mark.parametrize(
    ("native", "payload", "stored"),
    [
        ("Tuple(id Int64, enabled Bool)", struct.pack("<qB", 7, 1), (7, True)),
        (
            "Tuple(DateTime64(9), Float64)",
            struct.pack("<qQ", -1, 0x7FF8000000000011),
            (
                ExactTemporal(-1, 9, "UTC"),
                NativeFloatNaN(struct.unpack(">d", bytes.fromhex("7ff8000000000011"))[0]),
            ),
        ),
    ],
)
@pytest.mark.parametrize("driver", ["native", "http"])
def test_oracle_uses_real_driver_exact_decode(native, payload, stored, driver):

    if driver == "native":
        context = native_context()
        context._atk_exact_source_values = True
        carrier = read_column(context, native, 1, BytesIO(payload))[0]
    else:
        datatype = exact_http_type(get_from_name(native), exact_source_values=True)
        carrier = datatype.read_column(http_source(payload), 1, http_query_context())[0]
    expression = native_text_expression("payload", native, context={"driver": driver})
    assert NativeTextEngine(stored).run(expression) == typed_text(
        carrier, source_backend="ch", source_type=native
    )


@pytest.mark.parametrize(
    ("native", "stored", "carrier", "context"),
    [
        ("Array(String)", [b"\xff", "é"], [b"\xff", "é"], {"driver": "native"}),
        ("Array(String)", [b"\xff", "é"], ["ff", "é"], {"driver": "http"}),
        ("Array(FixedString(4))", [b"a\x00\x00\x00"], ["a"], {"driver": "native"}),
        ("Array(FixedString(4))", [b"a\x00\x00\x00"], [b"a\x00\x00\x00"], {"driver": "http"}),
        (
            "Array(FixedString(4))",
            [b"a\x00\x00\x00"],
            ["a"],
            {"driver": "http", "fixed_strings_as_bytes": False},
        ),
        ("Tuple(id Int64)", (7,), {"id": 7}, {"driver": "native", "named_tuples_as_map": True}),
        ("Tuple(id Int64)", (7,), (7,), {"driver": "http", "tuple_format": "tuple"}),
        ("Nothing", None, None, {}),
        ("Nullable(Nothing)", None, None, {}),
        ("SimpleAggregateFunction(any, Float64)", 1.5, 1.5, {}),
    ],
)
def test_context_and_physical_wrapper_encodings(native, stored, carrier, context):
    expression = native_text_expression("payload", native, context=context)
    assert expression is not None
    if native == "Array(FixedString(4))":
        assert "unhex(hex(" in expression
    assert NativeTextEngine(stored).run(expression) == typed_text(
        carrier, source_backend="ch", source_type=native
    )


def test_unimplemented_formats_keep_guard_without_added_nesting_limit():
    assert (
        native_text_expression(
            "payload", "Tuple(id Int64)", context={"driver": "http", "tuple_format": "json"}
        )
        is None
    )
    native = "Array(" * 33 + "Bool" + ")" * 33
    assert native_text_expression("payload", native) is not None


def test_map_nan_keys_stay_distinct_like_real_decoded_python_keys():
    values = {NativeFloatNaN(float("nan")): "first", NativeFloatNaN(float("nan")): "second"}
    native = "Map(Float64, String)"
    expression = native_text_expression("payload", native)
    assert NativeTextEngine(values).run(expression) == typed_text(
        values, source_backend="ch", source_type=native
    )


def test_named_tuple_map_keys_follow_driver_hashability():
    native = "Map(Tuple(id Int64), String)"
    stored = {(1,): "a"}
    carrier = OrderedMapPairs((({"id": 1}, "a"),))
    expression = native_text_expression("payload", native, context={"driver": "http"})
    assert NativeTextEngine(stored).run(expression) == typed_text(
        carrier, source_backend="ch", source_type=native
    )


def test_legacy_hex_mapped_ipv6_runtime_policy_is_explicit():
    expression = native_text_expression("payload", "IPv6", context={"ipv6_mapped_as_ipv4": False})
    assert NativeTextEngine(IPv6Address("::ffff:192.0.2.1")).run(expression) == "::ffff:c000:201"


@pytest.mark.parametrize(
    ("native", "value"),
    [
        ("Array(Nothing)", [None]),
        ("Array(DateTime)", [ExactTemporal(0, 0, "UTC"), ExactTemporal(4294967295, 0, "UTC")]),
        ("DateTime", ExactTemporal(0, 0, "UTC")),
        ("Enum8('yes' = 1, 'no' = 0)", "yes"),
        ("Array(Enum8('yes' = 1, 'no' = 0))", ["yes", "no"]),
        ("Map(Tuple(Nullable(Float64)), String)", {(None,): "null", (1.5,): "finite"}),
        ("Map(Tuple(), String)", {(): "empty"}),
    ],
)
def test_remaining_scalar_and_recursive_families(native, value):
    expression = native_text_expression("payload", native)
    assert expression is not None
    assert NativeTextEngine(value).run(expression) == typed_text(
        value, source_backend="ch", source_type=native
    )


@pytest.mark.parametrize(
    ("driver", "raw", "scale"),
    [
        ("native", 1230, 3),
        ("http", 1230, 3),
        ("native", 1, 7),
        ("http", 1, 7),
        ("native", 100, 9),
        ("http", 100, 9),
        ("native", 0, 7),
        ("http", 0, 7),
        ("native", -100, 9),
        ("http", -100, 9),
        ("native", 1000, 7),
        ("http", 1000, 7),
    ],
)
def test_decimal_sql_uses_real_driver_scale_and_scientific_carrier(driver, raw, scale):

    native = f"Decimal(18, {scale})"
    payload = struct.pack("<q", raw)
    if driver == "native":
        carrier = read_column(native_context(), native, 1, BytesIO(payload))[0]
    else:
        carrier = exact_http_type(get_from_name(native)).read_column(
            http_source(payload), 1, http_query_context()
        )[0]
    stored = Decimal(raw).scaleb(-scale)
    for source, value, expected in [
        (native, stored, typed_text(carrier, source_backend="ch", source_type=native)),
        (
            f"Array({native})",
            [stored],
            typed_text([carrier], source_backend="ch", source_type=f"Array({native})"),
        ),
    ]:
        expression = native_text_expression("payload", source, context={"driver": driver})
        assert NativeTextEngine(value).run(expression) == expected


def test_http_invalid_utf8_map_keys_collide_after_driver_hex_decode():
    native = "Map(String, Int64)"
    stored = {b"\xff": 1, "ff": 2}
    carrier = OrderedMapPairs((("ff", 1), ("ff", 2)))
    expression = native_text_expression("payload", native, context={"driver": "http"})
    assert NativeTextEngine(stored).run(expression) == typed_text(
        carrier, source_backend="ch", source_type=native
    )


@pytest.mark.parametrize(
    ("native", "stored", "expected", "context"),
    [
        ("String", "é", "é", {"driver": "native"}),
        ("String", "é", "é", {"driver": "http"}),
        ("String", b"\xff", b"\xff", {"driver": "native"}),
        ("String", b"\xff", "ff", {"driver": "http"}),
        (
            "FixedString(2)",
            b"\xff\x00",
            "ff00",
            {"driver": "http", "fixed_strings_as_bytes": False},
        ),
    ],
)
def test_top_level_string_decode_policy(native, stored, expected, context):
    expression = native_text_expression("payload", native, context=context)
    assert NativeTextEngine(stored).run(expression) == expected


def test_ascii_codec_keeps_non_ascii_source_bytes_tagged():
    native = "Array(String)"
    stored = ["雪"]
    carrier = ["雪".encode()]
    expression = native_text_expression(
        "payload", native, context={"driver": "native", "strings_encoding": "ascii"}
    )
    assert NativeTextEngine(stored).run(expression) == typed_text(
        carrier, source_backend="ch", source_type=native
    )


def test_native_named_tuple_json_setting_changes_hashability():
    context = {
        "driver": "native",
        "client_settings": {"allow_experimental_object_type": True, "namedtuple_as_json": True},
    }
    native = "Tuple(id Int64)"
    expression = native_text_expression("payload", native, context=context)
    assert NativeTextEngine((1,)).run(expression) == typed_text(
        {"id": 1}, source_backend="ch", source_type=native
    )


def test_nested_low_cardinality_strings_use_recursive_codec():
    native = "Array(LowCardinality(String))"
    expression = native_text_expression("payload", native)
    assert NativeTextEngine(["a"]).run(expression) == typed_text(
        ["a"], source_backend="ch", source_type=native
    )


@pytest.mark.parametrize(
    ("native", "source_format", "payload", "stored"),
    [
        ("Date", "int", struct.pack("<H", 1), date(1970, 1, 2)),
        ("Date32", "int", struct.pack("<i", -1), date(1969, 12, 31)),
        (
            "UUID",
            "string",
            bytes.fromhex("78563412785634127856341278563412"),
            UUID("12345678-1234-5678-1234-567812345678"),
        ),
        ("IPv4", "int", struct.pack("<I", 0xC0000201), IPv4Address("192.0.2.1")),
        ("IPv4", "string", struct.pack("<I", 0xC0000201), IPv4Address("192.0.2.1")),
        ("IPv6", "string", IPv6Address("::ffff:192.0.2.1").packed, IPv6Address("::ffff:192.0.2.1")),
        ("IPv6", "string", IPv6Address("::192.0.2.1").packed, IPv6Address("::192.0.2.1")),
        ("Enum8('yes'=1)", "int", bytes([1]), 1),
        ("Enum16('yes'=1)", "int", struct.pack("<h", 1), 1),
    ],
)
def test_http_nondefault_read_formats_match_real_source_codec(
    native, source_format, payload, stored
):

    family = native.split("(")[0].lower()
    query_context = http_query_context(query_formats={family + "*": source_format})
    datatype = exact_http_type(get_from_name(native))
    carrier = datatype.read_column(http_source(payload), 1, query_context)[0]
    context = {"driver": "http", "read_formats": {family: source_format}}
    expression = native_text_expression("payload", native, context=context)
    assert NativeTextEngine(stored).run(expression) == typed_text(
        carrier, source_backend="ch", source_type=native
    )
    nested = f"Array({native})"
    expression = native_text_expression("payload", nested, context=context)
    assert NativeTextEngine([stored]).run(expression) == typed_text(
        [carrier], source_backend="ch", source_type=nested
    )


@pytest.mark.parametrize("driver", ["native", "http"])
@pytest.mark.parametrize("raw", [b"\xff", b"\x98", b"\xcf\xf0\xe8\xe2\xe5\xf2"])
def test_cp1251_sql_matches_real_source_decode_and_selected_target_writer(driver, raw):

    native = "Array(String)"
    wire = struct.pack("<Q", 1) + bytes([len(raw)]) + raw
    context = {"driver": driver, "strings_encoding": "cp1251"}
    if driver == "native":
        codec_context = native_context()
        codec_context.client_settings = {
            **codec_context.client_settings,
            "strings_encoding": "cp1251",
        }
        source = BytesIO(wire)
        reader = BufferedSocketReader(SimpleNamespace(recv_into=source.readinto), 256)
        carrier = read_column(codec_context, native, 1, reader)[0]
    else:
        carrier = exact_http_type(get_from_name(native)).read_column(
            http_source(wire), 1, http_query_context(encoding="cp1251")
        )[0]
    text = typed_text(carrier, source_backend="ch", source_type=native)
    expression = native_text_expression("payload", native, context=context)
    actual = NativeTextEngine([raw]).run(expression)
    output = BytesIO()
    writer = BufferedSocketWriter(SimpleNamespace(sendall=output.write), 256)
    target_context = native_context()
    target_context.client_settings = {
        **target_context.client_settings,
        "strings_encoding": "cp1251" if driver == "native" else "utf-8",
    }
    write_column(target_context, "payload", "String", [text], writer)
    writer.flush()
    actual_bytes = actual if isinstance(actual, bytes) else actual.encode()
    assert output.getvalue() == bytes([len(actual_bytes)]) + actual_bytes


def test_cp1251_native_top_string_uses_same_alias_byte_roundtrip():
    expression = native_text_expression(
        "payload", "String", context={"driver": "native", "strings_encoding": "cp1251"}
    )
    assert NativeTextEngine(b"\xff").run(expression) == b"\xff"
    assert NativeTextEngine(b"\x98").run(expression) == b"\x98"


def test_native_target_codec_rejects_unencodable_exact_text_without_substitution():
    context = {"driver": "native", "strings_encoding": "cp1251"}
    expression = native_text_expression(
        "payload", "Array(String)", context={**context, "strings_as_bytes": True}
    )
    # Metadata itself can contain characters the selected native target writer
    # cannot encode. SQL must reject rather than ICU-substitute a question mark.
    expression = native_text_expression(
        "payload", "Tuple(雪 Bool)", context={**context, "named_tuples_as_map": True}
    )
    with pytest.raises(ValueError, match="cannot encode"):
        NativeTextEngine((True,)).run(expression)


@pytest.mark.parametrize(
    ("native", "raw", "expected", "driver"),
    [
        ("String", b"\xff", "я", "http"),
        ("String", b"\x98", "98", "http"),
        ("FixedString(2)", b"\xff\x00", b"\xff", "native"),
        ("FixedString(2)", b"\x98\x00", b"\x98\x00", "native"),
    ],
)
def test_cp1251_top_level_codec_and_fixed_padding(native, raw, expected, driver):
    context = {"driver": driver, "strings_encoding": "cp1251", "fixed_strings_as_bytes": False}
    expression = native_text_expression("payload", native, context=context)
    assert NativeTextEngine(raw).run(expression) == expected


@pytest.mark.parametrize(
    ("native", "stored"),
    [
        ("Map(Float64, String)", OrderedMapPairs(((-0.0, "negative"), (0.0, "positive")))),
        (
            "Map(Tuple(Float64), String)",
            OrderedMapPairs((((-0.0,), "negative"), ((0.0,), "positive"))),
        ),
    ],
)
def test_map_signed_zero_keys_compare_equal_without_losing_value_bits(native, stored):
    expression = native_text_expression("payload", native)
    assert NativeTextEngine(stored).run(expression) == typed_text(
        stored, source_backend="ch", source_type=native
    )
