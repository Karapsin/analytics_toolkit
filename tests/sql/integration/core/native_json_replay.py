"""Disposable SQL proof of decoded JSON replay versus the unchanged raw lane."""

from __future__ import annotations

import json
import os
import uuid
from types import SimpleNamespace
from typing import TYPE_CHECKING

import pytest
from analytics_toolkit import sql
from analytics_toolkit.sql.backends import get_backend_adapter
from analytics_toolkit.sql.backends.ch.insert import normalize_typed_row
from analytics_toolkit.sql.backends.ch.native_json_metadata import collect_json_types
from analytics_toolkit.sql.backends.ch.native_json_native_writer import native_json_writer_leaf_sql
from analytics_toolkit.sql.backends.ch.native_json_replay import (
    capture_json_writer_metadata,
    native_json_replay_expression,
)
from analytics_toolkit.sql.backends.ch.native_text_encoding import _Encoder
from analytics_toolkit.sql.backends.native_copy_replay import append_native_replay_settings
from analytics_toolkit.sql.backends.native_text_context import bind_native_text_context
from analytics_toolkit.sql.backends.type_resolution import resolve_profile
from analytics_toolkit.sql.backends.value_profiles import ColumnProfile
from analytics_toolkit.sql.connection.config import get_connection_config
from analytics_toolkit.sql.execution.labels import apply_query_label
from clickhouse_connect.datatypes.base import ch_read_formats
from clickhouse_connect.datatypes.format import set_read_format
from clickhouse_connect.datatypes.registry import get_from_name
from clickhouse_connect.driver.insert import InsertContext
from clickhouse_driver.bufferedwriter import BufferedSocketWriter
from clickhouse_driver.columns.service import get_column_by_spec, write_column
from clickhouse_driver.reader import read_binary_bytes

from tests.sql.backends.ch._support.exact_transport import BinaryNativeSource, native_context
from tests.sql.integration._support.backends import integration_table
from tests.sql.integration._support.identity import query_label

if TYPE_CHECKING:
    from tests.sql.integration._support.resources import ResourceRegistry

pytestmark = [pytest.mark.integration, pytest.mark.integration_core]
_ALIAS = "ch_target"


def _label(purpose: str) -> str:
    return query_label(
        os.environ.get("SQL_INTEGRATION_RUN_ID", uuid.uuid4().hex[:8]),
        os.environ.get("SQL_INTEGRATION_TEST_ID", "manual"),
        purpose,
    )


def _probe(connection, statement: str, purpose: str):
    return connection.query(apply_query_label(statement, _label(purpose))).result_rows


def _http_written_value(value):
    datatype = get_from_name("JSON")
    context = InsertContext("_json_replay_proof", ["payload"], [datatype], data=[[value]])
    context.start_column("payload")
    encoded = bytearray()
    datatype.write_column([value], encoded, context)
    wire = BinaryNativeSource(encoded)
    assert int.from_bytes(wire.read(8), "little") == 1
    result = json.loads(read_binary_bytes(wire))
    assert not wire.read()
    return result


def _native_written_value(value):
    chunks = []
    buffer = BufferedSocketWriter(SimpleNamespace(sendall=chunks.append), 1024)
    context = native_context()
    write_column(context, "payload", "JSON", [value], buffer)
    buffer.flush()
    wire = BinaryNativeSource(b"".join(chunks))
    assert wire.getvalue()[:8] == (2).to_bytes(8, "little")
    column = get_column_by_spec("JSON", {"context": context})
    column.read_state_prefix(wire)
    types = {
        path: tuple(child.variant_specs)
        for path, child in zip(column.sorted_dynamic_paths, column.dynamic_columns)
    }
    result = column.read_data(1, wire)[0]
    assert not wire.read()
    return result, types


