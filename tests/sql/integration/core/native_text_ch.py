"""Native text encoder against the disposable CH server and exact source codecs."""

from __future__ import annotations

import os
import uuid

import pytest
from analytics_toolkit import sql
from analytics_toolkit.sql.backends.ch.native_text_encoding import native_text_expression
from analytics_toolkit.sql.backends.native_text_context import bind_native_text_context
from analytics_toolkit.sql.backends.type_resolution import resolve_profile
from analytics_toolkit.sql.backends.value_profiles import ColumnProfile
from analytics_toolkit.sql.connection.config import get_connection_config
from analytics_toolkit.sql.core.exact_values import typed_text
from clickhouse_connect.datatypes.base import ch_read_formats
from clickhouse_connect.datatypes.format import set_read_format

from tests.sql.integration._support.identity import query_label

pytestmark = [pytest.mark.integration, pytest.mark.integration_core]


# Each expression is executed by ClickHouse, decoded through the selected
# transport's existing exact source codec, and encoded again entirely in SQL.
_SOURCES = [
    "CAST(true AS Bool)",
    "CAST(-0. AS Float64)",
    "reinterpretAsFloat64(toUInt64(9221120237041090577))",
    "reinterpretAsFloat64(toUInt64(1))",
    "reinterpretAsFloat32(toUInt32(1))",
    "reinterpretAsFloat32(toUInt32(2143289361))",
    "CAST([] AS Array(Int64))",
    "CAST([true, NULL, false] AS Array(Nullable(Bool)))",
    "tuple(toInt64(7), ['é', '雪', 'a/b', '\\\\u2028', '\\u2028', '\\u2029', "
    "'\\0\\1\\b\\f\\n\\r\\t\"\\\\'])",
    "CAST((7, true) AS Tuple(id Int64, enabled Bool))",
    "CAST(map(1, 'a', 1, 'b') AS Map(Int64, String))",
    "CAST(map(1, 'a', 2, 'b') AS Map(Int64, String))",
    "map(reinterpretAsFloat64(toUInt64(9223372036854775808)), "
    "'negative', toFloat64(0), 'positive')",
    "CAST(map() AS Map(Int64, String))",
    "map(unhex('FF'), toInt64(1), 'ff', toInt64(2))",
    "[toDecimal64('0.000000100', 9), toDecimal64('0', 9)]",
    "[toDecimal64('1.230', 3), toDecimal64('-0.010', 3)]",
    "[toDate('2024-01-02')]",
    "[toIPv6('::ffff:192.0.2.1'), toIPv6('2001:db8:0:0:1:0:0:1'), toIPv6('::')]",
    "CAST(-1 AS DateTime64(9, 'UTC'))",
    "[CAST(-1 AS DateTime64(9, 'UTC')), CAST(1 AS DateTime64(9, 'UTC'))]",
    "CAST([unhex('61FF'), 'é'] AS Array(String))",
    "CAST([unhex('61000000')] AS Array(FixedString(4)))",
]


def _label(purpose: str) -> str:
    return query_label(
        os.environ.get("SQL_INTEGRATION_RUN_ID", uuid.uuid4().hex[:8]),
        os.environ.get("SQL_INTEGRATION_TEST_ID", "manual"),
        purpose,
    )


