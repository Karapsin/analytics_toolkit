"""Iceberg native retries retain their original generation without user comment markers."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from analytics_toolkit.sql.backends.native_copy_snapshot import NativeSnapshot
from analytics_toolkit.sql.backends.trino.native_publication import (
    capture_publication_generation,
    require_publication_generation,
)
from analytics_toolkit.sql.ddl.creation_resources import CreatedResourceChangedError
from analytics_toolkit.sql.dml import query_native_replay
from analytics_toolkit.sql.execution.plans import SqlOperationMetadata


@pytest.fixture
def iceberg_publication(monkeypatch):
    state = SimpleNamespace(
        lineage=["s3://warehouse/table/metadata/initial-unique.metadata.json"],
        snapshot=NativeSnapshot(0, ("",)),
        statements=[],
        closed=0,
    )

    class Cursor:
        def execute(self, statement, parameters=None):
            state.statements.append((statement, parameters))
            if "$metadata_log_entries" in statement:
                selected = (
                    [value for value in state.lineage if value == parameters[0]]
                    if parameters
                    else state.lineage[-1:]
                )
                self.row = (selected[0],) if selected else None
            else:
                assert "checksum(ROW(" in statement
                self.row = (str(state.snapshot.count), *state.snapshot.fingerprint)

        def fetchone(self):
            return self.row

        def fetchall(self):
            pytest.fail("Generation discovery must return at most one metadata row")

        def close(self):
            state.closed += 1

    class Connection:
        catalog = "iceberg"
        schema = "sandbox"

        def cursor(self):
            return Cursor()

        def close(self):
            pass

    adapter = SimpleNamespace(
        backend="trino",
        rollback_quietly=lambda _conn: None,
        column_list_sql=lambda columns: ", ".join(f'"{name}"' for name in columns),
    )
    monkeypatch.setattr(query_native_replay, "get_backend_adapter", lambda _backend: adapter)
    monkeypatch.setattr(query_native_replay, "preserve_recovery_artifacts", lambda **_kwargs: None)
    expected = NativeSnapshot(2, ("0123456789abcdef",))
    options = SimpleNamespace(
        to_db_backend="trino",
        to_db_key="trino",
        target_table="iceberg.sandbox.events",
        retry_cnt=2,
        timeout_increment=0,
        input_resolution={
            "publication_ownership": SimpleNamespace(scoped_resources=[object()]),
            "publication_empty_target": True,
            "publication_open_connection": lambda _key: Connection(),
            "native_checkpoint": SimpleNamespace(
                table="iceberg.sandbox.stage",
                snapshots={"iceberg.sandbox.stage": (("id",), expected)},
            ),
        },
    )
    return state, Connection, SimpleNamespace(options=options, columns=["id"]), expected


def test_lineage_queries_are_bounded_and_quote_metadata_identifier(iceberg_publication):
    state, connection, _prepared, _expected = iceberg_publication
    receipt = capture_publication_generation(
        connection(), 'iceberg."space schema"."events""quoted"'
    )
    assert receipt is not None
    assert '"events""quoted$metadata_log_entries"' in state.statements[0][0]
    state.lineage.append("s3://warehouse/table/metadata/after-insert.metadata.json")
    require_publication_generation(connection(), receipt)
    assert all("LIMIT 1" in statement for statement, _params in state.statements)
    assert state.statements[-1][1] == [receipt.initial_file]


@pytest.mark.parametrize("changed", ["replacement", "expired"])
def test_foreign_or_expired_generation_cannot_be_reused(iceberg_publication, changed):
    state, connection, _prepared, _expected = iceberg_publication
    receipt = capture_publication_generation(connection(), "events")
    state.lineage = ["s3://foreign/metadata/new.json"] if changed == "replacement" else []
    with pytest.raises(CreatedResourceChangedError, match="lineage"):
        require_publication_generation(connection(), receipt)


@pytest.mark.parametrize("lost_ack", [False, True])
def test_native_iceberg_retry_reconciles_committed_rows_or_retries_empty_target(
    iceberg_publication, lost_ack
):
    state, connection, prepared, expected = iceberg_publication
    calls, verified = [], []

    def publish():
        calls.append(1)
        if lost_ack or len(calls) > 1:
            state.snapshot = expected
            state.lineage.append("s3://warehouse/table/metadata/committed.metadata.json")
        if len(calls) == 1:
            message = "lost acknowledgement"
            raise ConnectionError(message)
        return expected.count

    result = query_native_replay.replay_native_population(
        prepared,
        {"connection": connection()},
        SqlOperationMetadata(),
        publish,
        lambda: verified.append(1),
    )
    assert result == 2
    assert len(calls) == (1 if lost_ack else 2)
    assert verified == [1]
    assert state.snapshot == expected
    assert all(statement.startswith("SELECT") for statement, _params in state.statements)


def test_native_iceberg_retry_rejects_same_count_replacement_before_second_write(
    iceberg_publication,
):
    state, connection, prepared, expected = iceberg_publication
    calls = []

    def publish():
        calls.append(1)
        state.snapshot = expected
        state.lineage = ["s3://foreign/metadata/new-generation.json"]
        message = "lost acknowledgement"
        raise ConnectionError(message)

    with pytest.raises(CreatedResourceChangedError, match="lineage"):
        query_native_replay.replay_native_population(
            prepared, {"connection": connection()}, SqlOperationMetadata(), publish
        )
    assert calls == [1]
