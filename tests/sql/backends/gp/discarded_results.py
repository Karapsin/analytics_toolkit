"""Discarded SELECTs consume bounded pages without rewriting statement batches."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from analytics_toolkit.sql.backends.gp import discarded_results


@pytest.mark.parametrize(
    "statement",
    [
        "insert into target values (1)",
        "select 1; select 2",
        "with changed as (delete from target returning id) select id from changed",
        "select 1 into target",
    ],
)
def test_mutations_and_batches_preserve_native_command_submission(monkeypatch, statement):
    calls = []
    cursor = SimpleNamespace(execute=calls.append)
    monkeypatch.setattr(
        discarded_results,
        "open_source_cursor",
        lambda *a, **k: pytest.fail("command unexpectedly became a named SELECT"),
    )
    assert discarded_results.execute_and_discard(object(), cursor, statement) is None
    assert calls == [statement]


@pytest.mark.parametrize(
    "statement",
    [
        "select id from source",
        "((select id from source union select id from other_source))",
        "table public.events",
    ],
)
def test_discarded_select_retains_total_row_count_and_closes_cursor(monkeypatch, statement):
    pages = iter([[(1,), (2,)], [(3,)], []])
    sizes = []
    closed = []

    def fetch(size):
        sizes.append(size)
        return next(pages)

    stream = SimpleNamespace(fetchmany=fetch, close=lambda: closed.append(True))
    monkeypatch.setattr(discarded_results, "open_source_cursor", lambda *a, **k: stream)
    cursor = SimpleNamespace(execute=lambda *a: pytest.fail("eager execution"))
    assert discarded_results.execute_and_discard(object(), cursor, statement) == 3
    assert sizes == [10_000, 10_000, 10_000]
    assert closed == [True]


def test_discard_failure_closes_the_named_cursor(monkeypatch):
    closed = []

    def fetch(size):
        message = "read interrupted"
        raise RuntimeError(message)

    stream = SimpleNamespace(fetchmany=fetch, close=lambda: closed.append(True))
    monkeypatch.setattr(discarded_results, "open_source_cursor", lambda *a, **k: stream)
    with pytest.raises(RuntimeError, match="read interrupted"):
        discarded_results.execute_and_discard(object(), object(), "select id from source")
    assert closed == [True]
