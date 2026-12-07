"""Script orchestration preserves skip results and primary failures during cleanup."""

from __future__ import annotations

from dataclasses import replace
from types import SimpleNamespace

import pytest
from analytics_toolkit.sql.connection.errors import InvalidSqlInputError
from analytics_toolkit.sql.dml.table import source_script
from analytics_toolkit.sql.dml.table.models import CreateTableFromSqlOptions
from analytics_toolkit.sql.execution.plans import SqlOperationMetadata, SqlOperationResult

from tests.sql._support.create_from_sql import create_module


def script_options():
    return CreateTableFromSqlOptions(
        "gp",
        "gp",
        "gp",
        "gp",
        "sandbox.target",
        "SELECT id FROM prepared",
        setup_sqls=(
            "SET application_name = 'script'",
            "CREATE TEMP TABLE prepared AS SELECT 1 AS id",
        ),
        if_not_exists=True,
    )


@pytest.mark.parametrize("metadata_result", [False, True])
def test_target_skip_after_setup_closes_source_without_delegating_or_materializing(
    monkeypatch, metadata_result
):
    options = script_options()
    connection = object()
    events = []
    result = (
        SqlOperationResult(rows=None, metadata=SqlOperationMetadata()) if metadata_result else 0
    )
    adapter = SimpleNamespace(
        prepare_sql=lambda _config, sql: sql,
        rollback_quietly=lambda _: pytest.fail("successful skip rolled back"),
    )
    monkeypatch.setattr(source_script, "cached_query_target", lambda current: current)
    monkeypatch.setattr(source_script, "bind_script_query_target", lambda current, _: current)
    monkeypatch.setattr(source_script, "get_backend_adapter", lambda _: adapter)
    monkeypatch.setattr(source_script, "get_connection_config", lambda _: object())
    monkeypatch.setattr(
        source_script,
        "execute_source_setup",
        lambda a, c, statements: events.append(("setup", tuple(statements))),
    )
    monkeypatch.setattr(create_module, "get_sql_connection", lambda _: connection)
    monkeypatch.setattr(
        create_module, "skip_existing_query_target", lambda *a, **k: events.append("skip") or result
    )
    monkeypatch.setattr(
        create_module,
        "_execute_generic_create_table_from_sql_attempt",
        lambda **k: pytest.fail("delegated skipped target"),
    )
    monkeypatch.setattr(
        create_module, "_close_connection_quietly", lambda c, **k: events.append(("close", c))
    )
    monkeypatch.setattr(
        source_script, "_allocate_stage", lambda *a: pytest.fail("materialized skipped source")
    )

    assert source_script.execute_script_attempt(options, object(), 2) is result
    assert events == [("setup", options.setup_sqls), "skip", ("close", connection)]
    assert "script_source_stage" in options.input_resolution
    assert options.input_resolution["script_source_stage"] is None
    if metadata_result:
        assert result.metadata.statement_count == 2
        assert result.metadata.retry_attempts == 2
        assert result.metadata.source_stage_count == 0


@pytest.mark.parametrize("primary", ["interrupt", "failure", "none"])
def test_script_cleanup_failure_preserves_primary_error_and_retained_stage(monkeypatch, primary):
    options = script_options()
    cleanup = OSError("cleanup failed")
    failure = (
        KeyboardInterrupt()
        if primary == "interrupt"
        else RuntimeError("source failed")
        if primary == "failure"
        else None
    )
    calls = []

    def fail(*args):
        calls.append(args)
        raise cleanup

    monkeypatch.setattr(source_script, "_cleanup_stage", fail)
    if primary == "interrupt":
        with pytest.raises(KeyboardInterrupt) as caught:
            source_script._finish_source_attempt(
                options, None, failure, ("scratch.source", True), 3
            )
        assert caught.value is failure
        assert caught.value.__cause__ is cleanup
    else:
        result = source_script._finish_source_attempt(
            options, None, failure, ("scratch.source", True), 3
        )
        assert isinstance(result, create_module._UnsafeAttemptFailure)
        assert result.error is (failure or cleanup)
        assert result.error.analytics_toolkit_sql_retained_source_stage == "scratch.source"
        if failure is not None:
            assert result.error.analytics_toolkit_sql_cleanup_error == str(cleanup)
    assert calls == [(options, "scratch.source", 3)]


