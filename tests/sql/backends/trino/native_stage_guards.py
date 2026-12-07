"""Private-stage ownership rejects invalid submissions and incomplete metadata."""

from dataclasses import replace

import pytest
from analytics_toolkit.sql.backends.trino.created_resources import (
    drop_created_resource,
    execute_created_stage,
    require_created_resource,
)
from analytics_toolkit.sql.ddl.creation_resources import CreatedResourceChangedError

from tests.sql.backends.trino import native_stage_generation

generation_state = native_stage_generation.generation_state


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT 1",
        "CREATE TABLE IF NOT EXISTS iceberg.sandbox.stage (id BIGINT)",
        "CREATE OR REPLACE TABLE iceberg.sandbox.stage (id BIGINT)",
    ],
)
def test_unverifiable_create_never_submits_or_claims_a_private_stage(generation_state, sql):
    state, adapter, connection, resource = generation_state
    with pytest.raises(CreatedResourceChangedError, match="Retaining"):
        execute_created_stage(adapter, connection, sql, resource)
    assert state.submitted == []
    assert state.closed == 0
    assert state.ddl is None


@pytest.mark.parametrize("certificate", [None, 123, "foreign-stage-comment"])
def test_missing_or_foreign_stage_certificate_never_queries_the_table(
    generation_state, certificate
):
    state, _adapter, connection, resource = generation_state
    with pytest.raises(CreatedResourceChangedError, match="Retaining"):
        require_created_resource(connection, replace(resource, certificate=certificate))
    assert state.closed == 0
    assert state.submitted == []


@pytest.mark.parametrize("row", [None, (), (None,), (1,), ("ddl", "extra")])
def test_incomplete_show_create_cannot_prove_a_stage_generation(generation_state, row, monkeypatch):
    state, adapter, connection, resource = generation_state
    created = execute_created_stage(
        adapter, connection, "CREATE TABLE iceberg.sandbox.stage (id BIGINT)", resource
    )
    cursor = connection.cursor()
    monkeypatch.setattr(cursor, "fetchone", lambda: row)
    monkeypatch.setattr(connection, "cursor", lambda: cursor)
    with pytest.raises(CreatedResourceChangedError, match="Retaining"):
        require_created_resource(connection, created)
    assert state.closed == 2
    assert len(state.submitted) == 1


def test_absent_owned_stage_needs_no_metadata_query_or_drop(generation_state):
    state, adapter, connection, resource = generation_state
    drop_created_resource(adapter, connection, resource)
    assert state.closed == 0
    assert state.submitted == []
