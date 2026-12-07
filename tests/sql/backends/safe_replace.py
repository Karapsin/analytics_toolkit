from __future__ import annotations

# ruff: noqa: EM101, TRY003
import importlib
from dataclasses import replace
from types import SimpleNamespace
from typing import Any

import pandas as pd
import pytest
from analytics_toolkit.sql.backends.ch.adapter import ClickHouseAdapter
from analytics_toolkit.sql.backends.ch.safe_replace import (
    _cleanup_orphan_replacements,
)
from analytics_toolkit.sql.backends.models import StageFinalizationRequest
from analytics_toolkit.sql.backends.safe_replace import (
    _reversible_cutover,
    finalize_existing_stage_replace,
)
from analytics_toolkit.sql.connection.errors import AmbiguousSqlReplaceError
from analytics_toolkit.sql.execution.backend_options import (
    backend_operation,
    current_backend_operation,
)
from sqlglot import exp, parse_one

from tests.sql._support.safe_replace import ClickHouseReplacementConnection as _ChConnection
from tests.sql._support.safe_replace import ReplacementCursor as _Cursor
from tests.sql._support.safe_replace import TransactionalReplacementConnection as _Connection

ch_safe_replace = importlib.import_module("analytics_toolkit.sql.backends.ch.safe_replace")


class _Adapter:
    backend = "gp"
    sqlglot_dialect = "postgres"
    supports_transactions = True

    def __init__(self) -> None:
        self.created: list[str] = []
        self.inserted: list[tuple[str, str]] = []
        self.dropped: list[str] = []
        self.commands: list[str] = []

    def ensure_stage_target_table(self, request: Any) -> None:
        self.created.append(request.target_table)

    def insert_from_table(
        self,
        _connection: Any,
        target: str,
        source: str,
        **_kwargs: Any,
    ) -> None:
        self.inserted.append((target, source))

    def count_table_rows(self, _connection: Any, _table: str) -> int:
        return 2

    def quote_identifier(self, value: str) -> str:
        return f'"{value}"'

    def drop_table_sql(self, table: str, **_kwargs: Any) -> str:
        return f"DROP TABLE IF EXISTS {table}"

    def drop_table(self, _connection: Any, table: str, **_kwargs: Any) -> None:
        self.dropped.append(table)

    def execute_command(self, _connection: Any, sql: str) -> None:
        self.commands.append(sql)


def _request(connection: Any) -> StageFinalizationRequest:
    return StageFinalizationRequest(
        connection=connection,
        stage_table="stage.incoming",
        target_table="sandbox.target",
        replace_target_table=True,
        target_exists=True,
        sample_batch=pd.DataFrame({"id": [1, 2], "new_column": ["a", "b"]}),
        target_column_types={"id": "BIGINT", "new_column": "TEXT"},
        insert_column_types={"id": "BIGINT", "new_column": "TEXT"},
    )


def test_greenplum_replace_builds_offside_table_before_transactional_cutover() -> None:
    connection = _Connection()
    adapter = _Adapter()

    assert finalize_existing_stage_replace(adapter, _request(connection)) is True

    replacement = adapter.created[0]
    assert replacement.startswith("sandbox.target__replace_")
    assert adapter.inserted == [(replacement, "stage.incoming")]
    assert connection.executed[0].startswith(
        'ALTER TABLE sandbox.target RENAME TO "target__backup_'
    )
    assert connection.executed[1] == f'ALTER TABLE {replacement} RENAME TO "target"'
    assert connection.executed[2].startswith("DROP TABLE IF EXISTS sandbox.target__backup_")
    assert connection.commit_calls == 1
    assert adapter.dropped == []


def test_greenplum_replace_artifacts_fit_long_identifiers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    safe_replace = importlib.import_module("analytics_toolkit.sql.backends.safe_replace")
    monkeypatch.setattr(
        safe_replace,
        "uuid4",
        lambda: SimpleNamespace(hex="a" * 32),
    )
    connection = _Connection()
    adapter = _Adapter()
    request = replace(
        _request(connection),
        target_table=("public.it_ac18ca9b4086_ddl_native_gp_2a20eb6113_ddl_gp_range_transfer"),
    )

    assert finalize_existing_stage_replace(adapter, request) is True

    replacement = parse_one(adapter.created[0], read="postgres", into=exp.Table).name
    rename = parse_one(connection.executed[0], read="postgres")
    backup = rename.args["actions"][0].this.name
    stored_target = parse_one(request.target_table, read="postgres", into=exp.Table).name[:63]
    assert replacement.endswith("__replace_aaaaaaaaaaaa")
    assert backup.endswith("__backup_aaaaaaaaaaaa")
    assert len(replacement.encode()) <= 63
    assert len(backup.encode()) <= 63
    assert len({stored_target, replacement, backup}) == 3


