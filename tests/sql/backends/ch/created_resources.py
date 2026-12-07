"""Owned cleanup uses submitted UUIDs and the actual CREATE execution scope."""

from __future__ import annotations

from dataclasses import replace
from uuid import uuid4

import pytest
from analytics_toolkit.sql.backends import get_backend_adapter
from analytics_toolkit.sql.backends.ch.created_resources import (
    CreatedIdentity,
    SubmittedGeneration,
    capture_created_resource,
    drop_created_resource,
    prepare_coordinator_mirror,
    prepare_created_table,
    report_host_created,
    require_created_resource,
)
from analytics_toolkit.sql.backends.ch.reconfigure_ddl import parse_create_table
from analytics_toolkit.sql.connection.config import get_connection_config
from analytics_toolkit.sql.ddl.creation_resources import (
    CreatedResourceChangedError,
    CreatedTableResource,
)
from analytics_toolkit.sql.ddl.ownership import execute_owned_create_sqls
from analytics_toolkit.sql.execution.backend_options import backend_operation
from sqlglot import exp

from tests.sql._support.ch_lifecycle import install_lifecycle


@pytest.fixture
def owned_environment(monkeypatch, write_sql_connections, driver):
    with backend_operation() as operation:
        yield install_lifecycle(monkeypatch, write_sql_connections, driver=driver), operation


def _drop_twice(adapter, connection, receipt, state, original):
    drop_created_resource(adapter, connection, receipt)
    assert state.snapshot() == original
    commands = list(state.commands)
    drop_created_resource(adapter, connection, receipt)
    assert state.commands == commands
    assert state.snapshot() == original


@pytest.mark.parametrize("driver", ["http", "native"])
@pytest.mark.parametrize(
    "cleanup_scope",
    [(None, False), (None, True), ("storage", False), ("storage", True)],
    ids=["local-complete", "local-partial", "remote-complete", "remote-partial"],
)
@pytest.mark.parametrize("recreated", [False, True], ids=["owned", "new-generation"])
def test_submitted_create_generation_controls_exact_scoped_cleanup(
    owned_environment, cleanup_scope, recreated
):
    scope, partial = cleanup_scope
    state, operation = owned_environment
    adapter = get_backend_adapter("ch")
    target = "analytics.owned_stage"
    host = state.remote if scope else state.coordinator
    foreign_host = state.coordinator if scope else state.remote
    definition = parse_create_table(f"CREATE TABLE {target} (id UInt64) ENGINE=Memory", target)
    state._create(foreign_host, definition, [(value,) for value in range(100)])
    original = state.snapshot()
    state.created.clear()
    resource_names = []
    receipts = []
    connection = state.open(get_connection_config("ch"))
    try:
        cluster = " ON CLUSTER storage" if scope else ""
        execute_owned_create_sqls(
            adapter,
            connection,
            [f"CREATE TABLE {target}{cluster} (id UInt64) ENGINE=Memory"],
            resource_names.append,
            on_scoped_resource_created=receipts.append,
            connection_key="ch",
        )

        assert len(resource_names) == len(receipts) == 1
        receipt = receipts[0]
        assert receipt.scope.kind == ("cluster" if scope else "local")
        assert receipt.scope.cluster == scope
        assert isinstance(receipt.certificate, CreatedIdentity)
        created = state.host_tables[host][target]
        assert created.uuid == receipt.certificate.uuid
        assert created.uuid != state.host_tables[foreign_host][target].uuid
        if scope:
            assert any(
                f"UUID '{created.uuid}' ON CLUSTER" in statement for statement in state.commands
            )
        state.insert_rows(host, target, [(9,)])
        assert operation.resources.get(("ch_owned", "ch", ("analytics", "owned_stage")))
        operation.observed_partial = partial
        if recreated:
            state.host_tables[host].pop(target)
            state._create(host, definition, [(777,)])
            replacement = state.snapshot()
            commands = list(state.commands)

            with pytest.raises(CreatedResourceChangedError, match=r"changed|[Rr]etain"):
                drop_created_resource(adapter, connection, receipt)

            assert state.snapshot() == replacement
            assert state.commands == commands
        else:
            _drop_twice(adapter, connection, receipt, state, original)
        assert operation.partial is partial
    finally:
        connection.close()

    assert state.opened
    assert all(raw.close_calls == 1 for raw in state.opened)


