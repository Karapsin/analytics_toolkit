"""Replay refuses unowned targets and invalid batches before any submission."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from analytics_toolkit.sql.backends import get_backend_adapter
from analytics_toolkit.sql.connection.errors import InvalidSqlInputError
from analytics_toolkit.sql.ddl.ownership import CreationOwnership
from analytics_toolkit.sql.dml.io import execute_create_replay as replay


def test_replay_without_creation_identity_fails_before_resource_or_target_access(monkeypatch):
    calls = []
    monkeypatch.setattr(
        replay.creation_resources, "require_created_resource", lambda *_args: calls.append(True)
    )
    state = replay.ExecuteCreateReplay()
    with pytest.raises(InvalidSqlInputError, match="no native creation identity"):
        replay.require_execute_create_resources(state, object(), object(), "public.target")
    assert calls == []
    assert not state.creation_complete


def test_invalid_create_batch_is_validated_completely_before_submitting_any_statement(monkeypatch):
    submitted = []
    monkeypatch.setattr(
        replay, "execute_owned_create_sqls", lambda *args, **kwargs: submitted.append(args)
    )
    state = replay.ExecuteCreateReplay()
    options = SimpleNamespace(connection_key="gp")
    with pytest.raises(InvalidSqlInputError, match="statically named CREATE TABLE"):
        replay.create_owned_execute_target(
            options,
            get_backend_adapter("gp"),
            object(),
            state,
            creation=(["CREATE TABLE public.target(id integer)", "DROP TABLE public.other"], None),
        )
    assert submitted == []
    assert not state.creation_complete


def test_multiple_plain_create_steps_are_submitted_once_in_original_order():
    calls = []
    statements = ["CREATE TABLE public.first(id integer)", "CREATE TABLE public.second(id integer)"]
    connection = object()
    options = SimpleNamespace(insert_after_create=False)
    adapter = SimpleNamespace(
        execute_commands=lambda conn, sqls: calls.append((conn, sqls)),
        execute_command=lambda *_args: pytest.fail("A multi-step create must not drop later steps"),
    )
    result = replay.execute_initial_creation(
        options, adapter, connection, replay.ExecuteCreateReplay(), (statements, None)
    )
    assert result is None
    assert calls == [(connection, statements)]


@pytest.mark.parametrize("complete", [False, True])
def test_partial_creation_failure_records_recovery_only_until_creation_is_complete(complete):
    ownership = CreationOwnership(
        resources=["public.target"],
        acknowledged_creates=["public.target"],
        pending_resource="public.target_child",
        submitted=True,
    )
    state = replay.ExecuteCreateReplay(ownership=ownership, creation_complete=complete)
    error = RuntimeError("connection lost while creating child")
    replay.protect_unfinished_execute_create(
        SimpleNamespace(table_name="public.target"), state, error
    )
    if complete:
        assert not hasattr(error, "analytics_toolkit_sql_retry_safe")
    else:
        assert error.analytics_toolkit_sql_retry_safe is False
        assert error.analytics_toolkit_sql_acknowledged_resources == ("public.target",)
        assert error.analytics_toolkit_sql_acknowledged_creates == ("public.target",)
        assert error.analytics_toolkit_sql_pending_create == "public.target_child"
