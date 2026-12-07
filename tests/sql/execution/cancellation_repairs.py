"""Driver cleanup cannot starve alias cancellation or replace the primary error."""

from __future__ import annotations

from contextvars import ContextVar
from functools import partial
from threading import Event, Lock

import pytest
from analytics_toolkit.sql.execution import cancellation, retry_cleanup


def test_blocked_driver_callbacks_do_not_starve_alias_cancellation(monkeypatch):
    scope = cancellation.SqlCancellationScope()
    scope.register_alias("warehouse")
    release = Event()
    drivers_started = Event()
    lock = Lock()
    count = 0

    def callback():
        nonlocal count
        with lock:
            count += 1
            if count == 32:
                drivers_started.set()
        assert release.wait(5)

    callbacks = [partial(callback) for _ in range(33)]
    for item in callbacks:
        scope.register_cancel_callback(item)

    def cancel_alias(alias, _marker, _deadline):
        assert drivers_started.wait(5)
        release.set()
        return alias, (), None

    monkeypatch.setattr(cancellation, "_cancel_alias_until_clear", cancel_alias)
    try:
        cancellation.cancel_scope_queries(scope, timeout=5)
    finally:
        release.set()
    assert count == 33


def test_broken_cleanup_warning_sink_preserves_primary_operation_failure(monkeypatch):
    primary = RuntimeError("source fetch failed")

    def broken_cleanup():
        message = "cursor close failed"
        raise OSError(message)

    def broken_log(*_args, **_kwargs):
        message = "stderr closed"
        raise OSError(message)

    monkeypatch.setattr(retry_cleanup, "time_print", broken_log)

    def fail():
        try:
            raise primary
        finally:
            retry_cleanup.cleanup_preserving_error(broken_cleanup, error=primary, phase="close")

    with pytest.raises(RuntimeError, match="source fetch failed") as caught:
        fail()
    assert caught.value is primary


def test_cancellation_workers_inherit_independent_private_contexts(monkeypatch):
    private = ContextVar("test_private_cancel", default=None)
    seen = []
    scope = cancellation.SqlCancellationScope()

    def worker(name):
        seen.append((name, private.get()))

    def alias(name, _marker, _deadline):
        worker(name)
        return name, (), None

    for index in range(2):
        scope.register_cancel_callback(partial(worker, f"driver-{index}"))
        scope.register_alias(f"alias-{index}")
    monkeypatch.setattr(cancellation, "_cancel_alias_until_clear", alias)
    token = private.set("metadata warning sink")
    try:
        cancellation.cancel_scope_queries(scope, timeout=5)
    finally:
        private.reset(token)
    assert sorted(seen) == [
        (name, "metadata warning sink") for name in ("alias-0", "alias-1", "driver-0", "driver-1")
    ]