def _old_prepared_value(value, native, driver):
    profile = ColumnProfile(native_type=native, source_backend="ch")
    profile.add(value)
    mapping = resolve_profile(
        profile,
        "ch",
        source_type=native,
        source_backend="ch",
        # Profile the carrier against its source declaration. Storage options
        # belong to the column and do not change the SDK's JSON writer.
        authoritative_type=native,
        allow_pending_native_assignment=True,
    )
    assert not mapping.native_assignment_required
    assert not mapping.text_fallback
    return normalize_typed_row(
        ("payload",),
        (mapping.convert(value),),
        {"payload": "JSON"},
        native_transport=driver == "native",
    )[0]


def _old_written_value(value, native, driver):
    prepared = _old_prepared_value(value, native, driver)
    if driver == "http":
        return _http_written_value(prepared)
    return _native_written_value(prepared)[0]


def _native_dotted_map_replay(connection, adapter, context):
    source = "map('x.y', toInt64(7))"
    [(value,)] = _probe(connection, f"SELECT {source}", "map-source")
    expected = _old_written_value({"value": value}, "JSON", "native")
    assert expected == {"value": {"x": {"y": 7}}}
    encoder = _Encoder(context)
    leaf = native_json_writer_leaf_sql("source_map", "Map(String, Int64)", encoder=encoder)
    assert leaf is not None
    document = encoder.finish(f"CAST(concat('{{\"value\":', {leaf}, '}}') AS JSON)")
    owned = append_native_replay_settings(
        adapter, f"SELECT {document} AS normalized FROM (SELECT {source} AS source_map)", context
    )
    query = (
        "SELECT toJSONString(normalized), JSONAllPathsWithTypes(normalized) "
        f"FROM ({owned}) AS native_map_replay"
    )
    [(actual, paths)] = _probe(connection, query, "map-dotted-normalization")
    assert json.loads(actual) == expected
    assert paths == {"value.x.y": "Int64"}


def _seed(registry: ResourceRegistry, purpose: str, native: str, source: str) -> str:
    table = registry.table(_ALIAS, integration_table("ch", purpose))
    sql.execute(
        _ALIAS,
        f"CREATE TABLE {table} (payload {native}) ENGINE=MergeTree ORDER BY tuple()",
        query_label=_label(f"{purpose}-create"),
        retry_cnt=1,
    )
    sql.execute(
        _ALIAS,
        f"INSERT INTO {table} {source}",
        query_label=_label(f"{purpose}-seed"),
        retry_cnt=1,
    )
    return table


def _copy(source: str, target: str, *, replace: bool) -> None:
    sql.create_table(
        _ALIAS,
        target,
        sql=f"SELECT payload FROM {source}",
        insert_data=True,
        drop_if_exists=replace,
        ch_distributed_table=False,
        order_by="tuple()",
        query_label=_label("decoded-self-copy" if replace else "raw-copy"),
        retry_cnt=1,
    )


def _stored_document(connection, relation: str, purpose: str):
    [(document, paths)] = _probe(
        connection,
        f"SELECT toJSONString(payload), JSONAllPathsWithTypes(payload) FROM {relation}",
        purpose,
    )
    return json.loads(document), paths


def _assert_stored_lanes(connection, registry, maximum, source, expected):
    native = f"JSON(max_dynamic_paths={maximum})"
    seed = _seed(registry, f"replay_{maximum}", native, source)
    [(promoted, shared)] = _probe(
        connection,
        f"SELECT JSONDynamicPaths(payload), JSONSharedDataPaths(payload) FROM {seed}",
        f"replay-layout-{maximum}",
    )
    assert len(promoted) == maximum
    assert len(shared) == 2 - maximum
    assert not set(promoted).intersection(shared)
    assert set(promoted).union(shared) == {"a", "z"}
    raw = registry.table(_ALIAS, integration_table("ch", f"raw_{maximum}"))
    _copy(seed, raw, replace=False)
    assert _stored_document(connection, raw, f"raw-readback-{maximum}") == (
        {"a": 7, "z": 2},
        {"a": "Int64", "z": "Int64"},
    )
    _copy(seed, seed, replace=True)
    leaf_type = "String" if isinstance(expected["a"], str) else "Int64"
    assert _stored_document(connection, seed, f"decoded-readback-{maximum}") == (
        expected,
        {"a": leaf_type, "z": leaf_type},
    )


