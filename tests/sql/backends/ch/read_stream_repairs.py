"""Command routing, bounded metadata recovery and transport cancellation regressions."""

from __future__ import annotations

import importlib
import json
from types import SimpleNamespace

import pytest
from analytics_toolkit import sql
from analytics_toolkit.sql.backends import get_backend_adapter
from analytics_toolkit.sql.backends.ch import native_client
from analytics_toolkit.sql.backends.ch.discarded_results import execute_discarded
from analytics_toolkit.sql.backends.ch.http_codec import ExactHTTPClient
from analytics_toolkit.sql.backends.ch.native_client import NativeClickHouseClient
from analytics_toolkit.sql.backends.ch.read_scope import unlimited_read_scope
from analytics_toolkit.sql.backends.pure_queries import is_pure_result_query
from analytics_toolkit.sql.execution.cancellation import (
    AsyncSqlCancelled,
    SqlCancellationScope,
    activate_cancellation_scope,
)
from clickhouse_connect.driver.query import QueryResult

from tests.sql.backends.ch.read_column_stream import HTTPBlocks, HTTPClient, NativeClient

read_module = importlib.import_module("analytics_toolkit.sql.dml.io.read_sql")


def test_empty_http_native_response_recovers_only_zero_row_json_metadata():
    calls = []

    class Client:
        def query_column_block_stream(self, query, **_kwargs):
            calls.append(query)
            return QueryResult([], iter(()), (), ()).column_block_stream

        def raw_query(self, query, *, fmt):
            assert fmt == "JSON"
            assert "LIMIT 0" in query
            assert "SELECT value" in query
            calls.append(query)
            return json.dumps({"meta": [{"name": "value", "type": "UInt64"}], "data": []})

    with ExactHTTPClient(Client()).query_column_stream("SELECT value") as batches:
        pages = list(batches)
    assert len(pages) == 1
    assert pages[0].column_names == ("value",)
    assert pages[0].row_count == 0
    assert len(calls) == 2


@pytest.mark.parametrize("transport", ["http", "native"])
def test_cancel_at_header_never_advances_another_transport_read(transport):
    scope = SqlCancellationScope()

    def values():
        if transport == "native":
            yield [("value", "UInt8")]
        pytest.fail("Cancelled stream must not request another transport block")
        yield None

    client = (
        ExactHTTPClient(HTTPClient(HTTPBlocks(("value",), values())))
        if transport == "http"
        else NativeClickHouseClient(NativeClient(values()))
    )
    with activate_cancellation_scope(scope), client.query_column_stream("SELECT value") as batches:
        assert next(batches).row_count == 0
        scope.request_cancel()
        with pytest.raises(AsyncSqlCancelled):
            next(batches)


def test_discarded_http_results_ignore_client_limit_and_restore_it_afterwards():
    seen = []

    class Client(HTTPClient):
        def query_column_block_stream(self, query, **kwargs):
            seen.append((self.query_limit, query))
            return super().query_column_block_stream(query, **kwargs)

    raw = Client(HTTPBlocks(("value",), [([1, 2, 3],)]))
    client = ExactHTTPClient(raw)
    execute_discarded(get_backend_adapter("ch"), client, "SELECT value LIMIT 3")
    assert seen == [(0, "SELECT value LIMIT 3")]
    assert raw.query_limit == 7


def test_metadata_scope_is_unlimited_without_changing_later_public_reads():
    seen = []

    class Client(HTTPClient):
        def query_column_block_stream(self, query, **kwargs):
            seen.append(self.query_limit)
            return super().query_column_block_stream(query, **kwargs)

    raw = Client(HTTPBlocks(("value",), []))
    client = ExactHTTPClient(raw)
    with unlimited_read_scope(), client.query_column_stream("SELECT value") as batches:
        list(batches)
    with client.query_column_stream("SELECT value") as batches:
        list(batches)
    assert seen == [0, 7]


@pytest.mark.parametrize("count", [None, 0, 7])
def test_native_discard_keeps_known_zero_and_unknown_write_counts(monkeypatch, count):
    monkeypatch.setattr(native_client, "install_exact_native_codec", lambda _client: None)

    class Raw(NativeClient):
        def __init__(self):
            super().__init__([[("value", "UInt8")], (1,)])
            self.connection = SimpleNamespace(_atk_written_rows_known=True)
            self.last_query = SimpleNamespace(progress=SimpleNamespace(written_rows=99))

        def execute_iter(self, query, **kwargs):
            assert self.connection._atk_written_rows_known is False
            self.connection._atk_written_rows_known = count is not None
            self.last_query.progress.written_rows = count
            return super().execute_iter(query, **kwargs)

    raw = Raw()
    result = execute_discarded(get_backend_adapter("ch"), NativeClickHouseClient(raw), "SELECT 1")
    assert result == (None if count is None else {"written_rows": count})
    assert len(raw.calls) == 1


@pytest.mark.parametrize("query", ["SELECT 1 FORMAT Null", "SELECT 1 FORMAT TSV"])
def test_explicit_format_keeps_command_route_and_export_rejects_before_connection(
    monkeypatch, query, tmp_path
):
    commands = []
    client = SimpleNamespace(command=commands.append)
    execute_discarded(get_backend_adapter("ch"), client, query)
    assert commands == [query]
    assert not is_pure_result_query(query, "clickhouse")
    monkeypatch.setattr(read_module, "get_sql_connection", lambda _key: pytest.fail("Reject first"))
    with pytest.raises(read_module.InvalidSqlInputError):
        sql.read("ch", query, export_only=True, to_csv=str(tmp_path / "result.csv"))


def test_successful_native_command_read_does_not_require_stream_header_or_replay(monkeypatch):
    calls = []

    class Client:
        def query(self, query, *, column_oriented):
            assert column_oriented
            calls.append(query)
            return SimpleNamespace(column_names=(), result_columns=(), row_count=0)

        def query_column_stream(self, *_args, **_kwargs):
            pytest.fail("Commands must retain guarded eager submission")

        def close(self):
            pass

    monkeypatch.setattr(read_module, "get_sql_connection", lambda _key: Client())
    result = sql.read("ch", "INSERT INTO target SELECT * FROM source", retry_cnt=3)
    assert result.empty
    assert len(calls) == 1
