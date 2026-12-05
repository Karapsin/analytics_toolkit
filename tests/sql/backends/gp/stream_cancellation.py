"""Driver cancellation covers named FETCH commands that carry no SQL label."""

from __future__ import annotations

from threading import Event, Thread, current_thread

import pytest
from analytics_toolkit.sql.backends.gp.source_stream import open_source_cursor
from analytics_toolkit.sql.execution.cancellation import (
    AsyncSqlCancelled,
    SqlCancellationScope,
    activate_cancellation_scope,
    cancel_scope_queries,
)

from tests.sql._support.gp_stream_cursor import Connection


def test_named_stream_cancellation_runs_off_caller_and_unregisters_parent():
    parent = SqlCancellationScope()
    child = SqlCancellationScope(parent)
    started = Event()
    release = Event()
    caller = current_thread()
    calls = []
    connection = Connection()

    def cancel():
        calls.append(current_thread())
        started.set()
        assert release.wait(5)

    connection.cancel = cancel
    with activate_cancellation_scope(child):
        stream = open_source_cursor(connection, "select id from source", exact=False)
    queued_callback = parent.cancel_callbacks[0]
    child.request_cancel()
    # request_cancel must never invoke a potentially blocking driver API.
    assert calls == []
    worker = Thread(target=lambda: cancel_scope_queries(parent, timeout=5))
    worker.start()
    try:
        assert started.wait(5)
        assert calls != [caller]
        parent.request_cancel()
    finally:
        release.set()
        worker.join(5)
        stream.close()
    assert not worker.is_alive()
    assert parent.cancel_callbacks == child.cancel_callbacks == ()
    queued_callback()
    assert len(calls) == 1


def test_already_cancelled_scope_leaves_no_driver_callback_or_source_cursor():
    scope = SqlCancellationScope()
    scope.request_cancel()
    connection = Connection()
    connection.cancel = lambda: pytest.fail("unexpected driver cancellation")
    with activate_cancellation_scope(scope), pytest.raises(AsyncSqlCancelled):
        open_source_cursor(connection, "select id from source", exact=False)
    assert connection.cursors == []
    assert scope.cancel_callbacks == ()


def test_driver_cancel_failure_is_reported_without_masking_interruption(capsys):
    scope = SqlCancellationScope()

    def fail():
        message = "driver cancellation failed"
        raise RuntimeError(message)

    scope.register_cancel_callback(fail)
    try:
        cancel_scope_queries(scope, timeout=5)
    finally:
        scope.unregister_cancel_callback(fail)
    output = capsys.readouterr().out
    assert "driver cancellation failed" in output
    assert "driver connection" in output
    assert scope.cancel_callbacks == ()


@pytest.mark.parametrize("autocommit", [False, True])
def test_cancelled_idle_stream_never_starts_another_fetch(autocommit):
    scope = SqlCancellationScope()
    connection = Connection(autocommit=autocommit)
    with activate_cancellation_scope(scope):
        stream = open_source_cursor(connection, "select id from source", exact=False)
    scope.request_cancel()
    try:
        with pytest.raises(AsyncSqlCancelled):
            stream.fetchmany(1)
        assert connection.cursors[0].fetches == [0]
    finally:
        stream.close()
    assert connection.commits == 0
    assert connection.rollbacks == int(autocommit)
    assert connection.autocommit is autocommit
