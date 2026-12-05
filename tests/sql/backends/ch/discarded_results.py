"""Only discarded setup results stream; command return behavior stays unchanged."""

from __future__ import annotations

import importlib
from types import SimpleNamespace

import pytest
from analytics_toolkit import sql
from analytics_toolkit.sql.backends import pure_queries
from analytics_toolkit.sql.backends.ch.discarded_results import execute_setup

from tests.sql._support.ch_discarded_results import CommandStreamClient

execution = importlib.import_module("analytics_toolkit.sql.dml.io.execute_sql")


def test_setup_select_consumes_column_batches_and_closes_without_command():
    fetched = []
    closed = []

    def batches():
        try:
            for count in range(3):
                fetched.append(count)
                yield object()
        finally:
            closed.append(True)

    adapter = SimpleNamespace(iter_read_columns=lambda *args: batches())
    connection = SimpleNamespace(command=lambda *args: pytest.fail("eager setup SELECT"))
    execute_setup(adapter, connection, "select number from numbers(1000000)")
    assert fetched == [0, 1, 2]
    assert closed == [True]


def test_setup_command_keeps_existing_submission_and_effects():
    commands = []
    connection = SimpleNamespace(command=commands.append)
    adapter = SimpleNamespace(iter_read_columns=lambda *args: pytest.fail("streamed command"))
    execute_setup(adapter, connection, "create temporary table stage (id UInt64)")
    assert commands == ["create temporary table stage (id UInt64)"]


def test_setup_stream_failure_closes_and_keeps_primary():
    closed = []

    def batches():
        try:
            yield object()
            message = "setup stream failed"
            raise RuntimeError(message)
        finally:
            closed.append(True)

    adapter = SimpleNamespace(iter_read_columns=lambda *args: batches())
    with pytest.raises(RuntimeError, match="setup stream failed"):
        execute_setup(adapter, object(), "select number from numbers(1000000)")
    assert closed == [True]


def test_public_execute_large_select_streams_without_command_or_fake_affected_count(monkeypatch):
    connection = CommandStreamClient(rows=1_000_001)
    monkeypatch.setattr(execution, "get_sql_connection", lambda _key: connection)
    result = sql.execute(
        "ch", "SELECT number FROM numbers(1000001)", return_metadata=True, retry_cnt=1
    )
    assert result.data is None
    assert result.metadata.affected_rows is None
    assert sum(connection.page_sizes) == 1_000_001
    assert max(connection.page_sizes) == 10_000
    assert [kind for kind, _statement in connection.events] == ["stream"]
    assert connection.closed_streams == 1
    assert connection.close_calls == 1


@pytest.mark.parametrize(
    ("acknowledgement", "expected"),
    [({}, None), ({"written_rows": 0}, 0), ({"written_rows": 9}, 9)],
)
def test_public_execute_insert_streams_setup_and_preserves_final_native_count(
    monkeypatch, acknowledgement, expected
):
    connection = CommandStreamClient(acknowledgement)
    monkeypatch.setattr(execution, "get_sql_connection", lambda _key: connection)
    result = sql.execute_insert(
        "ch",
        "public.target",
        "SELECT 1; SELECT 9",
        return_metadata=True,
        retry_cnt=1,
    )
    assert [kind for kind, _statement in connection.events] == ["stream", "command"]
    assert connection.events[0][1] == "SELECT 1"
    assert connection.events[1][1].startswith("INSERT INTO public.target")
    assert result.metadata.affected_rows == expected
    assert result.metadata.inserted_rows == expected
    assert result.rows == (0 if expected is None else expected)
    assert connection.closed_streams == 1


def test_public_execute_mixed_command_then_select_never_reuses_previous_write_count(monkeypatch):
    connection = CommandStreamClient({"written_rows": 42})
    monkeypatch.setattr(execution, "get_sql_connection", lambda _key: connection)
    result = sql.execute(
        "ch",
        "INSERT INTO target VALUES (42); SELECT 1",
        return_metadata=True,
        retry_cnt=1,
    )
    assert [kind for kind, _statement in connection.events] == ["command", "stream"]
    assert result.metadata.affected_rows is None


def test_large_mutation_commands_do_not_build_a_result_query_ast(monkeypatch):
    monkeypatch.setattr(
        pure_queries.sqlglot, "parse", lambda *a, **k: pytest.fail("parsed mutation payload AST")
    )
    statement = "/* query label */ INSERT INTO target VALUES " + ",".join(
        "(1)" for _ in range(10000)
    )
    assert pure_queries.is_pure_result_query(statement, "clickhouse") is False


def test_public_execute_bare_select_keeps_none_return(monkeypatch):
    connection = CommandStreamClient()
    monkeypatch.setattr(execution, "get_sql_connection", lambda _key: connection)
    assert sql.execute("ch", "SELECT 1", retry_cnt=1) is None
    assert [kind for kind, _statement in connection.events] == ["stream"]
    assert connection.close_calls == 1