def test_greenplum_ambiguous_commit_does_not_replay_or_drop_recovery_artifacts() -> None:
    connection = _Connection(fail_commit=True)
    adapter = _Adapter()

    with pytest.raises(AmbiguousSqlReplaceError, match="commit failed"):
        finalize_existing_stage_replace(adapter, _request(connection))

    assert connection.commit_calls == 1
    assert adapter.dropped == []


def test_replace_helper_ignores_other_backends_and_cleans_count_mismatch() -> None:
    adapter = _Adapter()
    adapter.backend = "ch"
    assert finalize_existing_stage_replace(adapter, _request(_Connection())) is False

    adapter.backend = "gp"
    adapter.count_table_rows = lambda _connection, table: 1 if "replace" in table else 2
    with pytest.raises(RuntimeError, match="Replacement row count"):
        finalize_existing_stage_replace(adapter, _request(_Connection()))
    assert adapter.dropped
    assert "__replace_" in adapter.dropped[0]


def test_transactional_cutover_rolls_back_and_cleans_replacement() -> None:
    connection = _Connection(fail_execute_at=2)
    adapter = _Adapter()

    with pytest.raises(OSError, match="cutover failed"):
        finalize_existing_stage_replace(adapter, _request(connection))

    assert connection.rollback_calls == 1
    assert len(adapter.dropped) == 1


def test_trino_reversible_cutover_succeeds_when_backup_cleanup_fails() -> None:
    adapter = _Adapter()
    adapter.backend = "trino"
    adapter.sqlglot_dialect = "trino"
    adapter.supports_transactions = False

    def fail_drop(*_args: Any, **_kwargs: Any) -> None:
        raise OSError("cleanup failed")

    adapter.drop_table = fail_drop
    assert finalize_existing_stage_replace(adapter, _request(_Connection())) is True
    assert len(adapter.commands) == 2
    assert adapter.commands[0].startswith("ALTER TABLE sandbox.target RENAME TO sandbox.")


def test_trino_reversible_cutover_rolls_back_bad_final_count() -> None:
    adapter = _Adapter()
    adapter.backend = "trino"
    adapter.sqlglot_dialect = "trino"
    adapter.supports_transactions = False

    def count_rows(_connection: Any, table: str) -> int:
        return 1 if table == "sandbox.target" and adapter.commands else 2

    adapter.count_table_rows = count_rows
    with pytest.raises(RuntimeError, match="Final replacement row count"):
        finalize_existing_stage_replace(adapter, _request(_Connection()))
    assert len(adapter.commands) == 4


def test_trino_reversible_cutover_handles_failure_before_first_rename() -> None:
    adapter = _Adapter()
    adapter.backend = "trino"
    adapter.supports_transactions = False

    def fail_command(*_args: Any, **_kwargs: Any) -> None:
        raise OSError("rename failed")

    adapter.execute_command = fail_command
    # The caller cannot prove that a submission raising OSError was rejected.
    with pytest.raises(AmbiguousSqlReplaceError, match="acknowledgement is uncertain") as caught:
        _reversible_cutover(
            adapter,
            _request(_Connection()),
            "sandbox.replacement",
            "sandbox.backup",
            2,
        )
    assert isinstance(caught.value.__cause__, OSError)


def test_trino_reversible_cutover_reports_ambiguous_failed_rollback() -> None:
    adapter = _Adapter()
    adapter.backend = "trino"
    adapter.sqlglot_dialect = "trino"
    adapter.supports_transactions = False

    def count_rows(_connection: Any, table: str) -> int:
        return 1 if table == "sandbox.target" and adapter.commands else 2

    def execute_command(_connection: Any, sql: str) -> None:
        adapter.commands.append(sql)
        if len(adapter.commands) == 3:
            raise OSError("rollback failed")

    adapter.count_table_rows = count_rows
    adapter.execute_command = execute_command
    with pytest.raises(AmbiguousSqlReplaceError, match="automatic rollback"):
        finalize_existing_stage_replace(adapter, _request(_Connection()))


