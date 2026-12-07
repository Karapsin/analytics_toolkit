from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any

import pytest
from analytics_toolkit.sql.backends.ch.native_client import NativeClickHouseClient
from analytics_toolkit.sql.backends.ch.routing import ChClusterRouting, wrap_client
from analytics_toolkit.sql.execution.cancellation import (
    AsyncSqlCancelled,
    SqlCancellationScope,
    activate_cancellation_scope,
)
from analytics_toolkit.sql.metadata import column_names, column_probe


@pytest.fixture(autouse=True)
def offline_probe_cancellation(monkeypatch):
    monkeypatch.setattr(column_probe, "cancel_scope_queries", lambda scope: None)


@pytest.mark.parametrize(
    ("key", "table", "qualified"),
    [
        ("gp", "events", '"public"."events"'),
        ("gp_sandbox", '"odd.schema"."Mixed Name"', '"odd.schema"."Mixed Name"'),
        ("trino", "events", '"iceberg"."sandbox"."events"'),
        ("trino", "sales.events", '"iceberg"."sales"."events"'),
        ("trino", '"other.catalog"."sales"."Mixed Name"', '"other.catalog"."sales"."Mixed Name"'),
    ],
)
@pytest.mark.parametrize("empty", [False, True])
def test_dbapi_probe_preserves_names_and_closes_resources(
    monkeypatch: pytest.MonkeyPatch, key: str, table: str, qualified: str, empty: bool
) -> None:
    calls = []
    cursor = SimpleNamespace(
        description=[("ID",), ("display name",)],
        execute=calls.append,
        fetchall=lambda: [] if empty else [(1, "discard me")],
        close=lambda: calls.append("cursor closed"),
    )
    connection = SimpleNamespace(cursor=lambda: cursor, close=lambda: calls.append("closed"))

    def connect(db_key: str) -> SimpleNamespace:
        assert db_key == key
        return connection

    monkeypatch.setattr(column_names, "get_sql_connection", connect)
    assert column_names.table_column_names(key, table) == ("ID", "display name")
    assert calls[0].startswith("/* analytics_toolkit async_sql=")
    assert calls[0].split("\n", 1)[1] == f"SELECT * FROM {qualified} LIMIT 1"
    assert calls[1:] == ["cursor closed", "closed"]


@pytest.mark.parametrize("native", [False, True])
@pytest.mark.parametrize("empty", [False, True])
def test_ch_probe_includes_computed_columns_and_empty_metadata(
    monkeypatch: pytest.MonkeyPatch, native: bool, empty: bool
) -> None:
    calls = []
    names = ["id", "label", "bucket", "alias_id"]

    def execute(query: str, **kwargs: Any) -> Any:
        calls.append((query, kwargs))
        assert kwargs["settings"] == {
            "asterisk_include_materialized_columns": 1,
            "asterisk_include_alias_columns": 1,
        }
        rows = [] if empty else [(1, "discard me", 1, 1)]
        if native:
            assert kwargs["with_column_types"] is True
            return rows, [(name, "String") for name in names]
        assert kwargs["fmt"] == "JSON"
        return json.dumps({"meta": [{"name": name} for name in names], "data": rows}).encode()

    raw = SimpleNamespace(execute=execute, raw_query=execute)
    connection = NativeClickHouseClient(raw) if native else raw
    connection.close = lambda: calls.append("closed")
    monkeypatch.setattr(column_names, "get_sql_connection", lambda _: connection)
    assert column_names.table_column_names("ch", "`odd.db`.`Mixed Name`") == tuple(names)
    assert len(calls) == 2
    assert calls[0][0].startswith("/* analytics_toolkit async_sql=")
    assert calls[0][0].split("\n", 1)[1] == "SELECT * FROM `odd.db`.`Mixed Name` LIMIT 1"
    assert calls[-1] == "closed"


@pytest.mark.parametrize("key", ["gp", "trino", "ch"])
def test_probe_errors_close_and_try_metadata_once_on_a_fresh_connection(
    monkeypatch: pytest.MonkeyPatch, key: str
) -> None:
    calls = []

    def fail(query: str, *_args: Any, **_kwargs: Any) -> None:
        calls.append(query)
        message = "SELECT denied"
        raise PermissionError(message)

    connections = []

    def connect(_key):
        cursor = SimpleNamespace(execute=fail, close=lambda: calls.append("cursor closed"))
        connection = SimpleNamespace(
            cursor=lambda: cursor, raw_query=fail, query=fail, close=lambda: calls.append("closed")
        )
        connections.append(connection)
        return connection

    monkeypatch.setattr(column_names, "get_sql_connection", connect)
    with pytest.raises(PermissionError, match="SELECT denied"):
        column_names.table_column_names(key, "events")
    assert len(connections) == 2
    assert connections[0] is not connections[1]
    statements = [
        call.split("\n", 1)[-1]
        for call in calls
        if "async_sql=" in call or call.startswith(("SELECT", "DESCRIBE"))
    ]
    assert len(statements) == 2
    assert statements[0].startswith("SELECT * FROM")
    assert "LIMIT 1" in statements[0]
    assert "LIMIT 1" not in statements[1]
    assert calls.count("closed") == 2
    assert calls[-1] == "closed"
    if key != "ch":
        assert calls[-2] == "cursor closed"


