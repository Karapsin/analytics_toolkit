"""Disposable SQL proof of decoded JSON replay versus the unchanged raw lane."""

from __future__ import annotations

import json
import os
import uuid
from io import BytesIO
from types import SimpleNamespace

import pytest
from analytics_toolkit import sql
from analytics_toolkit.sql.backends import get_backend_adapter
from analytics_toolkit.sql.backends.ch.insert import normalize_typed_row
from analytics_toolkit.sql.backends.ch.native_codec import read_column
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
from clickhouse_connect.datatypes.base import ch_read_formats
from clickhouse_connect.datatypes.format import set_read_format
from clickhouse_connect.datatypes.registry import get_from_name
from clickhouse_connect.driver.insert import InsertContext
from clickhouse_driver.bufferedwriter import BufferedSocketWriter
from clickhouse_driver.columns.service import write_column
from clickhouse_driver.reader import read_binary_bytes

from tests.sql.backends.ch._support.exact_transport import BinaryNativeSource, native_context
from tests.sql.integration._support.identity import query_label

pytestmark = [pytest.mark.integration, pytest.mark.integration_core]


def _label(purpose: str) -> str:
    return query_label(
        os.environ.get("SQL_INTEGRATION_RUN_ID", uuid.uuid4().hex[:8]),
        os.environ.get("SQL_INTEGRATION_TEST_ID", "manual"),
        purpose,
    )


def _http_written_value(value):
    datatype = get_from_name("JSON")
    context = InsertContext("_json_replay_proof", ["payload"], [datatype], data=[[value]])
    context.start_column("payload")
    encoded = bytearray()
    datatype.write_column([value], encoded, context)
    wire = BytesIO(encoded)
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
    result = read_column(context, "JSON", 1, wire)[0]
    assert not wire.read()
    return result


def _old_written_value(value, native, driver):
    profile = ColumnProfile(native_type=native, source_backend="ch")
    profile.add(value)
    mapping = resolve_profile(
        profile,
        "ch",
        source_type=native,
        source_backend="ch",
        authoritative_type="JSON",
        allow_pending_native_assignment=True,
    )
    assert not mapping.native_assignment_required
    assert not mapping.text_fallback
    converted = normalize_typed_row(
        ("payload",),
        (mapping.convert(value),),
        {"payload": "JSON"},
        native_transport=driver == "native",
    )[0]
    writer = _http_written_value if driver == "http" else _native_written_value
    return writer(converted)


def _native_dotted_map_replay(connection, adapter, context):
    source = "map('x.y', toInt64(7))"
    value = connection.query(
        f"SELECT {source}", settings={"log_comment": _label("map-source")}
    ).result_rows[0][0]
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
    actual, paths = connection.query(
        query, settings={"log_comment": _label("map-dotted-normalization")}
    ).result_rows[0]
    assert json.loads(actual) == expected
    assert paths == {"value.x.y": "Int64"}


@pytest.mark.sql_scenario("native_json.ch.decoded_replay")
def test_native_json_replay_matches_actual_source_profile_and_transport_writer():
    """Exercise shared/promoted layouts and both configured driver profiles."""
    previous = dict(ch_read_formats)
    connection = sql.get_sql_connection("ch_target")
    try:
        set_read_format("Int64", "string")
        connection.enable_exact_source_values()
        config = get_connection_config("ch_target")
        adapter = get_backend_adapter("ch")
        for maximum in (0, 1):
            source = (
                f'SELECT CAST(\'{{"a":7,"z":2}}\' AS JSON(max_dynamic_paths={maximum})) AS payload'
            )
            fixture = f"({source}) AS native_json_replay_fixture"
            value, native = connection.query(
                f"SELECT payload, toTypeName(payload) FROM {fixture}",
                settings={"log_comment": _label(f"replay-source-{maximum}")},
            ).result_rows[0]
            expected = _old_written_value(value, native, config.driver)
            assert expected == (
                {"a": "7", "z": "2"} if config.driver == "http" else {"a": 7, "z": 2}
            )
            sources = {"payload": native}
            context = bind_native_text_context({}, config, connection, sources)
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
            actual = connection.query(
                owned_query,
                settings={"log_comment": _label(f"replay-sql-{maximum}")},
            ).result_rows[0][0]
            assert json.loads(actual) == expected

            raw_context = {**context, "native_decoded_replay": False}
            assert (
                native_json_replay_expression("payload", native, "JSON", context=raw_context)
                is None
            )
            raw = connection.query(
                f"SELECT toJSONString(payload) FROM {fixture}",
                settings={"log_comment": _label(f"replay-raw-{maximum}")},
            ).result_rows[0][0]
            assert json.loads(raw) == {"a": 7, "z": 2}
        if config.driver == "native":
            _native_dotted_map_replay(connection, adapter, context)
    finally:
        ch_read_formats.clear()
        ch_read_formats.update(previous)
        connection.close()