def test_replace_artifact_cleanup_failure_preserves_original_error() -> None:
    adapter = _Adapter()

    def fail_insert(*_args: Any, **_kwargs: Any) -> None:
        raise ValueError("insert failed")

    def fail_drop(*_args: Any, **_kwargs: Any) -> None:
        raise OSError("drop failed")

    adapter.insert_from_table = fail_insert
    adapter.drop_table = fail_drop
    with pytest.raises(ValueError, match="insert failed"):
        finalize_existing_stage_replace(adapter, _request(_Connection()))


class _ChAdapter:
    def __init__(self) -> None:
        self.commands: list[str] = []

    def execute_command(self, connection: Any, sql: str) -> None:
        self.commands.append(sql)
        connection.command(sql)


class _ReplaceChAdapter(_ChAdapter):
    build_insert_from_table_sql = ClickHouseAdapter().build_insert_from_table_sql

    def __init__(self, counts: list[int]) -> None:
        super().__init__()
        self.counts = counts
        self.created: list[str] = []
        self.inserted: list[tuple[str, str]] = []

    def companion_table_name(self, table: str) -> str:
        return f"{table}_shard"

    def ensure_stage_target_table(self, request: Any) -> None:
        self.created.append(request.target_table)

    def insert_from_table(
        self,
        _connection: Any,
        target: str,
        source: str,
        **_kwargs: Any,
    ) -> None:
        self.inserted.append((target, source))

    def count_table_rows(self, _connection: Any, _table: str, **_kwargs: Any) -> int:
        return self.counts.pop(0)


@pytest.mark.parametrize(
    "name",
    [
        "target__replace_abcd",
        "target__replace_guarded_abcd",
        "target__replace_guarded_abcd__discardable",
    ],
)
def test_clickhouse_orphan_cleanup_retains_every_unowned_catalog_candidate(
    name: str,
) -> None:
    connection = _ChConnection()
    adapter = _ChAdapter()

    original = connection.query
    connection.query = lambda query, **kwargs: (
        SimpleNamespace(result_rows=[(name,)])
        if "startsWith" in query
        else original(query, **kwargs)
    )
    with pytest.raises(AmbiguousSqlReplaceError, match="Unreconciled"):
        _cleanup_orphan_replacements(adapter, connection, [("sandbox.target", "core")])
    assert adapter.commands == []


def test_clickhouse_orphan_cleanup_preserves_inactive_replacement_tables_for_recovery() -> None:
    connection = _ChConnection()
    adapter = _ChAdapter()

    with pytest.raises(AmbiguousSqlReplaceError, match="unresolved artifact"):
        _cleanup_orphan_replacements(
            adapter,
            connection,
            [("sandbox.target", "core")],
        )

    assert adapter.commands == []


def test_clickhouse_orphan_cleanup_keeps_active_and_ignores_bad_or_failed_metadata() -> None:
    adapter = _ChAdapter()

    class ActiveConnection(_ChConnection):
        def query(self, sql: str, **_kwargs: Any) -> Any:
            if "processes" in sql:
                return SimpleNamespace(result_rows=[(1,)])
            return SimpleNamespace(
                result_rows=[(), ("not-a-replacement",), ("target__replace_live",)]
            )

    with pytest.raises(AmbiguousSqlReplaceError):
        _cleanup_orphan_replacements(
            adapter,
            ActiveConnection(),
            [("sandbox.target", None)],
        )
    assert adapter.commands == []

    class BrokenConnection:
        def query(self, _sql: str, **_kwargs: Any) -> Any:
            raise OSError("metadata unavailable")

    with pytest.raises(AmbiguousSqlReplaceError):
        _cleanup_orphan_replacements(
            adapter,
            BrokenConnection(),
            [("sandbox.target", None)],
        )


