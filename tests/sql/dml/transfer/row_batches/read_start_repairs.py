"""A source query may retry a failed first page before any rows are published."""

from __future__ import annotations

import importlib
from types import SimpleNamespace

import pytest
from analytics_toolkit.sql.backends import get_backend_adapter
from analytics_toolkit.sql.execution.cancellation import AsyncSqlCancelled

source = importlib.import_module("analytics_toolkit.sql.dml.transfer.io.source")


def test_first_fetch_reconnects_with_original_retry_budget_and_keeps_prefetched_rows(monkeypatch):
    calls = []
    closed = []
    ref = {"connection": "first"}

    class Cursor:
        description = (("value", 23),)

        def __init__(self, connection):
            self.connection = connection
            self.rows = [(1,), (2,), (3,)]

        def fetchmany(self, size):
            calls.append((self.connection, size))
            if self.connection == "first":
                message = "connection reset before first FETCH"
                raise OSError(message)
            rows, self.rows = self.rows[:size], self.rows[size:]
            return rows

        def close(self):
            closed.append(self.connection)

    adapter = get_backend_adapter("gp")
    monkeypatch.setattr(
        adapter, "open_source_cursor", lambda connection, *_a, **_k: Cursor(connection)
    )
    monkeypatch.setattr(adapter, "rollback_quietly", lambda _connection: None)

    def replace(alias, target):
        assert alias == "source"
        assert target is ref
        target["connection"] = "second"

    monkeypatch.setattr(source, "replace_connection", replace)
    cursor, names = source._start_dbapi_query_with_retry(
        "source", "gp", ref, "SELECT value", 2, 0, fetch_size=2
    )
    assert names == ["value"]
    assert closed == ["first"]
    assert cursor.fetchmany(1) == [(1,)]
    assert cursor.fetchmany(3) == [(2,)]
    assert cursor.fetchmany(3) == [(3,)]
    assert cursor.fetchmany(3) == []
    assert calls == [("first", 2), ("second", 2), ("second", 3), ("second", 3)]


def test_first_page_terminal_error_stays_original_and_closes_failed_cursor(monkeypatch):
    error = ValueError("bad source statement")
    closed = []

    def fetch(_size):
        raise error

    cursor = SimpleNamespace(
        description=(("value", 23),), fetchmany=fetch, close=lambda: closed.append(True)
    )
    adapter = get_backend_adapter("gp")
    monkeypatch.setattr(adapter, "open_source_cursor", lambda *_a, **_k: cursor)
    monkeypatch.setattr(adapter, "rollback_quietly", lambda _connection: None)
    with pytest.raises(ValueError, match="bad source statement") as caught:
        source._start_dbapi_query_with_retry(
            "source", "gp", {"connection": object()}, "SELECT value", 1, 0, fetch_size=2
        )
    assert caught.value is error
    assert closed == [True]


def test_first_page_cancellation_closes_portal_without_retry(monkeypatch):
    closed = []

    def fetch(_size):
        message = "source cancelled"
        raise AsyncSqlCancelled(message)

    cursor = SimpleNamespace(
        description=(("value", 23),), fetchmany=fetch, close=lambda: closed.append(True)
    )
    adapter = get_backend_adapter("gp")
    monkeypatch.setattr(adapter, "open_source_cursor", lambda *_a, **_k: cursor)
    monkeypatch.setattr(adapter, "rollback_quietly", lambda _connection: None)
    with pytest.raises(AsyncSqlCancelled):
        source._start_dbapi_query_with_retry(
            "source", "gp", {"connection": object()}, "SELECT value", 3, 0, fetch_size=2
        )
    assert closed == [True]
