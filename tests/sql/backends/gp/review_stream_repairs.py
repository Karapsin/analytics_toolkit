"""Named cursor protocol restrictions, cancellation races and journal lifetimes."""

from __future__ import annotations

from contextlib import contextmanager
from threading import Event, Thread
from types import SimpleNamespace

import pytest
from analytics_toolkit.sql.backends import get_backend_adapter
from analytics_toolkit.sql.backends.gp.discarded_results import execute_and_discard
from analytics_toolkit.sql.backends.gp.source_stream import open_source_cursor
from analytics_toolkit.sql.backends.source_codecs import exact_source_connection
from analytics_toolkit.sql.backends.source_script import execute_source_setup
from analytics_toolkit.sql.execution.cancellation import (
    SqlCancellationScope,
    activate_cancellation_scope,
)
from analytics_toolkit.sql.execution.observation import observe_sql, observed_connection
from psycopg2 import extensions

from tests.sql._support.gp_stream_cursor import Connection


def test_explicit_begin_requires_holdable_cursor_without_changing_caller_transaction():
    connection = Connection(autocommit=True)
    connection.get_transaction_status = lambda: 2
    stream = open_source_cursor(connection, "select id", exact=False)
    assert connection.cursors[0].withhold is True
    assert stream.fetchmany(10) == [(1,), (2,)]
    assert stream.fetchmany(10) == []
    stream.close()
    assert connection.autocommit is True
    assert connection.commits == connection.rollbacks == 0


def test_exact_connection_named_stream_keeps_one_executed_data_query():
    connection = Connection(autocommit=True)
    wrapped = exact_source_connection("gp", connection, source_columns=[])
    seen = []

    def execute(_backend, _connection, cursor, query, **_kwargs):
        seen.append(cursor)
        cursor.execute(query)
        return cursor

    stream = open_source_cursor(
        wrapped, "select id", exact=True, source_description=[("id", 23)], execute_query=execute
    )
    assert seen == [connection.cursors[0]]
    assert connection.cursors[0].executions == ["select id"]
    assert connection.autocommit is False
    stream.close()
    assert connection.autocommit is True


def test_cancel_retries_after_idle_cancel_until_racing_fetch_is_interrupted():
    scope = SqlCancellationScope()
    connection = Connection()
    entered = Event()
    proceed = Event()
    executing = Event()
    interrupted = Event()
    first_cancel = Event()
    calls = []

    def cancel():
        calls.append(executing.is_set())
        first_cancel.set()
        if executing.is_set():
            interrupted.set()

    connection.cancel = cancel
    with activate_cancellation_scope(scope):
        stream = open_source_cursor(connection, "select id", exact=False)
    assert stream.fetchmany(1) == [(1,)]

    def fetch(_size):
        entered.set()
        assert proceed.wait(3)
        executing.set()
        assert interrupted.wait(3)
        message = "query cancelled"
        raise RuntimeError(message)

    connection.cursors[0].fetchmany = fetch
    failures = []

    def reader():
        try:
            stream.fetchmany(1)
        except RuntimeError as error:
            failures.append(str(error))

    worker = Thread(target=reader)
    worker.start()
    assert entered.wait(3)
    scope.request_cancel()
    cancel_worker = Thread(target=scope.cancel_callbacks[0])
    cancel_worker.start()
    assert first_cancel.wait(3)
    assert calls
    assert not any(calls)
    proceed.set()
    worker.join(4)
    cancel_worker.join(4)
    stream.close()
    assert not worker.is_alive()
    assert not cancel_worker.is_alive()
    assert failures == ["query cancelled"]
    assert True in calls


def test_named_submission_stays_open_until_fetch_failure_is_recorded():
    events = []

    @contextmanager
    def submission(query):
        events.append(("start", query))
        try:
            yield
        except RuntimeError:
            events.append(("failed", query))
            raise
        else:
            events.append(("completed", query))

    connection = Connection()
    with observe_sql(SimpleNamespace(submission=submission)):
        wrapped = observed_connection(connection)
        stream = open_source_cursor(wrapped, "select id", exact=False)
        assert events == [("start", "select id")]
        assert stream.fetchmany(1) == [(1,)]

        def failure(_size):
            message = "backend fetch failure"
            raise RuntimeError(message)

        connection.cursors[0].fetchmany = failure
        with pytest.raises(RuntimeError, match="backend fetch failure"):
            stream.fetchmany(1)
        stream.close()
    assert events == [("start", "select id"), ("failed", "select id")]


def test_discarded_values_override_driver_decoders_before_first_payload_fetch(monkeypatch):
    connection = Connection()
    base_cursor = connection.cursor
    registrations = []

    def cursor(*args, **kwargs):
        result = base_cursor(*args, **kwargs)
        result.payload_decoder_disabled = False
        original = result.fetchmany

        def fetch(size):
            if size:
                assert result.payload_decoder_disabled
            return original(size)

        result.fetchmany = fetch
        return result

    connection.cursor = cursor
    ordinary = cursor()
    monkeypatch.setattr(extensions, "cursor", type(ordinary))

    def register(caster, target):
        registrations.append((caster.values, target))
        target.payload_decoder_disabled = True

    monkeypatch.setattr(extensions, "register_type", register)
    assert execute_and_discard(connection, ordinary, "SELECT unrepresentable_date") == 2
    assert registrations == [((23,), connection.cursors[1])]
    assert connection.cursors[1].fetches == [10_000, 10_000]
    assert "WHERE 1 = 0" in connection.cursors[2].executions[0]
    assert connection.cursors[2].fetches == []
    assert connection.cursors[1].closed


@pytest.mark.parametrize("single", [False, True])
def test_source_setup_streams_single_select_but_preserves_unsplit_batches(single):
    connection = Connection()
    statements = ["SELECT id"] if single else ["SELECT id", "SELECT id + 1"]
    execute_source_setup(get_backend_adapter("gp"), connection, statements)
    if single:
        assert len(connection.cursors) == 3
        assert connection.cursors[0].executions == []
        assert connection.cursors[1].executions == ["SELECT id"]
        assert connection.cursors[1].fetches == [10_000, 10_000]
        assert connection.cursors[2].fetches == []
    else:
        assert len(connection.cursors) == 1
        assert connection.cursors[0].executions == ["SELECT id;\nSELECT id + 1"]
        assert connection.cursors[0].fetches == []
    assert all(cursor.closed for cursor in connection.cursors)
    assert connection.commits == connection.rollbacks == 0