def test_clickhouse_completed_cutover_leftovers_need_ownership_after_drop_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class FailedCleanup(_ReplaceChAdapter):
        def execute_command(self, connection: Any, sql: str) -> None:
            if sql.startswith("DROP TABLE") and "__discardable" in sql:
                self.commands.append(sql)
                raise OSError("cleanup unavailable")
            super().execute_command(connection, sql)

    adapter = FailedCleanup([2, 2, 2])
    monkeypatch.setattr(ch_safe_replace, "_database_engine_on_scope", lambda *_args: "Atomic")
    connection = _ChConnection(recovery_artifacts=False)
    original_physical = connection.table_identities["sandbox.target_shard"]
    ch_safe_replace._replace_from_stage(adapter, _request(connection))
    rename = next(
        command
        for command in connection.commands
        if command.startswith("RENAME TABLE") and "__discardable" in command
    )
    finished = rename.split(" TO ")[1].split(" ON CLUSTER", maxsplit=1)[0]
    assert connection.table_identities[finished] == original_physical
    assert connection.rows(finished) == [(901, "old-a"), (902, "old-b")]

    class CompletedConnection(_ChConnection):
        def query(self, query: str, **kwargs: Any) -> Any:
            if "startsWith" in query:
                return SimpleNamespace(result_rows=[(finished.split(".", 1)[1],)])
            return super().query(query, **kwargs)

    cleanup = _ChAdapter()
    with pytest.raises(AmbiguousSqlReplaceError, match="unresolved artifact") as error:
        _cleanup_orphan_replacements(
            cleanup, CompletedConnection(), [("sandbox.target_shard", "core")]
        )
    assert finished in str(error.value)
    assert cleanup.commands == []


def test_clickhouse_completed_cutover_reports_success_if_cleanup_marker_rename_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class FailedMarker(_ChConnection):
        def command(self, sql: str, **kwargs: Any) -> None:
            super().command(sql, **kwargs)
            if "__discardable" in sql:
                raise ConnectionError("cleanup acknowledgement lost")

    monkeypatch.setattr(ch_safe_replace, "_database_engine_on_scope", lambda *_args: "Atomic")
    adapter = _ReplaceChAdapter([2, 2, 2])
    connection = FailedMarker(recovery_artifacts=False)
    messages = []
    monkeypatch.setattr(ch_safe_replace, "time_print", messages.append)
    ch_safe_replace._replace_from_stage(adapter, _request(connection))
    assert any("replacement completed" in message and "retained" in message for message in messages)
    markers = [command for command in connection.commands if "__discardable" in command]
    assert len(markers) == len(set(markers)) == 2
    assert not any(
        command.startswith("DROP TABLE") and "__replace_guarded_" in command
        for command in adapter.commands
    )


