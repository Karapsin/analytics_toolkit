"""Unverifiable Iceberg lineage never authorizes a publication retry."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from analytics_toolkit.sql.backends.trino.native_publication import (
    PublicationGeneration,
    capture_publication_generation,
    require_publication_generation,
)
from analytics_toolkit.sql.ddl.creation_resources import CreatedResourceChangedError


def metadata_connection(row=None, *, failure=None, **defaults):
    state = SimpleNamespace(statements=[], closed=0, opened=0)

    class Cursor:
        def execute(self, statement, parameters=None):
            state.statements.append((statement, parameters))
            if failure is not None:
                raise failure

        def fetchone(self):
            return row

        def close(self):
            state.closed += 1

    def cursor():
        state.opened += 1
        return Cursor()

    return SimpleNamespace(cursor=cursor, **defaults), state


@pytest.mark.parametrize(
    ("table", "defaults"),
    [
        ("events", {"catalog": "iceberg"}),
        ("sandbox.events", {"schema": "sandbox"}),
        ("too.many.parts.events", {"catalog": "iceberg", "schema": "sandbox"}),
    ],
)
def test_missing_namespace_or_invalid_identifier_cannot_open_metadata(table, defaults):
    connection, state = metadata_connection(("initial-file",), **defaults)
    assert capture_publication_generation(connection, table) is None
    assert state.opened == state.closed == 0
    assert state.statements == []


@pytest.mark.parametrize("row", [None, (), (None,), ("",), (1,), ("file", "extra")])
def test_incomplete_metadata_response_is_not_a_publication_receipt(row):
    connection, state = metadata_connection(row, catalog="iceberg", schema="sandbox")
    assert capture_publication_generation(connection, "events") is None
    assert state.opened == state.closed == 1
    assert len(state.statements) == 1


def test_absent_lineage_receipt_fails_before_any_retry_query():
    connection, state = metadata_connection()
    with pytest.raises(CreatedResourceChangedError, match="lineage cannot be verified"):
        require_publication_generation(connection, None)
    assert state.opened == state.closed == 0
    assert state.statements == []


def test_lineage_query_failure_preserves_original_cause_and_closes_cursor():
    failure = ConnectionError("metadata transport lost")
    connection, state = metadata_connection(failure=failure)
    receipt = PublicationGeneration(
        '"iceberg"."sandbox"."events$metadata_log_entries"', "initial-file"
    )
    with pytest.raises(CreatedResourceChangedError, match="lineage cannot be verified") as caught:
        require_publication_generation(connection, receipt)
    assert caught.value.__cause__ is failure
    assert state.opened == state.closed == 1
    assert state.statements[0][1] == ["initial-file"]


def test_optional_initial_probe_failure_does_not_leak_cursor_or_invent_receipt():
    connection, state = metadata_connection(
        failure=ConnectionError("metadata unavailable"), catalog="iceberg", schema="sandbox"
    )
    assert capture_publication_generation(connection, "events") is None
    assert state.opened == state.closed == 1
