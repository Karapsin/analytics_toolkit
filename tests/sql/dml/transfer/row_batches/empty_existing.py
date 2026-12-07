"""Certified empty truncation keeps the live relation and its constraints."""

from __future__ import annotations

import sqlite3
from typing import Any

import pytest
from analytics_toolkit.sql.backends.finalization_outcome import capture_finalization_outcome
from analytics_toolkit.sql.connection.errors import ClickHouseClusterUnavailableError
from analytics_toolkit.sql.dml.transfer.flow import finalize
from analytics_toolkit.sql.dml.transfer.runtime.models import (
    TransferConnectionRefs,
    TransferStageState,
)
from analytics_toolkit.sql.execution.backend_options import backend_operation

from tests.sql._support.row_batches import make_progress_options


class _Cursor:
    def __init__(self, connection: _Connection) -> None:
        self.connection = connection

    def execute(self, statement: str) -> None:
        self.connection.statements.append(statement)
        expected = (
            "DELETE FROM live_target"
            if self.connection.backend == "trino"
            else "TRUNCATE TABLE live_target"
        )
        assert statement == expected
        # SQLite has no TRUNCATE; DELETE models its transactional row removal
        # while leaving the actual relation, defaults, checks and indexes intact.
        self.connection.raw.execute("DELETE FROM live_target")
        if self.connection.fail:
            message = "truncate rejected"
            raise RuntimeError(message)

    def close(self) -> None:
        self.connection.closes += 1


class _Connection:
    def __init__(self, *, fail: bool = False, backend: str = "gp") -> None:
        self.raw = sqlite3.connect(":memory:")
        self.raw.execute(
            "CREATE TABLE live_target (id BIGINT NOT NULL CHECK(id > 0), "
            "defaulted_value BIGINT NOT NULL DEFAULT 7)"
        )
        self.raw.execute("CREATE INDEX retained_index ON live_target(defaulted_value)")
        self.raw.execute("INSERT INTO live_target(id) VALUES (1)")
        self.raw.commit()
        if backend == "trino":
            self.raw.isolation_level = None
        self.fail = fail
        self.backend = backend
        self.statements: list[str] = []
        self.commits = self.rollbacks = self.closes = 0

    def cursor(self) -> _Cursor:
        return _Cursor(self)

    def commit(self) -> None:
        self.commits += 1
        self.raw.commit()

    def rollback(self) -> None:
        self.rollbacks += 1
        self.raw.rollback()

    def schema(self) -> list[Any]:
        return self.raw.execute(
            "SELECT type, name, sql FROM sqlite_master ORDER BY name"
        ).fetchall()

    def rows(self) -> list[Any]:
        return self.raw.execute("SELECT * FROM live_target").fetchall()


@pytest.mark.parametrize(("backend", "fail"), [("gp", False), ("gp", True), ("trino", False)])
@pytest.mark.parametrize("existing_stage", [False, True])
def test_empty_truncate_preserves_full_relation_and_atomic_outcome(
    monkeypatch: pytest.MonkeyPatch, backend: str, fail: bool, existing_stage: bool
) -> None:
    connection = _Connection(fail=fail, backend=backend)
    original_schema = connection.schema()
    options = make_progress_options(
        target_table="live_target",
        write_mode="truncate_insert",
        replace_target_table=True,
        to_db_backend=backend,
    )
    state = TransferStageState(
        target_exists=True,
        stage_table="owned_empty_stage" if existing_stage else None,
        stage_table_created=existing_stage,
        stage_table_candidates=["owned_empty_stage"] if existing_stage else [],
        source_columns=["id"],
        stage_column_types={"id": "BIGINT"},
    )
    stages = list(state.stage_table_candidates)
    monkeypatch.setattr(
        finalize, "create_stage_table", lambda **_kw: pytest.fail("No new empty stage is needed")
    )
    monkeypatch.setattr(
        finalize, "_finalize_target_once", lambda *_a, **_k: pytest.fail("No post-clear insert")
    )
    roles: list[str] = []

    def runner(role: str, operation: Any) -> Any:
        roles.append(role)
        return operation({"connection": connection})

    try:
        with capture_finalization_outcome() as outcome:
            if fail:
                with pytest.raises(RuntimeError, match="truncate rejected"):
                    finalize.finalize_empty_transfer(
                        options, TransferConnectionRefs(), state, target_connection_runner=runner
                    )
            else:
                finalize.finalize_empty_transfer(
                    options, TransferConnectionRefs(), state, target_connection_runner=runner
                )
        assert roles == ["finalize_target"]
        assert connection.statements == [
            "DELETE FROM live_target" if backend == "trino" else "TRUNCATE TABLE live_target"
        ]
        assert connection.schema() == original_schema
        assert state.stage_table_candidates == stages
        assert state.stage_table_created is existing_stage
        assert state.first_non_empty_batch is None
        assert connection.closes == 1
        assert connection.commits == (1 if backend == "gp" and not fail else 0)
        assert connection.rollbacks == (1 if fail else 0)
        assert connection.rows() == ([(1, 7)] if fail else [])
        assert options.final_target_rows == (None if fail else 0)
        assert outcome.final_target_rows == (None if fail else 0)
        if not fail:
            connection.raw.execute("INSERT INTO live_target(id) VALUES (2)")
            assert connection.rows() == [(2, 7)]
            with pytest.raises(sqlite3.IntegrityError, match="NOT NULL"):
                connection.raw.execute(
                    "INSERT INTO live_target(id, defaulted_value) VALUES (3,NULL)"
                )
            with pytest.raises(sqlite3.IntegrityError, match="CHECK"):
                connection.raw.execute("INSERT INTO live_target(id) VALUES (0)")
    finally:
        connection.raw.close()


@pytest.mark.parametrize("policy", ["keep", "error"])
def test_empty_gp_truncate_obeys_explicit_nonmutating_policy(policy: str) -> None:
    connection = _Connection()
    options = make_progress_options(
        target_table="live_target", write_mode="truncate_insert", empty_source_policy=policy
    )
    state = TransferStageState(target_exists=True)

    def runner(_role: str, _operation: Any) -> None:
        pytest.fail("The nonmutating policy must be handled before target finalization")

    try:
        if policy == "error":
            with pytest.raises(finalize.EmptySourceError, match="zero rows"):
                finalize.finalize_empty_transfer(
                    options, TransferConnectionRefs(), state, target_connection_runner=runner
                )
        else:
            finalize.finalize_empty_transfer(
                options, TransferConnectionRefs(), state, target_connection_runner=runner
            )
        assert connection.rows() == [(1, 7)]
        assert connection.statements == []
    finally:
        connection.raw.close()


def test_empty_gp_truncate_rejects_incomplete_source_before_target_mutation() -> None:
    options = make_progress_options(write_mode="truncate_insert")
    state = TransferStageState(target_exists=True)

    def runner(_role: str, _operation: Any) -> None:
        pytest.fail("Incomplete source must not reach target finalization")

    with backend_operation() as operation:
        operation.observed_partial = True
        with pytest.raises(ClickHouseClusterUnavailableError, match="complete source coverage"):
            finalize.finalize_empty_transfer(
                options, TransferConnectionRefs(), state, target_connection_runner=runner
            )