@pytest.mark.parametrize("supports_identity", [False, True])
def test_source_cleanup_missing_generation_never_deletes_by_name_when_identity_is_required(
    monkeypatch, supports_identity
):
    options = script_options()
    connection = object()
    events = []
    monkeypatch.setattr(create_module, "get_sql_connection", lambda _: connection)
    monkeypatch.setattr(
        create_module, "_close_connection_quietly", lambda c, **k: events.append(("close", c))
    )
    monkeypatch.setattr(source_script, "get_backend_adapter", lambda _: object())
    monkeypatch.setattr(
        source_script, "supports_stage_resource_identity", lambda _: supports_identity
    )
    monkeypatch.setattr(
        source_script, "cleanup_stage_table", lambda *a, **k: events.append(("drop", a[2]))
    )
    if supports_identity:
        with pytest.raises(InvalidSqlInputError, match="no verified generation"):
            source_script._cleanup_stage(options, "scratch.source", 1)
    else:
        source_script._cleanup_stage(options, "scratch.source", 1)
    assert events == ([] if supports_identity else [("drop", "scratch.source")]) + [
        ("close", connection)
    ]


@pytest.mark.parametrize("supports_identity", [False, True])
def test_script_materialization_without_acknowledged_generation_cannot_certify_a_scoped_stage(
    monkeypatch, supports_identity
):
    options = script_options()
    commands, snapshots = [], []
    monkeypatch.setattr(source_script, "get_backend_adapter", lambda _: object())
    monkeypatch.setattr(
        source_script, "source_materialization_sqls", lambda *a, **k: ("CREATE SOURCE", None)
    )
    monkeypatch.setattr(source_script, "configuration_digest", lambda _: "configuration")
    monkeypatch.setattr(
        source_script, "execute_transfer_materialization", lambda *a: commands.append(a[-1])
    )
    monkeypatch.setattr(
        source_script, "supports_stage_resource_identity", lambda _: supports_identity
    )
    monkeypatch.setattr(source_script, "_remember_source_snapshot", lambda *a: snapshots.append(a))
    connection = object()
    if supports_identity:
        with pytest.raises(InvalidSqlInputError, match="no verified generation"):
            source_script._materialize_source(options, connection, "scratch.source", "SELECT id")
        assert snapshots == []
    else:
        source_script._materialize_source(options, connection, "scratch.source", "SELECT id")
        assert snapshots == [(options, connection, "scratch.source", None)]
    assert commands == ["CREATE SOURCE"]


def test_cross_connection_script_does_not_borrow_target_checkpoint_stage():
    options = replace(script_options(), target_key="other")
    options.input_resolution["prepared_query_input"] = SimpleNamespace(
        options=SimpleNamespace(
            input_resolution={
                "native_checkpoint": SimpleNamespace(
                    state=SimpleNamespace(owned_stage_resources=[("target.stage", "target.stage")])
                )
            }
        )
    )
    assert source_script._native_script_stage(options, None) is None
    assert source_script._native_script_stage(options, "source.stage") == "source.stage"


def test_repeated_unacknowledged_source_failure_does_not_duplicate_recovery_candidates(monkeypatch):
    options = script_options()
    options.input_resolution["unacknowledged_source_stages"] = ["scratch.source"]
    failure = RuntimeError("unacknowledged source stage")
    monkeypatch.setattr(
        source_script, "_cleanup_stage", lambda *_: pytest.fail("deleted unowned source")
    )
    with pytest.raises(RuntimeError) as caught:
        source_script._finish_source_attempt(options, None, failure, ("scratch.source", False), 2)
    assert caught.value is failure
    assert failure.analytics_toolkit_sql_unacknowledged_source_stage == "scratch.source"
    assert options.input_resolution["unacknowledged_source_stages"] == ["scratch.source"]
