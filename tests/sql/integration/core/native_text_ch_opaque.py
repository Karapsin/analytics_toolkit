"""Disposable engine proof for opaque HTTP source carriers and native SQL text."""

from __future__ import annotations

import os
import uuid

import pytest
from analytics_toolkit import sql
from analytics_toolkit.sql.backends import get_backend_adapter
from analytics_toolkit.sql.backends.ch.native_dynamic_metadata import collect_dynamic_types
from analytics_toolkit.sql.backends.ch.native_json_metadata import collect_json_types
from analytics_toolkit.sql.backends.ch.native_text_encoding import native_text_expression
from analytics_toolkit.sql.backends.native_text_context import bind_native_text_context
from analytics_toolkit.sql.backends.type_resolution import ResolvedColumn
from analytics_toolkit.sql.connection.config import get_connection_config
from clickhouse_driver.errors import UnknownTypeError

from tests.sql.integration._support.identity import query_label

pytestmark = [pytest.mark.integration, pytest.mark.integration_core]


_SOURCES = [
    "SELECT toDynamic(toInt64(7)) AS payload UNION ALL SELECT toDynamic('雪') "
    "UNION ALL SELECT toDynamic([toDynamic(toInt64(1)), toDynamic('nested')]) "
    "UNION ALL SELECT CAST(NULL AS Dynamic)",
    "SELECT toDynamic(toFloat64('nan')) AS payload "
    "UNION ALL SELECT toDynamic(toFloat64('-0.0')) "
    "UNION ALL SELECT toDynamic(fromUnixTimestamp64Nano(toInt64(-1)))",
    "SELECT CAST(toInt64(7) AS Variant(Int64, String, Array(Dynamic))) AS payload "
    "UNION ALL SELECT CAST('雪' AS Variant(Int64, String, Array(Dynamic))) "
    "UNION ALL SELECT CAST([toDynamic(toInt64(1)), toDynamic('nested')] "
    "AS Variant(Int64, String, Array(Dynamic)))",
    "SELECT map(toDynamic(true), 'bool', toDynamic(toInt64(1)), 'integer', "
    "toDynamic(toFloat64(1)), 'float', toDynamic(toDecimal64('1', 0)), 'decimal') AS payload",
    "SELECT toDynamic(map(fromUnixTimestamp64Nano(toInt64(1)), toInt64(10), "
    "fromUnixTimestamp64Nano(toInt64(2)), toInt64(20))) AS payload",
]


def _label(purpose: str) -> str:
    return query_label(
        os.environ.get("SQL_INTEGRATION_RUN_ID", uuid.uuid4().hex[:8]),
        os.environ.get("SQL_INTEGRATION_TEST_ID", "manual"),
        purpose,
    )


@pytest.mark.sql_scenario("native_text.ch.dynamic_variant_source")
def test_native_ch_dynamic_variant_text_matches_actual_source_conversion():
    connection = sql.get_sql_connection("ch_target")
    try:
        connection.enable_exact_source_values()
        config = get_connection_config("ch_target")
        if config.driver == "native":
            with pytest.raises(UnknownTypeError):
                connection.query(
                    "SELECT toDynamic(toInt64(7)) AS payload",
                    settings={"log_comment": _label("native-unsupported-dynamic")},
                )
            return
        adapter = get_backend_adapter("ch")
        for index, source in enumerate(_SOURCES):
            fixture = f"({source}) AS native_opaque_fixture"
            native = connection.query(
                f"SELECT toTypeName(payload) FROM {fixture} LIMIT 1",
                settings={"log_comment": _label(f"opaque-type-{index}")},
            ).result_rows[0][0]
            source_types = {"payload": native}
            context = bind_native_text_context({}, config, connection, source_types)
            inventory = collect_dynamic_types(
                adapter,
                connection,
                fixture,
                source_types,
                query_label=_label(f"opaque-metadata-{index}"),
            )
            context = {**context, "dynamic_types": inventory}
            expression = native_text_expression("payload", native, context=context)
            assert expression is not None, (native, inventory)
            mapping = ResolvedColumn(
                target_type="String", target_backend="ch", source_type=native, source_backend="ch"
            )
            rows = connection.query(
                f"SELECT payload, {expression} AS encoded FROM {fixture}",
                settings={"log_comment": _label(f"opaque-values-{index}")},
            ).result_rows
            assert rows
            for value, encoded in rows:
                assert encoded == mapping.convert(value), (native, inventory)
    finally:
        connection.close()


@pytest.mark.sql_scenario("native_text.ch.json_object_order")
def test_native_ch_json_text_sorts_object_keys_deterministically():
    connection = sql.get_sql_connection("ch_target")
    try:
        connection.enable_exact_source_values()
        config = get_connection_config("ch_target")
        adapter = get_backend_adapter("ch")
        source = 'SELECT CAST(\'{"z":3,"a":{"z":2,"a":true}}\' AS JSON) AS payload'
        fixture = f"({source}) AS native_json_fixture"
        native = connection.query(
            f"SELECT toTypeName(payload) FROM {fixture} LIMIT 1",
            settings={"log_comment": _label("json-type")},
        ).result_rows[0][0]
        source_types = {"payload": native}
        context = bind_native_text_context({}, config, connection, source_types)
        paths = collect_json_types(
            adapter, connection, fixture, source_types, query_label=_label("json-metadata")
        )
        context = {**context, "json_paths": paths}
        expression = native_text_expression("payload", native, context=context)
        assert expression is not None, (native, paths)
        mapping = ResolvedColumn(
            target_type="String", target_backend="ch", source_type=native, source_backend="ch"
        )
        expected = mapping.convert({"a": {"a": True, "z": 2}, "z": 3})
        rows = connection.query(
            f"SELECT payload, {expression} AS encoded FROM {fixture}",
            settings={"log_comment": _label("json-values")},
        ).result_rows
        assert len(rows) == 1
        assert rows[0][0] == {"z": 3, "a": {"z": 2, "a": True}}
        assert rows[0][1] == expected
    finally:
        connection.close()
