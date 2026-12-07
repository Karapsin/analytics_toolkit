"""A stalled driver cannot prevent the fresh metadata-only fallback."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from threading import Event
from types import SimpleNamespace

import pytest
from analytics_toolkit.sql.execution.backend_options import (
    backend_operation,
    current_backend_operation,
)
from analytics_toolkit.sql.execution.cancellation import (
    AsyncSqlCancelled,
    SqlCancellationScope,
    activate_cancellation_scope,
)
from analytics_toolkit.sql.metadata import column_names, column_probe


def install(monkeypatch, connect, probe, metadata, *, backend="gp"):
    monkeypatch.setattr(column_names, "_PROBE_TIMEOUT_SECONDS", 0.05)
    monkeypatch.setattr(
        column_names,
        "get_connection_config",
        lambda key: SimpleNamespace(backend=backend, connection_key=key),
    )
    monkeypatch.setattr(column_names, "get_sql_connection", connect)
    monkeypatch.setattr(
        column_names,
        "get_backend_adapter",
        lambda backend: SimpleNamespace(
            get_table_column_names=probe, get_table_column_types=metadata
        ),
    )


def test_failed_probe_closes_client_before_metadata_only_fallback(monkeypatch):
    calls = []
    clients = [
        SimpleNamespace(close=lambda: calls.append("close-probe")),
        SimpleNamespace(close=lambda: calls.append("close-metadata")),
    ]

    def probe(*args, **kwargs):
        calls.append("probe")
        message = "probe failed"
        raise RuntimeError(message)

    def metadata(*args, **kwargs):
        calls.append("metadata")
        return {"fresh": "INTEGER"}

    install(monkeypatch, lambda key: clients.pop(0), probe, metadata)
    assert column_names.table_column_names("gp", "public.orders") == ("fresh",)
    assert calls == ["probe", "close-probe", "metadata", "close-metadata"]


def test_failed_connection_also_uses_a_fresh_metadata_client(monkeypatch):
    opened = []

    def connect(key):
        opened.append(key)
        if len(opened) == 1:
            message = "probe connection unavailable"
            raise ConnectionError(message)
        return SimpleNamespace(close=lambda: None)

    install(
        monkeypatch,
        connect,
        lambda *args, **kwargs: pytest.fail("failed connection started probe"),
        lambda *args, **kwargs: {"fresh": "INTEGER"},
    )
    assert column_names.table_column_names("gp", "public.orders") == ("fresh",)
    assert opened == ["gp", "gp"]


@pytest.mark.parametrize("table", ["Orders", '"Mixed Name"', 'sales."Mixed Name"'])
def test_probe_and_fallback_keep_the_same_identifier_quoting(monkeypatch, table):
    received = []

    def probe(connection, identifier, **kwargs):
        received.append(identifier)
        message = "SELECT denied"
        raise PermissionError(message)

    def metadata(connection, identifier, **kwargs):
        received.append(identifier)
        return {"fresh": "INTEGER"}

    install(
        monkeypatch,
        lambda key: SimpleNamespace(close=lambda: None),
        probe,
        metadata,
        backend="trino",
    )
    assert column_names.table_column_names("trino", table) == ("fresh",)
    assert received == [table, table]


@pytest.mark.parametrize("blocked", ["connect", "probe"])
def test_deadline_starts_fallback_while_original_driver_is_still_blocked(monkeypatch, blocked):
    entered, release, closed, cancelled = Event(), Event(), Event(), Event()
    connections = []
    probe_calls = []
    first = SimpleNamespace(close=closed.set, cancel=cancelled.set)
    second = SimpleNamespace(close=lambda: None)

    def connect(key):
        connections.append(key)
        if len(connections) == 1:
            if blocked == "connect":
                entered.set()
                assert release.wait(2)
            return first
        return second

    def probe(*args, **kwargs):
        probe_calls.append(True)
        entered.set()
        assert release.wait(2)
        return ("late",)

    install(monkeypatch, connect, probe, lambda *args, **kwargs: {"fresh": "INTEGER"})
    with ThreadPoolExecutor(max_workers=1) as executor:
        future = executor.submit(column_names.table_column_names, "gp", "public.orders")
        try:
            assert entered.wait(1)
            assert future.result(timeout=1) == ("fresh",)
            assert len(connections) == 2
            if blocked == "probe":
                assert cancelled.wait(1)
                assert closed.wait(1)
            else:
                assert probe_calls == []
        finally:
            release.set()
        assert closed.wait(1)


def test_blocked_cancellation_and_close_cannot_hold_up_fallback(monkeypatch):
    probing, release, cancelling, closing = Event(), Event(), Event(), Event()
    cleanup_release = Event()
    clients = []

    def cancel():
        cancelling.set()
        assert cleanup_release.wait(2)

    def close():
        closing.set()
        assert cleanup_release.wait(2)

    def connect(key):
        client = (
            SimpleNamespace(cancel=cancel, close=close)
            if not clients
            else SimpleNamespace(close=lambda: None)
        )
        clients.append(client)
        return client

    def probe(*args, **kwargs):
        probing.set()
        assert release.wait(2)
        return ("late",)

    install(monkeypatch, connect, probe, lambda *args, **kwargs: {"fresh": "INTEGER"})
    with ThreadPoolExecutor(max_workers=1) as executor:
        future = executor.submit(column_names.table_column_names, "gp", "public.orders")
        try:
            assert probing.wait(1)
            assert future.result(timeout=1) == ("fresh",)
            assert cancelling.wait(1)
            assert closing.wait(1)
        finally:
            release.set()
            cleanup_release.set()


def test_failed_alias_cancellation_does_not_prevent_fallback(monkeypatch):
    release, attempted = Event(), Event()

    def cancel(scope):
        attempted.set()
        message = "cancellation unavailable"
        raise PermissionError(message)

    def probe(*args, **kwargs):
        assert release.wait(2)
        return ("late",)

    monkeypatch.setattr(column_probe, "cancel_scope_queries", cancel)
    install(
        monkeypatch,
        lambda key: SimpleNamespace(close=lambda: None),
        probe,
        lambda *args, **kwargs: {"fresh": "INTEGER"},
    )
    try:
        assert column_names.table_column_names("gp", "public.orders") == ("fresh",)
        assert attempted.wait(1)
    finally:
        release.set()


def test_cleanup_interruption_is_returned_through_the_caller(monkeypatch):
    interruption = KeyboardInterrupt()

    def close():
        raise interruption

    install(
        monkeypatch,
        lambda key: SimpleNamespace(close=close),
        lambda *args, **kwargs: ("id",),
        lambda *args, **kwargs: pytest.fail("interruption started fallback"),
    )
    with pytest.raises(KeyboardInterrupt) as caught:
        column_names.table_column_names("gp", "public.orders")
    assert caught.value is interruption


def test_parent_cancellation_does_not_start_metadata_fallback(monkeypatch):
    entered, release, closed = Event(), Event(), Event()
    parent = SqlCancellationScope()

    def probe(*args, **kwargs):
        entered.set()
        assert release.wait(2)
        return ("late",)

    install(
        monkeypatch,
        lambda key: SimpleNamespace(close=closed.set, cancel=lambda: None),
        probe,
        lambda *args, **kwargs: pytest.fail("cancelled request started fallback"),
    )
    monkeypatch.setattr(column_names, "_PROBE_TIMEOUT_SECONDS", 5.0)

    def read():
        with activate_cancellation_scope(parent):
            return column_names.table_column_names("gp", "public.orders")

    with ThreadPoolExecutor(max_workers=1) as executor:
        future = executor.submit(read)
        try:
            assert entered.wait(1)
            parent.request_cancel()
            with pytest.raises(AsyncSqlCancelled):
                future.result(timeout=1)
            assert closed.wait(1)
        finally:
            release.set()


@pytest.mark.parametrize("backend", ["gp", "trino", "ch"])
def test_invalid_table_never_opens_probe_or_fallback(monkeypatch, backend):
    install(
        monkeypatch,
        lambda key: pytest.fail("invalid identifier opened a connection"),
        lambda *args, **kwargs: pytest.fail("invalid identifier started probe"),
        lambda *args, **kwargs: pytest.fail("invalid identifier started fallback"),
        backend=backend,
    )
    with pytest.raises(ValueError, match="Invalid table name"):
        column_names.table_column_names(backend, "UNNEST(ARRAY[1])")


def test_cancellation_while_worker_is_queued_prevents_connection_open():
    scope = SqlCancellationScope()
    scope.request_cancel()
    probe = column_probe.ColumnProbe(
        scope,
        lambda: pytest.fail("cancelled worker opened a connection"),
        lambda connection: pytest.fail("cancelled worker queried columns"),
    )
    with pytest.raises(AsyncSqlCancelled):
        probe.wait(1)


@pytest.mark.parametrize("late", [False, True])
def test_probe_partial_state_cannot_contaminate_successful_fallback(monkeypatch, late):
    release, marked = Event(), Event()

    def probe(*args, **kwargs):
        if late:
            assert release.wait(2)
        state = current_backend_operation()
        assert state is not None
        state.observed_partial = True
        marked.set()
        return ("incomplete",)

    install(
        monkeypatch,
        lambda key: SimpleNamespace(close=lambda: None, cancel=lambda: None),
        probe,
        lambda *args, **kwargs: {"fresh": "INTEGER"},
    )
    with backend_operation() as outer:
        try:
            assert column_names.table_column_names("gp", "public.orders") == ("fresh",)
            assert not outer.partial
        finally:
            release.set()
        assert marked.wait(1)
        assert not outer.partial
