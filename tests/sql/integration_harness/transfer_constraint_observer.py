"""The constraint observer sees transactional publication without changing it."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from analytics_toolkit.sql.backends import get_backend_adapter, safe_replace

from tests.sql.integration.core.audit_transfer_constraints import _observe_transfer


def _recording_connection(submitted: list[str]) -> SimpleNamespace:
    cursor = SimpleNamespace(execute=submitted.append, close=lambda: None)
    return SimpleNamespace(cursor=lambda: cursor, commit=lambda: None, rollback=lambda: None)


@pytest.mark.parametrize("fail_on", [None, 0, 1])
def test_gp_constraint_observer_records_actual_transactional_cutover_and_cleanup(
    monkeypatch: pytest.MonkeyPatch, fail_on: int | None
) -> None:
    submitted: list[str] = []
    events: list[str] = []
    failure = RuntimeError("cutover statement rejected")

    def execute(statement: str) -> None:
        submitted.append(statement)
        if len(submitted) - 1 == fail_on:
            raise failure

    cursor = SimpleNamespace(execute=execute, close=lambda: events.append("close"))
    connection = SimpleNamespace(
        cursor=lambda: cursor,
        rollback=lambda: events.append("rollback"),
        commit=lambda: events.append("commit"),
    )
    adapter = get_backend_adapter("gp")
    original_scope = safe_replace.cursor_scope
    request = SimpleNamespace(
        connection=connection, target_table="public.live_target", query_label=None
    )

    with _observe_transfer(
        monkeypatch, "gp", "integration.live_source", request.target_table
    ) as observed:
        if fail_on is None:
            safe_replace._transactional_cutover(
                adapter, request, "public.replacement", "public.backup"
            )
        else:
            with pytest.raises(RuntimeError, match="cutover statement rejected") as caught:
                safe_replace._transactional_cutover(
                    adapter, request, "public.replacement", "public.backup"
                )
            assert caught.value is failure

        assert observed.live_mutations == [submitted[0]]
        assert submitted[0] == 'ALTER TABLE public.live_target RENAME TO "backup"'
        if fail_on is None:
            assert submitted[1] == 'ALTER TABLE public.replacement RENAME TO "live_target"'
            assert "DROP TABLE" in submitted[2]
            assert events == ["close", "commit"]
        else:
            assert len(submitted) == fail_on + 1
            assert events == ["rollback", "close"]

    assert safe_replace.cursor_scope is original_scope


def test_gp_constraint_observer_does_not_count_validation_or_stage_writes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    adapter = get_backend_adapter("gp")
    submitted: list[str] = []
    connection = _recording_connection(submitted)
    statements = [
        "SELECT COUNT(*) FROM public.live_target",
        "CREATE TABLE public.replacement (id BIGINT)",
        "INSERT INTO public.replacement SELECT * FROM public.stage",
    ]

    with _observe_transfer(
        monkeypatch, "gp", "integration.live_source", "public.live_target"
    ) as observed:
        for statement in statements:
            adapter.execute_command(connection, statement)
        assert observed.live_mutations == []

    assert submitted == statements


@pytest.mark.parametrize(
    ("backend", "target", "expected"),
    [
        ("gp", 'public."live_target"', 'TRUNCATE TABLE public."live_target"'),
        ("trino", 'iceberg.public."live_target"', 'DELETE FROM iceberg.public."live_target"'),
    ],
)
def test_constraint_observer_records_native_clear_with_query_label(
    monkeypatch: pytest.MonkeyPatch, backend: str, target: str, expected: str
) -> None:
    adapter = get_backend_adapter(backend)
    submitted: list[str] = []
    connection = _recording_connection(submitted)

    with _observe_transfer(monkeypatch, backend, "integration.live_source", target) as observed:
        adapter.clear_table(connection, target, query_label="fixture:empty-clear")
        adapter.clear_table(connection, "public.staged_target", query_label="fixture:stage-clear")
        assert observed.live_mutations == [submitted[0]]

    assert submitted[0].endswith(expected)
    assert "query_label=fixture:empty-clear" in submitted[0]
