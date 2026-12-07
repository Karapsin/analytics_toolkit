"""Only acknowledged private stages carry disposable generation tokens."""

from __future__ import annotations

from dataclasses import replace
from types import SimpleNamespace

import pytest
from analytics_toolkit.sql.backends.creation_resources import execute_scoped_create
from analytics_toolkit.sql.backends.trino.created_resources import (
    drop_created_resource,
    execute_created_stage,
    require_created_resource,
)
from analytics_toolkit.sql.ddl.creation_resources import (
    CreatedResourceChangedError,
    CreatedTableResource,
    configuration_digest,
)
from sqlglot import exp, parse_one


@pytest.fixture
def generation_state():
    state = SimpleNamespace(ddl=None, submitted=[], closed=0)

    class Cursor:
        def execute(self, statement):
            assert statement.startswith("SHOW CREATE TABLE ")

        def fetchone(self):
            return (state.ddl,)

        def close(self):
            state.closed += 1

    def execute(_connection, statement):
        state.submitted.append(statement)
        if statement.startswith("CREATE"):
            state.ddl = statement

    adapter = SimpleNamespace(
        backend="trino",
        execute_command=execute,
        table_exists=lambda *_args, **_kwargs: state.ddl is not None,
        drop_table_sql=lambda name, **_kwargs: f"DROP TABLE IF EXISTS {name}",
    )
    resource = CreatedTableResource(
        "iceberg.sandbox.stage",
        "trino",
        connection_key="trino",
        configuration_digest=configuration_digest("trino"),
    )
    return state, adapter, SimpleNamespace(cursor=Cursor), resource


def test_private_stage_verification_and_cleanup_require_its_submitted_comment(generation_state):
    state, adapter, connection, resource = generation_state
    created = execute_created_stage(
        adapter, connection, "CREATE TABLE iceberg.sandbox.stage (id BIGINT)", resource
    )
    assert created.certificate in state.ddl
    require_created_resource(connection, created)
    drop_created_resource(adapter, connection, created)
    assert state.submitted[-1] == "DROP TABLE IF EXISTS iceberg.sandbox.stage"
    assert state.closed == 3


@pytest.mark.parametrize("replacement", ["no-comment", "different-comment"])
def test_same_name_replacement_is_not_replayed_or_dropped(generation_state, replacement):
    state, adapter, connection, resource = generation_state
    created = execute_created_stage(
        adapter, connection, "CREATE TABLE iceberg.sandbox.stage (id BIGINT)", resource
    )
    ddl = parse_one(state.ddl, read="trino")
    comment = ddl.find(exp.SchemaCommentProperty)
    if replacement == "no-comment":
        comment.pop()
    else:
        comment.set("this", exp.Literal.string("foreign generation"))
    state.ddl = ddl.sql(dialect="trino")
    with pytest.raises(CreatedResourceChangedError):
        require_created_resource(connection, created)
    with pytest.raises(CreatedResourceChangedError):
        drop_created_resource(adapter, connection, created)
    assert len(state.submitted) == 1


def test_ordinary_target_creation_never_gains_a_stage_comment(generation_state):
    state, adapter, connection, resource = generation_state
    execute_scoped_create(
        adapter,
        connection,
        "CREATE TABLE iceberg.sandbox.target (id BIGINT)",
        replace(resource, name="iceberg.sandbox.target"),
    )
    assert state.submitted == ["CREATE TABLE iceberg.sandbox.target (id BIGINT)"]
    assert state.closed == 0
