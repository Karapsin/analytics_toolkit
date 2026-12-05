"""Save-all streams eligible reads while retaining Explorer result snapshots."""

from __future__ import annotations

import asyncio
import importlib
from dataclasses import replace

import pandas as pd
import pytest
from analytics_toolkit.sql.backends import get_backend_adapter
from analytics_toolkit.sql.backends.models import ReadColumnResult
from analytics_toolkit.sql.execution.cancellation import AsyncSqlCancelled
from analytics_toolkit.sql.execution.observation import observed_connection
from analytics_toolkit.sql.execution.plans import SqlOperationMetadata, SqlOperationResult
from analytics_toolkit.sql_explorer import runtime
from analytics_toolkit.sql_explorer.app import SqlExplorerApp
from analytics_toolkit.sql_explorer.statements import build_execution_plan
from openpyxl import load_workbook

from tests.sql._support.fakes import FakeDbapiConnection
from tests.sql.explorer.exports import ExportSession, _wait_for
from tests.sql.explorer.journal import records
from tests.sql.explorer.runtime import _session

read_module = importlib.import_module("analytics_toolkit.sql.dml.io.read_sql")
stream_module = importlib.import_module("analytics_toolkit.sql.backends.read_stream")


@pytest.mark.parametrize("output_format", ["csv", "excel"])
def test_real_session_save_all_streams_atomic_file_with_original_journal_snapshot(
    monkeypatch, tmp_path, output_format
):
    session = _session(monkeypatch, tmp_path)
    source = "-- source fragment\nselect id from source"
    plan = replace(build_execution_plan(source, "gp"), source_file="/sql/source.sql")
    state = runtime.ExplorerExportState(plan, None, True, session.database)
    session._export_state = state
    connection = FakeDbapiConnection(rows=[(1,), (2,), (3,), (4,), (5,)], description=[("id",)])
    monkeypatch.setattr(runtime.sql, "read", read_module.read_sql)
    monkeypatch.setattr(
        read_module, "get_sql_connection", lambda _key: observed_connection(connection)
    )
    monkeypatch.setattr(stream_module, "READ_PAGE_SIZE", 2)
    monkeypatch.setattr(
        session, "_result_dataframe", lambda _result: pytest.fail("No complete dataframe output")
    )
    monkeypatch.setattr(
        read_module, "_read_backend", lambda *_a, **_k: pytest.fail("No full-result collector")
    )
    destination = tmp_path / ("result.csv" if output_format == "csv" else "result.xlsx")
    session.export_to_file(destination, output_format=output_format)
    if output_format == "csv":
        assert destination.read_text() == "id\n1\n2\n3\n4\n5\n"
    else:
        workbook = load_workbook(destination, read_only=True)
        try:
            assert list(workbook.active.values) == [("id",), (1,), (2,), (3,), (4,), (5,)]
        finally:
            workbook.close()
    assert len(connection.executed) == 1
    assert "LIMIT 201" not in connection.executed[0]
    assert "sql_explorer export=" in connection.executed[0]
    record = records(session.journal, "gp")[0]
    assert record["origin"] == "export"
    assert record["user_sql"] == source
    assert record["source_file"] == "/sql/source.sql"
    assert record["outcome"] == "completed"
    assert len(record["submissions"]) == 1
    assert session._export_state is state
    assert state.dataframe is None
    assert session.active_query_label is None
    assert session.active_query is None
    assert session.last_query.state == "completed"