def _assert_native_array_subtypes(connection, registry):
    document = '{"all_null":[null,null],"empty":[],"nested":[[1,null],[2,3]]}'
    source = (
        f"SELECT CAST('{document}' AS JSON) AS payload "
        "SETTINGS input_format_json_infer_incomplete_types_as_strings=1, "
        "schema_inference_make_columns_nullable=1"
    )
    relation = _seed(registry, "array_subtypes", "JSON", source)
    [(carrier,)] = _probe(connection, f"SELECT payload FROM {relation}", "arrays-source")
    prepared = _old_prepared_value(carrier, "JSON", "native")
    expected, types = _native_written_value(prepared)
    assert set(expected) == set(types) == {"all_null", "empty", "nested"}
    assert types["all_null"] == types["empty"] == ("Array(Nullable(String))",)
    assert types["nested"][0].startswith("Array(Array(")
    _copy(relation, relation, replace=True)
    assert _stored_document(connection, relation, "arrays-readback") == (
        expected,
        {path: variants[0] for path, variants in types.items()},
    )


@pytest.mark.sql_scenario("native_json.ch.decoded_replay")
def test_native_json_replay_matches_actual_source_profile_and_transport_writer(
    resource_registry: ResourceRegistry,
):
    """Exercise shared/promoted layouts and both configured driver profiles."""
    previous = dict(ch_read_formats)
    connection = sql.get_sql_connection(_ALIAS)
    try:
        set_read_format("Int64", "string")
        connection.enable_exact_source_values()
        config = get_connection_config(_ALIAS)
        adapter = get_backend_adapter("ch")
        for maximum in (0, 1):
            source = (
                f'SELECT CAST(\'{{"a":7,"z":2}}\' AS JSON(max_dynamic_paths={maximum})) AS payload'
            )
            fixture = f"({source}) AS native_json_replay_fixture"
            [(value, native)] = _probe(
                connection,
                f"SELECT payload, toTypeName(payload) FROM {fixture}",
                f"replay-source-{maximum}",
            )
            expected = _old_written_value(value, native, config.driver)
            assert expected == (
                {"a": "7", "z": "2"} if config.driver == "http" else {"a": 7, "z": 2}
            )
            sources = {"payload": native}
            context = bind_native_text_context(
                {}, config, connection, {"payload": "JSON"}, source_types=sources
            )
            paths = collect_json_types(
                adapter,
                connection,
                fixture,
                sources,
                query_label=_label(f"replay-metadata-{maximum}"),
            )
            context = {
                **context,
                **capture_json_writer_metadata(config.driver),
                "json_paths": paths,
                "native_decoded_replay": True,
            }
            expression = native_json_replay_expression("payload", native, "JSON", context=context)
            assert expression is not None, (config.driver, native, context)
            owned_query = append_native_replay_settings(
                adapter, f"SELECT toJSONString({expression}) FROM {fixture}", context
            )
            [(actual,)] = _probe(connection, owned_query, f"replay-sql-{maximum}")
            assert json.loads(actual) == expected

            raw_context = {**context, "native_decoded_replay": False}
            assert (
                native_json_replay_expression("payload", native, "JSON", context=raw_context)
                is None
            )
            [(raw,)] = _probe(
                connection,
                f"SELECT toJSONString(payload) FROM {fixture}",
                f"replay-raw-{maximum}",
            )
            assert json.loads(raw) == {"a": 7, "z": 2}
            _assert_stored_lanes(connection, resource_registry, maximum, source, expected)
        if config.driver == "native":
            _native_dotted_map_replay(connection, adapter, context)
            _assert_native_array_subtypes(connection, resource_registry)
    finally:
        ch_read_formats.clear()
        ch_read_formats.update(previous)
        connection.close()