@pytest.mark.parametrize("key", ["gp", "ch"])
def test_missing_result_metadata_uses_catalog_fallback(
    monkeypatch: pytest.MonkeyPatch, key: str
) -> None:
    closed = []
    cursor = SimpleNamespace(
        description=None,
        execute=lambda *_args: None,
        fetchall=lambda: [("fallback_id", "integer")],
        close=lambda: None,
    )
    connection = SimpleNamespace(
        cursor=lambda: cursor,
        raw_query=lambda *_args, **_kwargs: b'{"meta": [], "data": []}',
        query=lambda *_args, **_kwargs: SimpleNamespace(result_rows=[("fallback_id", "integer")]),
        close=lambda: closed.append(True),
    )
    monkeypatch.setattr(column_names, "get_sql_connection", lambda _: connection)
    assert column_names.table_column_names(key, "events") == ("fallback_id",)
    assert closed == [True, True]


def test_ch_http_probe_retains_cluster_routing_and_cancellation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = []
    scope = SqlCancellationScope()

    def query(statement: str, **kwargs: Any) -> bytes:
        calls.append((statement, kwargs))
        assert scope.marker in statement
        assert "cluster(" in statement
        assert "LIMIT 1" in statement
        return b'{"meta": [{"name": "id"}], "data": []}'

    raw = SimpleNamespace(raw_query=query, close=lambda: calls.append("closed"))
    config = SimpleNamespace(cluster_routing=ChClusterRouting("test_cluster"), database="default")
    client = wrap_client(raw, config)
    # Pair discovery is existing routing behavior; this fake has no managed pair.
    monkeypatch.setattr(client._managed_pairs, "resolve", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(column_names, "get_sql_connection", lambda _: client)
    with activate_cancellation_scope(scope):
        assert column_names.table_column_names("ch", "events") == ("id",)
    assert len(calls) == 2
    assert calls[0][1]["fmt"] == "JSON"
    assert calls[-1] == "closed"


@pytest.mark.parametrize("native", [False, True])
def test_ch_metadata_fallback_describes_the_routed_relation(monkeypatch, native):
    calls = []
    clients = []

    def probe(statement, **kwargs):
        calls.append(("probe", statement))
        message = "SELECT denied"
        raise PermissionError(message)

    def metadata(statement, **kwargs):
        calls.append(("metadata", statement))
        assert "cluster(" in statement
        assert "remote_cluster" in statement
        assert "odd.db" in statement
        assert "Mixed Name" in statement
        if native:
            assert kwargs["settings"]["strings_as_bytes"] is True
            assert "query_limit" not in kwargs
        else:
            assert "query_limit" not in kwargs  # Minimum HTTP SDK has no per-call override.
            assert kwargs["query_formats"] == {"String": "bytes"}
        return SimpleNamespace(result_rows=[("remote_only", "UInt64")])

    def query(statement, **kwargs):
        if statement.lstrip().startswith("DESCRIBE"):
            return metadata(statement, **kwargs)
        return probe(statement, **kwargs)

    def connect(key):
        raw = SimpleNamespace(
            raw_query=probe,
            query=query,
            is_native_transport=native,
            close=lambda: calls.append(("closed", "")),
        )
        config = SimpleNamespace(
            cluster_routing=ChClusterRouting("remote_cluster"), database="default"
        )
        client = wrap_client(raw, config)
        monkeypatch.setattr(client._managed_pairs, "resolve", lambda *args, **kwargs: None)
        clients.append(client)
        return client

    monkeypatch.setattr(column_names, "get_sql_connection", connect)
    assert column_names.table_column_names("ch", "`odd.db`.`Mixed Name`") == ("remote_only",)
    assert len(clients) == 2
    assert clients[0] is not clients[1]
    assert [kind for kind, statement in calls] == ["probe", "closed", "metadata", "closed"]


@pytest.mark.parametrize("cancel_before_connect", [False, True])
def test_cancelled_probe_does_not_return_columns(
    monkeypatch: pytest.MonkeyPatch, cancel_before_connect: bool
) -> None:
    scope = SqlCancellationScope()
    calls = []

    def query(*_args: Any, **_kwargs: Any) -> bytes:
        scope.request_cancel()
        return b'{"meta": [{"name": "id"}], "data": []}'

    def connect(_key: str) -> SimpleNamespace:
        calls.append("connected")
        return SimpleNamespace(raw_query=query, close=lambda: calls.append("closed"))

    monkeypatch.setattr(column_names, "get_sql_connection", connect)
    if cancel_before_connect:
        scope.request_cancel()
    with activate_cancellation_scope(scope), pytest.raises(AsyncSqlCancelled):
        column_names.table_column_names("ch", "events")
    assert calls == ([] if cancel_before_connect else ["connected", "closed"])