def test_clickhouse_replace_builds_and_swaps_complete_distributed_pair(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    connection = _ChConnection()
    original_identities = dict(connection.table_identities)
    original_input = list(connection.table_rows["stage.incoming"])
    adapter = _ReplaceChAdapter([2, 2, 2])
    monkeypatch.setattr(ch_safe_replace, "_cleanup_orphan_replacements", lambda *_args: None)
    monkeypatch.setattr(ch_safe_replace, "_database_engine_on_scope", lambda *_args: "Atomic")

    ch_safe_replace._replace_from_stage(adapter, _request(connection))

    assert any(
        command.startswith("CREATE TABLE sandbox.target_shard__replace_")
        for command in connection.commands
    )
    assert any(
        "INSERT INTO FUNCTION cluster(" in command and "SELECT * FROM stage.incoming" in command
        for command in connection.commands
    )
    assert any(
        command.startswith("CREATE TABLE sandbox.target__replace_")
        for command in connection.commands
    )
    assert any("EXCHANGE TABLES" in command for command in connection.commands)
    assert any("__replace_" in command and "DROP TABLE" in command for command in adapter.commands)
    assert "SELECT serverUUID(), tcpPort()" in connection.queries
    assert {"skip_unavailable_shards": 0} in connection.query_settings
    assert set(connection.definitions) == set(original_identities)
    assert all(
        connection.table_identities[table] != identity
        for table, identity in original_identities.items()
    )
    assert connection.rows("sandbox.target") == [(1, "a"), (2, "b")]
    assert connection.table_rows["stage.incoming"] == original_input


def test_clickhouse_replace_rolls_back_failed_final_count(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    connection = _ChConnection()
    original_definitions = dict(connection.definitions)
    original_identities = dict(connection.table_identities)
    original_rows = dict(connection.table_rows)
    adapter = _ReplaceChAdapter([2, 2, 1])
    monkeypatch.setattr(ch_safe_replace, "_cleanup_orphan_replacements", lambda *_args: None)
    monkeypatch.setattr(ch_safe_replace, "_database_engine_on_scope", lambda *_args: "Atomic")

    with pytest.raises(RuntimeError, match="final target row count"):
        ch_safe_replace._replace_from_stage(adapter, _request(connection))

    assert sum("EXCHANGE TABLES" in command for command in connection.commands) >= 4
    assert connection.definitions == original_definitions
    assert connection.table_identities == original_identities
    assert connection.table_rows == original_rows


def test_clickhouse_only_shard_replace_skips_distributed_facade(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    connection = _ChConnection(pair=False)
    adapter = _ReplaceChAdapter([2, 2, 2])
    request = _request(connection)
    request = StageFinalizationRequest(**{**request.__dict__, "ch_only_shard": True})
    monkeypatch.setattr(ch_safe_replace, "_cleanup_orphan_replacements", lambda *_args: None)
    monkeypatch.setattr(ch_safe_replace, "_database_engine_on_scope", lambda *_args: "Atomic")

    ch_safe_replace._replace_from_stage(adapter, request)

    creates = [command for command in connection.commands if command.startswith("CREATE TABLE")]
    assert len(creates) == 1
    assert creates[0].startswith("CREATE TABLE sandbox.target__replace_")
    assert "target_shard" not in creates[0]


def test_clickhouse_replace_reports_ambiguous_failed_rollback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    connection = _ChConnection()
    adapter = _ReplaceChAdapter([2, 2, 1])
    calls = 0

    def execute_sqls(current_adapter: Any, current_connection: Any, sqls: list[str]) -> None:
        nonlocal calls
        calls += 1
        if calls == 3:
            raise OSError("rollback unavailable")
        for sql in sqls:
            current_adapter.execute_command(current_connection, sql)

    monkeypatch.setattr(ch_safe_replace, "_cleanup_orphan_replacements", lambda *_args: None)
    monkeypatch.setattr(ch_safe_replace, "_database_engine_on_scope", lambda *_args: "Atomic")
    monkeypatch.setattr(ch_safe_replace, "execute_reconfiguration_sqls", execute_sqls)

    with pytest.raises(AmbiguousSqlReplaceError, match="automatic rollback"):
        ch_safe_replace._replace_from_stage(adapter, _request(connection))


@pytest.mark.parametrize(
    ("counts", "fingerprints", "message"),
    [
        ([2, 1], [("same",), ("same",)], "replacement row count"),
        ([2, 2], [("old",), ("new",)], "destination changed"),
    ],
)
def test_clickhouse_replace_rejects_incomplete_or_stale_replacement(
    monkeypatch: pytest.MonkeyPatch,
    counts: list[int],
    fingerprints: list[tuple[str]],
    message: str,
) -> None:
    adapter = _ReplaceChAdapter(counts)
    monkeypatch.setattr(ch_safe_replace, "_cleanup_orphan_replacements", lambda *_args: None)
    monkeypatch.setattr(ch_safe_replace, "_database_engine_on_scope", lambda *_args: "Atomic")
    monkeypatch.setattr(
        ch_safe_replace,
        "_target_fingerprint",
        lambda *_args: fingerprints.pop(0),
    )

    connection = _ChConnection()
    original_definitions = dict(connection.definitions)
    with pytest.raises(RuntimeError, match=message):
        ch_safe_replace._replace_from_stage(adapter, _request(connection))
    assert all(connection.definitions[table] == ddl for table, ddl in original_definitions.items())
    assert not any("EXCHANGE TABLES" in command for command in connection.commands)
    assert any("__replace_guarded_" in command for command in adapter.commands)


def test_clickhouse_replace_requires_a_physical_target() -> None:
    adapter = _ReplaceChAdapter([])
    adapter.companion_table_name = lambda _table: None
    connection = _ChConnection()
    original_definitions = dict(connection.definitions)

    with pytest.raises(RuntimeError, match="physical shard"):
        ch_safe_replace._replace_from_stage(adapter, _request(connection))
    assert connection.definitions == original_definitions
    assert connection.commands == adapter.commands == []


def test_clickhouse_replace_helpers_cover_local_clusters_and_cleanup_failures() -> None:
    request = _request(_ChConnection())
    assert ch_safe_replace._clusters(request) == ("{cluster}", "{cluster}", "{cluster}")
    request = StageFinalizationRequest(
        **{
            **request.__dict__,
            "ch_creation_policy": SimpleNamespace(
                shard_on_cluster="shards",
                distributed_on_cluster="facades",
                distributed_cluster="reads",
            ),
        }
    )
    assert ch_safe_replace._clusters(request) == ("shards", "facades", "reads")
    assert ch_safe_replace._target_fingerprint(_ChConnection(), "sandbox.target", None)
    connection = _ChConnection()
    assert ch_safe_replace._target_fingerprint(connection, "sandbox.target", "core")
    fingerprint_query = connection.queries[-1]
    assert "_replica_num" not in fingerprint_query
    assert "_shard_num" not in fingerprint_query
    assert "SELECT hostName(), count()" in fingerprint_query

    class _FailingAdapter:
        def execute_command(self, *_args: Any) -> None:
            raise OSError("drop unavailable")

    ch_safe_replace._best_effort_drop(
        _FailingAdapter(),
        connection,
        ch_safe_replace.capture_replacement_identity(connection, [("sandbox.target", None)]),
    )


def test_clickhouse_second_replace_retains_original_rows_after_uncertain_cutover(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class PartialCutover(_ChConnection):
        def __init__(self) -> None:
            super().__init__()
            self.fail_exchange = True
            self.recovery: dict[str, list[int]] = {}
            self.current_rows = {"h1": [1], "h2": [2]}

        def command(self, sql: str, **kwargs: Any) -> None:
            if self.fail_exchange and sql.startswith("EXCHANGE TABLES"):
                replacement = sql.split(" AND ")[1].split(" ON CLUSTER", maxsplit=1)[0]
                self.recovery[replacement] = list(self.current_rows["h1"])
                self.current_rows["h1"] = [9]
                current_backend_operation().preserve_recovery = True
                raise AmbiguousSqlReplaceError(
                    "first shard exchanged; second shard acknowledgement lost"
                )
            super().command(sql, **kwargs)

        def query(self, sql: str, **kwargs: Any) -> Any:
            if "startsWith" in sql:
                return SimpleNamespace(
                    result_rows=[(table.split(".", 1)[1],) for table in self.recovery]
                )
            return super().query(sql, **kwargs)

    class ReconciliationAdapter(_ReplaceChAdapter):
        def execute_command(self, connection: Any, sql: str) -> None:
            super().execute_command(connection, sql)
            if sql.startswith("DROP TABLE"):
                for table in list(connection.recovery):
                    if table in sql:
                        del connection.recovery[table]

    connection = PartialCutover()
    adapter = ReconciliationAdapter([2, 2])
    monkeypatch.setattr(ch_safe_replace, "_database_engine_on_scope", lambda *_args: "Atomic")
    with backend_operation(), pytest.raises(AmbiguousSqlReplaceError):
        ch_safe_replace._replace_from_stage(adapter, _request(connection))
    saved = dict(connection.recovery)
    current_before_retry = dict(connection.current_rows)
    commands_before_retry = list(adapter.commands)
    assert saved
    connection.fail_exchange = False
    adapter.counts = [2, 2, 2]
    with backend_operation() as fresh:
        assert fresh.preserve_recovery is False
        with pytest.raises(AmbiguousSqlReplaceError, match="Unreconciled"):
            ch_safe_replace._replace_from_stage(adapter, _request(connection))
    assert connection.recovery == saved
    assert connection.current_rows == current_before_retry
    assert connection.current_rows["h2"] == [2]
    assert adapter.commands == commands_before_retry


@pytest.mark.parametrize("failure_phase", [None, "execute", "commit"])
def test_transactional_cutover_cursor_close_preserves_commit_and_primary_error(
    monkeypatch: pytest.MonkeyPatch, failure_phase: str | None
) -> None:
    connection = _Connection(
        fail_commit=failure_phase == "commit",
        fail_execute_at=1 if failure_phase == "execute" else None,
    )
    adapter = _Adapter()

    def close(_cursor: Any) -> None:
        message = "cursor close failed"
        raise OSError(message)

    monkeypatch.setattr(_Cursor, "close", close)
    if failure_phase == "commit":
        with pytest.raises(AmbiguousSqlReplaceError, match="commit failed"):
            finalize_existing_stage_replace(adapter, _request(connection))
        assert connection.commit_calls == 1
    elif failure_phase == "execute":
        with pytest.raises(OSError, match="cutover failed"):
            finalize_existing_stage_replace(adapter, _request(connection))
        assert connection.rollback_calls == 1
        assert connection.commit_calls == 0
    else:
        assert finalize_existing_stage_replace(adapter, _request(connection)) is True
        assert connection.commit_calls == 1
        assert adapter.dropped == []
