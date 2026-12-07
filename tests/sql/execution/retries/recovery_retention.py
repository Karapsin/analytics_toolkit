"""Data checkpoint retention does not prohibit replay or weaken structural holds."""

from __future__ import annotations

from types import SimpleNamespace

import pandas as pd
import pytest
from analytics_toolkit.sql.connection.errors import InvalidSqlInputError
from analytics_toolkit.sql.dml.load import load_sql_table
from analytics_toolkit.sql.dml.transfer.runtime import retry
from analytics_toolkit.sql.dml.transfer.runtime.retry import (
    is_non_retryable_sql_error,
    run_with_retry,
)
from analytics_toolkit.sql.execution.backend_options import (
    backend_operation,
    clear_data_replay_retention,
    preserve_recovery_artifacts,
)
from analytics_toolkit.sql.execution.plans import SqlOperationMetadata


def test_certified_data_success_releases_retention_but_uncertain_structure_does_not() -> None:
    clear_data_replay_retention()
    assert preserve_recovery_artifacts() is False
    with backend_operation() as state:
        state.live_submitted = True
        state.preserve_recovery = True
        assert is_non_retryable_sql_error(ConnectionError("lost acknowledgement")) is False
        clear_data_replay_retention()
        assert state.preserve_recovery is False
        state.structural_replay_blocked = True
        state.preserve_recovery = True
        clear_data_replay_retention()
        assert state.preserve_recovery is True
        assert is_non_retryable_sql_error(ConnectionError("lost acknowledgement")) is True


def test_data_replay_metadata_is_attached_without_requiring_cluster_status() -> None:
    with backend_operation() as state:
        state.live_submitted = True

        def operation(attempt: int) -> int:
            if attempt == 1:
                message = "lost acknowledgement"
                raise ConnectionError(message)
            return 42

        assert run_with_retry("data replay", 2, 0, operation) == 42
        result = SimpleNamespace(metadata=SqlOperationMetadata())
        state.attach(result)
        assert result.metadata.data_write_replay_possible is True
        assert result.metadata.ch_cluster_status is None


def test_invalid_sql_inputs_do_not_retry() -> None:
    attempts: list[int] = []

    def operation(attempt: int) -> None:
        attempts.append(attempt)
        message = "deterministic target validation"
        raise InvalidSqlInputError(message)

    with pytest.raises(InvalidSqlInputError):
        run_with_retry("invalid input", 3, 0, operation)
    assert attempts == [1]


@pytest.mark.parametrize("dataframe", [False, True])
@pytest.mark.parametrize("guard", ["data_only", "explicit", "structural"])
def test_stage_wrappers_keep_data_retention_separate_from_replay_stop_guards(
    monkeypatch: pytest.MonkeyPatch, dataframe: bool, guard: str
) -> None:
    failure = ConnectionError("lost data acknowledgement")
    if guard == "explicit":
        failure.__dict__["analytics_toolkit_sql_retry_safe"] = False
    attempts = []

    def insert(*_args: object, **_kwargs: object) -> None:
        attempts.append(1)
        if len(attempts) == 1:
            raise failure

    method = "_insert_batch_backend" if dataframe else "_insert_rows_backend"
    monkeypatch.setattr(load_sql_table, method, insert)

    def write() -> int:
        options = {"retry_fn": run_with_retry, "retry_cnt": 2, "timeout_increment": 0}
        if dataframe:
            return load_sql_table.insert_table_batch(
                "ch",
                {"connection": object()},
                "db.stage",
                pd.DataFrame({"id": [1]}),
                **options,
            )
        return load_sql_table.insert_rows_batch(
            "ch",
            {"connection": object()},
            "db.stage",
            ["id"],
            [(1,)],
            **options,
        )

    with backend_operation() as state:
        state.live_submitted = True
        state.preserve_recovery = guard != "data_only"
        state.structural_replay_blocked = guard == "structural"
        if guard == "data_only":
            assert write() == 1
            assert attempts == [1, 1]
            assert not state.structural_replay_blocked
            assert state.preserve_recovery
        else:
            with pytest.raises(load_sql_table.AmbiguousTableLoadError) as caught:
                write()
            assert caught.value.__cause__ is failure
            assert is_non_retryable_sql_error(caught.value)
            assert state.preserve_recovery
            assert attempts == [1]


def test_cleanup_preserves_error_when_exception_has_no_callable_note_hook(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    original = RuntimeError("worker failed")
    original.__dict__["add_note"] = None

    def close(_ref: object, _key: str, _role: str) -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr(retry, "close_connection_ref", close)
    retry.close_connection_refs_preserving(original, ({"connection": object()}, "gp", "target"))
    assert original.__dict__["analytics_toolkit_sql_retry_safe"] is False
