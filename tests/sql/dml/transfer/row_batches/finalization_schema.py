from __future__ import annotations

from typing import Any

import pandas as pd
import pytest
from analytics_toolkit.sql.ddl.schema import _build_column_definitions
from analytics_toolkit.sql.dml.transfer.flow import finalize
from analytics_toolkit.sql.dml.transfer.runtime.models import (
    TransferConnectionRefs,
    TransferStageState,
)

from tests.sql._support.row_batches import make_progress_options


@pytest.mark.parametrize(
    ("backend", "mode", "target_state", "expected_type"),
    [
        pytest.param("gp", "replace", (True, True), "BIGINT", id="gp-replace"),
        pytest.param("ch", "replace", (True, True), "Int64", id="ch-replace"),
        pytest.param("trino", "replace", (True, True), "BIGINT", id="trino-replace"),
        pytest.param("gp", "truncate_insert", (True, True), "INTEGER", id="gp-truncate"),
        pytest.param("ch", "truncate_insert", (True, True), "Int32", id="ch-truncate"),
        pytest.param("trino", "truncate_insert", (True, True), "INTEGER", id="trino-truncate"),
        pytest.param("gp", "append", (True, False), None, id="existing-append"),
        pytest.param("gp", "upsert", (True, True), None, id="existing-upsert"),
        pytest.param("gp", "append", (False, False), "BIGINT", id="new-target"),
    ],
)
def test_cached_insert_schema_keeps_metadata_only_finalization_typed(
    monkeypatch: pytest.MonkeyPatch,
    backend: str,
    mode: str,
    target_state: tuple[bool, bool],
    expected_type: str | None,
) -> None:
    exists, replace_target = target_state
    source_type = "Int64" if backend == "ch" else "BIGINT"
    existing_type = "Int32" if backend == "ch" else "INTEGER"
    options = make_progress_options(
        to_db_backend=backend,
        write_mode=mode,
        replace_target_table=replace_target,
        table_schema={"id": source_type},
    )
    sample = pd.DataFrame(columns=["id"])
    state = TransferStageState(
        target_exists=exists,
        source_columns=["id"],
        stage_table="stage.ready",
        first_non_empty_batch=sample,
        stage_column_types={"id": source_type},
        insert_column_types={"id": existing_type},
    )
    calls: list[dict[str, Any]] = []
    monkeypatch.setattr(finalize, "validate_stage_uniqueness", lambda **_kwargs: None)
    monkeypatch.setattr(finalize, "validate_stage_target_key_overlap", lambda **_kwargs: None)
    monkeypatch.setattr(finalize, "_ensure_final_upsert_stage_table", lambda *_a, **_k: None)
    monkeypatch.setattr(finalize, "_creates_fresh_clickhouse_target", lambda *_a: False)
    monkeypatch.setattr(finalize, "_preclear_clickhouse_replace_target", lambda *_a, **_k: False)
    monkeypatch.setattr(finalize, "_analyze_final_target", lambda *_a, **_k: None)
    monkeypatch.setattr(
        finalize,
        "get_existing_target_insert_types",
        lambda *_a, **_k: pytest.fail("Cached target types must not trigger another read"),
    )
    monkeypatch.setattr(
        finalize, "finalize_stage_table", lambda *_a, **kwargs: calls.append(kwargs)
    )

    def run_target(_role: str, operation: Any) -> Any:
        return operation({"connection": object()})

    finalize.finalize_loaded_stage(
        options,
        TransferConnectionRefs(),
        state,
        2,
        target_connection_runner=run_target,
    )

    assert len(calls) == 1
    request = calls[0]
    assert request["sample_batch"] is sample
    assert sample.empty
    assert state.first_non_empty_batch is sample
    assert request["insert_column_types"] == {"id": existing_type}
    expected = None if expected_type is None else {"id": expected_type}
    assert request["target_column_types"] == expected
    if expected_type is not None:
        # This is the same DDL builder used by replacement physical tables and
        # their Distributed facades; it must never infer TEXT/String here.
        assert _build_column_definitions(backend, sample, request["target_column_types"]) == (
            f'"id" {expected_type}' if backend != "ch" else f"`id` {expected_type}"
        )