@pytest.mark.sql_scenario("native_text.ch.exact_source")
def test_native_text_ch_matches_exact_source_codec():
    """Run under both HTTP/native profiles; no persistent resources are created."""
    connection = sql.get_sql_connection("ch_target")
    try:
        connection.enable_exact_source_values()
        config = get_connection_config("ch_target")
        context = bind_native_text_context({}, config, connection, {"payload": "String"})
        for index, source in enumerate(_SOURCES):
            query = f"SELECT payload, toTypeName(payload) FROM (SELECT {source} AS payload)"
            value, native = connection.query(
                query, settings={"log_comment": _label(f"text-source-{index}")}
            ).result_rows[0]
            expected = typed_text(value, source_backend="ch", source_type=native)
            expression = native_text_expression("payload", native, context=context)
            assert expression is not None, native
            query = f"SELECT {expression} FROM (SELECT {source} AS payload)"
            actual = connection.query(
                query, settings={"log_comment": _label(f"text-sql-{index}")}
            ).result_rows[0][0]
            assert actual == expected, (native, source, actual, expected)
        for index, raw in enumerate(
            (b"\xff", b"\x98", bytes(value for value in range(256) if value != 0x98))
        ):
            source = f"[unhex('{raw.hex()}')]"
            source_settings = {"log_comment": _label(f"cp1251-source-{index}")}
            source_kwargs = {}
            if config.driver == "native":
                source_settings["strings_encoding"] = "cp1251"
            else:
                source_kwargs["encoding"] = "cp1251"
            value = connection.query(
                f"SELECT {source}", settings=source_settings, **source_kwargs
            ).result_rows[0][0]
            expected = typed_text(value, source_backend="ch", source_type="Array(String)")
            codec_context = {**context, "strings_encoding": "cp1251"}
            expression = native_text_expression("payload", "Array(String)", context=codec_context)
            output_settings = {"log_comment": _label(f"cp1251-sql-{index}")}
            if config.driver == "native":
                output_settings["strings_encoding"] = "utf-8"
            actual = connection.query(
                f"SELECT {expression} FROM (SELECT {source} AS payload)", settings=output_settings
            ).result_rows[0][0]
            if config.driver == "native":
                actual = actual if isinstance(actual, bytes) else actual.encode()
                expected = expected.encode("cp1251")
            assert actual == expected, (raw.hex(), actual, expected)
    finally:
        connection.close()


_FORMATTED_SOURCES = [
    "toFloat64('0.00001')",
    "toFloat64('10000000000000000')",
    "toFloat64('20000000000000008')",
    "toFloat64('1e23')",
    "reinterpretAsFloat64(unhex('0100000000000000'))",
    "reinterpretAsFloat64(unhex('FFFFFFFFFFFFEF7F'))",
    "reinterpretAsFloat64(unhex('0000000000000080'))",
    "toFloat64('inf')",
    "toFloat64('-inf')",
    "toFloat64('nan')",
    "toFloat32('0.1')",
    "reinterpretAsFloat32(toUInt32(1))",
    "reinterpretAsFloat32(toUInt32(2139095039))",
    "CAST(NULL AS Nullable(Float64))",
    "CAST(NULL AS Nullable(Int64))",
    "toInt64(-7)",
    "toUInt64('18446744073709551615')",
    "CAST([-0., 0.00001, NULL] AS Array(Nullable(Float64)))",
    "[toUInt64('18446744073709551615'), toUInt64('9223372036854775808')]",
    "map(toFloat64(-0.), 'negative', toFloat64(0.), 'positive')",
    "map(toFloat64('nan'), 'first', toFloat64('nan'), 'last')",
]


@pytest.mark.sql_scenario("native_text.ch.global_numeric_formats")
def test_native_text_ch_global_numeric_formats_match_old_assignment():
    """Run real SQL for global string/signed formats under both transports."""
    previous = dict(ch_read_formats)
    connection = sql.get_sql_connection("ch_target")
    try:
        for native in ("Float32", "Float64", "Int64"):
            set_read_format(native, "string")
        set_read_format("UInt64", "signed")
        connection.enable_exact_source_values()
        config = get_connection_config("ch_target")
        for index, source in enumerate(_FORMATTED_SOURCES):
            query = f"SELECT payload, toTypeName(payload) FROM (SELECT {source} AS payload)"
            value, native = connection.query(
                query, settings={"log_comment": _label(f"formats-source-{index}")}
            ).result_rows[0]
            profile = ColumnProfile(native_type=native, source_backend="ch")
            profile.add(value)
            resolution = resolve_profile(
                profile,
                "ch",
                source_backend="ch",
                source_type=native,
                authoritative_type="Nullable(String)",
            )
            expected = resolution.convert(value)
            context = bind_native_text_context({}, config, connection, {"payload": native})
            expression = native_text_expression("payload", native, context=context)
            assert expression is not None, native
            query = f"SELECT {expression} FROM (SELECT {source} AS payload)"
            actual = connection.query(
                query, settings={"log_comment": _label(f"formats-sql-{index}")}
            ).result_rows[0][0]
            assert actual == expected, (native, source, actual, expected)
    finally:
        ch_read_formats.clear()
        ch_read_formats.update(previous)
        connection.close()