def test_save_all_captures_original_database_and_uses_count_metadata(monkeypatch, tmp_path):
    session = _session(monkeypatch, tmp_path)
    plan = build_execution_plan("select value from sample", "gp")
    selected = runtime.DatabaseSelection("warehouse", "gp")
    session._export_state = runtime.ExplorerExportState(plan, None, True, selected)
    session.database = runtime.DatabaseSelection("other", "trino")
    calls = []

    def export(db_key, query, **options):
        calls.append((db_key, query, options))
        assert session._active_database is selected
        assert session.active_query_label == options["query_label"]
        return SqlOperationResult(rows=10_000, metadata=SqlOperationMetadata(read_rows=10_000))

    monkeypatch.setattr(runtime.sql, "read", export)
    target = tmp_path / "result.csv"
    session.export_to_file(target, output_format="csv")
    assert len(calls) == 1
    alias, query, options = calls[0]
    assert alias == "warehouse"
    assert query == plan.full_execution_sql
    assert options == {
        "retry_cnt": 1,
        "timeout_increment": 0,
        "query_label": session.last_query.label,
        "return_metadata": True,
        "export_only": True,
        "to_csv": str(target),
    }
    assert session._active_database is None
    assert not records(session.journal, "other")


def test_cached_export_keeps_snapshot_copy_without_reexecuting_sql(monkeypatch, tmp_path):
    session = _session(monkeypatch, tmp_path)
    cached = pd.DataFrame({"value": [1, 2]})
    session._export_state = runtime.ExplorerExportState(
        build_execution_plan("select value", "gp"), cached, True, session.database
    )
    monkeypatch.setattr(
        runtime.sql, "read", lambda *_a, **_k: pytest.fail("Do not rerun cached SQL")
    )
    snapshot = session.export_dataframe()
    snapshot.iloc[0, 0] = 99
    target = tmp_path / "result.csv"
    session.export_to_file(target, output_format="csv")
    assert target.read_text() == "value\n1\n2\n"
    assert cached.value.tolist() == [1, 2]
    assert records(session.journal, "gp") == []


@pytest.mark.parametrize(
    "query",
    [
        "show search_path",
        "explain select 1",
        "insert into target values (1) returning id",
        "with changed as (delete from target returning id) select id from changed",
    ],
)
def test_ineligible_result_commands_choose_original_path_before_execution(
    monkeypatch, tmp_path, query
):
    session = _session(monkeypatch, tmp_path)
    plan = build_execution_plan(query, "gp")
    session._export_state = runtime.ExplorerExportState(plan, None, True)
    submissions = []

    def read(_key, statement, **options):
        submissions.append(statement)
        assert "export_only" not in options
        return pd.DataFrame({"value": [1]})

    monkeypatch.setattr(runtime.sql, "read", read)
    target = tmp_path / "result.csv"
    session.export_to_file(target, output_format="csv")
    assert submissions == [plan.full_execution_sql]
    assert target.read_text() == "value\n1\n"


def test_setup_batches_keep_existing_execute_read_connection_path(monkeypatch, tmp_path):
    session = _session(monkeypatch, tmp_path)
    plan = build_execution_plan("create temp table x(a int); select * from x", "gp")
    session._export_state = runtime.ExplorerExportState(plan, None, True)
    calls = []

    def execute_read(_key, query, **options):
        calls.append(query)
        assert "export_only" not in options
        assert "row_limit" not in options
        return pd.DataFrame({"value": [1]})

    monkeypatch.setattr(runtime.sql, "execute_read", execute_read)
    monkeypatch.setattr(
        runtime.sql, "read", lambda *_a, **_k: pytest.fail("Do not split setup SQL")
    )
    session.export_to_file(tmp_path / "result.csv", output_format="csv")
    assert calls == [plan.full_execution_sql]