@pytest.mark.parametrize("driver", ["http", "native"])
@pytest.mark.parametrize("changed", ["absent", "recreated"])
def test_post_ack_capture_retains_resource_when_submitted_generation_is_not_present(
    owned_environment, changed
):
    state, _operation = owned_environment
    target = "analytics.capture_stage"
    connection = state.open(get_connection_config("ch"))
    try:
        sql, requested = prepare_created_table(
            connection,
            f"CREATE TABLE {target} (id UInt64) ENGINE=Memory",
            CreatedTableResource(target, "ch", connection_key="ch"),
        )
        assert isinstance(requested.certificate, SubmittedGeneration)
        if changed == "recreated":
            definition = parse_create_table(
                f"CREATE TABLE {target} (id UInt64) ENGINE=Memory", target
            )
            state._create(state.coordinator, definition, [(777,)])
        before = state.snapshot()
        commands = list(state.commands)

        captured = capture_created_resource(connection, requested)

        assert captured.certificate is None
        assert captured.name == target
        assert str(requested.certificate.uuid) in sql
        with pytest.raises(CreatedResourceChangedError, match=r"[Rr]etain"):
            drop_created_resource(get_backend_adapter("ch"), connection, captured)
        assert state.snapshot() == before
        assert state.commands == commands
    finally:
        connection.close()
    assert all(raw.close_calls == 1 for raw in state.opened)


@pytest.mark.parametrize("driver", ["http", "native"])
def test_created_resource_validation_preserves_explicit_retention_error(
    owned_environment, monkeypatch
):
    state, _operation = owned_environment
    connection = state.open(get_connection_config("ch"))
    receipts = []
    try:
        execute_owned_create_sqls(
            get_backend_adapter("ch"),
            connection,
            ["CREATE TABLE analytics.validation_stage (id UInt64) ENGINE=Memory"],
            lambda _name: None,
            on_scoped_resource_created=receipts.append,
            connection_key="ch",
        )
        before = state.snapshot()
        commands = list(state.commands)
        failure = CreatedResourceChangedError("Retain the exact original receipt")

        def reject(*_args, **_kwargs):
            raise failure

        monkeypatch.setattr(
            "analytics_toolkit.sql.backends.ch.drop_layout.require_drop_resource", reject
        )
        with pytest.raises(CreatedResourceChangedError) as caught:
            require_created_resource(connection, receipts[0])
        assert caught.value is failure
        assert state.snapshot() == before
        assert state.commands == commands
    finally:
        connection.close()
    assert all(raw.close_calls == 1 for raw in state.opened)


@pytest.mark.parametrize(
    "statement",
    [
        "SELECT 1",
        "CREATE VIEW analytics.stage AS SELECT 1",
        "CREATE TABLE IF NOT EXISTS analytics.stage (id UInt64) ENGINE=Memory",
        "CREATE OR REPLACE TABLE analytics.stage (id UInt64) ENGINE=Memory",
    ],
)
def test_conditional_or_non_table_statements_cannot_gain_owned_generation(statement):
    resource = CreatedTableResource("analytics.stage", "ch")

    prepared, receipt = prepare_created_table(object(), statement, resource)

    assert prepared == statement
    assert receipt is resource


def test_unverifiable_mirror_identity_is_rejected_before_query(monkeypatch):
    unsupported = exp.Create(this=exp.Var(this="dynamic_target"), kind="TABLE", exists=True)
    monkeypatch.setattr(
        "analytics_toolkit.sql.backends.ch.created_resources.parse_one",
        lambda *_args, **_kwargs: unsupported,
    )
    with pytest.raises(CreatedResourceChangedError, match="exact table identity"):
        prepare_coordinator_mirror(object(), "CREATE TABLE IF NOT EXISTS dynamic_target")


@pytest.mark.parametrize("unsupported", ["target", "cluster"])
def test_unsupported_create_ast_cannot_seed_generation_or_keep_old_certificate(
    monkeypatch, unsupported
):
    resource = CreatedTableResource(
        "analytics.stage", "ch", certificate=SubmittedGeneration(uuid4())
    )
    create = exp.Create(this=exp.Var(this="dynamic_target"), kind="TABLE")
    if unsupported == "cluster":
        create.set("this", exp.to_table("analytics.stage"))
        create.set(
            "properties",
            exp.Properties(expressions=[exp.OnCluster(this=exp.column("dynamic_cluster"))]),
        )
    monkeypatch.setattr(
        "analytics_toolkit.sql.backends.ch.created_resources.parse_one",
        lambda *_args, **_kwargs: create,
    )

    prepared, receipt = prepare_created_table(object(), "CREATE unsupported", resource)

    assert prepared == "CREATE unsupported"
    assert receipt == (
        replace(resource, certificate=None) if unsupported == "cluster" else resource
    )
    if unsupported == "target":
        assert (
            report_host_created(object(), "CREATE unsupported", object(), connection_key="ch")
            is False
        )