@pytest.mark.parametrize("cancelled", [False, True])
def test_stream_failure_never_reexecutes_and_preserves_atomic_destination(
    monkeypatch, tmp_path, cancelled
):
    session = _session(monkeypatch, tmp_path)
    session._export_state = runtime.ExplorerExportState(
        build_execution_plan("select value", "gp"), None, True
    )
    target = tmp_path / "result.csv"
    target.write_text("original\n")
    calls = []

    def batches(_connection, _query):
        calls.append(True)
        yield ReadColumnResult(("value",), ([],), 0)
        yield ReadColumnResult(("value",), ([1],), 1)
        if cancelled:
            message = "cancelled export"
            raise AsyncSqlCancelled(message)
        message = "failed export"
        raise OSError(message)

    monkeypatch.setattr(get_backend_adapter("gp"), "iter_read_columns", batches)
    monkeypatch.setattr(runtime.sql, "read", read_module.read_sql)
    monkeypatch.setattr(read_module, "get_sql_connection", lambda _key: FakeDbapiConnection())
    monkeypatch.setattr(
        session, "export_dataframe", lambda: pytest.fail("Never retry through legacy export")
    )
    with pytest.raises(AsyncSqlCancelled if cancelled else OSError):
        session.export_to_file(target, output_format="csv")
    assert calls == [True]
    assert target.read_text() == "original\n"
    assert list(tmp_path.glob(".result.csv.*")) == []
    outcome = "cancelled" if cancelled else "failed"
    assert session.last_query.state == outcome
    assert records(session.journal, "gp")[0]["outcome"] == outcome
    assert session.active_query_label is None
    assert session._cancellation_requested_for is None


@pytest.mark.parametrize("outcome", ["completed", "cancelled", "failed"])
def test_worker_uses_file_capability_and_finishes_errors(monkeypatch, tmp_path, outcome):
    class FileSession(ExportSession):
        def __init__(self):
            super().__init__(pd.DataFrame({"value": [1]}), truncated=True)
            self.calls = []

        def export_to_file(self, path, *, output_format):
            self.calls.append((path, output_format))
            if outcome == "cancelled":
                message = "export cancelled"
                raise AsyncSqlCancelled(message)
            if outcome == "failed":
                message = "file export failed"
                raise OSError(message)

        def export_dataframe(self):
            pytest.fail("File-capable providers must not allocate a result dataframe")

    async def exercise():
        session = FileSession()
        app = SqlExplorerApp(session)
        errors = []
        monkeypatch.setattr(app, "show_error", lambda error, *_args: errors.append(error))
        async with app.run_test() as pilot:
            app.show_dataframe(pd.DataFrame({"value": [1]}))
            destination = tmp_path / "result.csv"
            app._write_export("csv", destination)
            await _wait_for(pilot, lambda: not app.busy)
            assert session.calls == [(destination, "csv")]
            assert bool(errors) is (outcome != "completed")
            if outcome == "cancelled":
                assert str(errors[0]) == "Export cancelled."
            elif outcome == "failed":
                assert str(errors[0]) == "file export failed"

    asyncio.run(exercise())


def test_cached_excel_file_export_keeps_dataframe_copy_and_index_policy(monkeypatch, tmp_path):
    session = _session(monkeypatch, tmp_path)
    cached = pd.DataFrame({"value": [1]})
    session._export_state = runtime.ExplorerExportState(
        build_execution_plan("select value", "gp"), cached, False
    )
    target = tmp_path / "result.xlsx"
    calls = []

    def to_excel(frame, path, *, index):
        assert frame is not cached
        pd.testing.assert_frame_equal(frame, cached)
        calls.append((path, index))

    monkeypatch.setattr(pd.DataFrame, "to_excel", to_excel)
    monkeypatch.setattr(
        runtime.sql, "read", lambda *_a, **_k: pytest.fail("Never reexecute cached SQL")
    )
    session.export_to_file(target, output_format="excel")
    assert calls == [(target, False)]


def test_stream_export_rejects_invalid_destination_before_connecting(monkeypatch, tmp_path):
    session = _session(monkeypatch, tmp_path)
    session._export_state = runtime.ExplorerExportState(
        build_execution_plan("select value", "gp"), None, True
    )
    monkeypatch.setattr(runtime.sql, "read", read_module.read_sql)
    monkeypatch.setattr(
        read_module,
        "get_sql_connection",
        lambda _key: pytest.fail("Validate destination before SQL"),
    )
    with pytest.raises(
        read_module.InvalidSqlInputError, match="destination parent must be an existing directory"
    ):
        session.export_to_file(tmp_path / "missing" / "result.csv", output_format="csv")
    assert session.last_query.state == "failed"
    assert session.active_query_label is None
    assert records(session.journal, "gp")[0]["outcome"] == "failed"
