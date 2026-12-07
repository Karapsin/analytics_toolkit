"""Stop and export scheduling stay attached to the operation captured by the UI."""

from __future__ import annotations

import importlib
from threading import Event, Thread
from types import SimpleNamespace

import pandas as pd
import pytest
from analytics_toolkit.sql.execution.cancellation import AsyncSqlCancelled
from analytics_toolkit.sql.execution.observation import observed_connection
from analytics_toolkit.sql_explorer import runtime
from analytics_toolkit.sql_explorer.exports import SqlExplorerExportCommandsMixin
from analytics_toolkit.sql_explorer.query_commands import SqlExplorerQueryCommandsMixin
from analytics_toolkit.sql_explorer.statements import build_execution_plan

from tests.sql._support.gp_stream_cursor import Connection
from tests.sql.explorer.journal import records
from tests.sql.explorer.runtime import _session

read_module = importlib.import_module("analytics_toolkit.sql.dml.io.read_sql")


def test_stop_before_worker_start_prevents_sql_submission(monkeypatch, tmp_path):
    session = _session(monkeypatch, tmp_path)
    plan = build_execution_plan("select 1", "gp")
    reserved = session.prepare_operation("run", plan.route, session.database)
    assert session.capture_cancel_request() is reserved
    monkeypatch.setattr(runtime.sql, "read", lambda *_a, **_k: pytest.fail("Already stopped"))
    with pytest.raises(AsyncSqlCancelled):
        session.execute(plan)
    assert session.last_query.label == reserved.label
    assert session.last_query.state == "cancelled"
    assert session.active_query is None


def test_delayed_stop_uses_saved_label_database_and_never_changes_new_operation(
    monkeypatch, tmp_path
):
    session = _session(monkeypatch, tmp_path)
    plan = build_execution_plan("select 1", "gp")
    original_database = session.database
    old = session.prepare_operation("run", plan.route, original_database)
    session.capture_cancel_request()
    new_database = runtime.DatabaseSelection("other", "gp")
    current = session.prepare_operation("run", plan.route, new_database)
    seen = []

    def show(alias, **_options):
        seen.append(alias)
        return pd.DataFrame({"query_id": [1, 2], "query": [old.label, current.label]})

    def cancel(alias, ids, **_options):
        seen.append((alias, ids))
        return pd.DataFrame({"cancelled": [True]})

    monkeypatch.setattr(runtime.sql, "show_queries", show)
    monkeypatch.setattr(runtime.sql, "cancel_queries", cancel)
    result = session.cancel_active(old)
    assert result.cancelled_queries == 1
    assert seen == [(original_database.connection_key), (original_database.connection_key, [1])]
    assert session.active_query.label == current.label
    assert session.active_query.state == "running"
    assert not current.scope.cancelled
    assert session._cancellation_requested_for is None


@pytest.mark.parametrize("operation", ["run", "export"])
def test_stop_cancels_unlabelled_named_fetch_and_records_cancelled_result(
    monkeypatch, tmp_path, operation
):
    session = _session(monkeypatch, tmp_path)
    connection = Connection()
    connection.close = lambda: None
    fetching = Event()
    interrupted = Event()
    failures = []
    target = tmp_path / "result.csv"
    target.write_text("original\n")
    plan = build_execution_plan("select id", "gp")
    session._export_state = runtime.ExplorerExportState(plan, None, True, session.database)
    original_cursor = connection.cursor

    def cursor(*args, **kwargs):
        result = original_cursor(*args, **kwargs)
        original_fetch = result.fetchmany

        def fetch(size):
            if size == 0:
                return original_fetch(size)
            fetching.set()
            assert interrupted.wait(5)
            message = "cancelled unlabelled FETCH"
            raise RuntimeError(message)

        result.fetchmany = fetch
        return result

    connection.cursor = cursor
    connection.cancel = interrupted.set
    monkeypatch.setattr(runtime.sql, "read", read_module.read_sql)
    monkeypatch.setattr(
        read_module, "get_sql_connection", lambda _key: observed_connection(connection)
    )
    monkeypatch.setattr(runtime, "_CANCEL_LOOKUP_ATTEMPTS", 1)
    monkeypatch.setattr(runtime.sql, "show_queries", lambda *_a, **_k: pd.DataFrame())

    def run():
        try:
            if operation == "run":
                session.execute(plan)
            else:
                session.export_to_file(target, output_format="csv")
        except BaseException as error:  # noqa: BLE001 -- preserve cross-thread failure.
            failures.append(error)

    worker = Thread(target=run)
    worker.start()
    assert fetching.wait(5)
    session.cancel_active(session.capture_cancel_request())
    worker.join(5)
    assert not worker.is_alive()
    assert len(failures) == 1
    assert session.last_query.state == "cancelled"
    assert connection.cursors[0].closed
    assert target.read_text() == "original\n"
    action = next(item for item in records(session.journal, "gp") if item["origin"] != "cancel")
    assert action["submissions"][0]["outcome"] == "cancelled"


def test_stop_during_export_serialization_prevents_destination_publication(monkeypatch, tmp_path):
    export_module = importlib.import_module("analytics_toolkit.sql.dml.io.read_exports")
    session = _session(monkeypatch, tmp_path)
    plan = build_execution_plan("select id", "gp")
    session._export_state = runtime.ExplorerExportState(plan, None, True, session.database)
    target = tmp_path / "result.csv"
    target.write_text("original\n")
    writing = Event()
    finish_write = Event()
    failures = []

    def write(_batches, temporary, _target):
        temporary.write_text("new output\n")
        writing.set()
        assert finish_write.wait(5)
        return 1

    monkeypatch.setattr(export_module, "_csv", write)
    monkeypatch.setattr(runtime.sql, "read", read_module.read_sql)
    monkeypatch.setattr(
        read_module, "get_sql_connection", lambda _key: SimpleNamespace(close=lambda: None)
    )
    monkeypatch.setattr(runtime, "_CANCEL_LOOKUP_ATTEMPTS", 1)
    monkeypatch.setattr(runtime.sql, "show_queries", lambda *_a, **_k: pd.DataFrame())

    def run():
        try:
            session.export_to_file(target, output_format="csv")
        except BaseException as error:  # noqa: BLE001 -- preserve cross-thread failure.
            failures.append(error)

    worker = Thread(target=run)
    worker.start()
    assert writing.wait(5)
    session.cancel_active(session.capture_cancel_request())
    finish_write.set()
    worker.join(5)
    assert not worker.is_alive()
    assert len(failures) == 1
    assert isinstance(failures[0], AsyncSqlCancelled)
    assert session.last_query.state == "cancelled"
    assert target.read_text() == "original\n"
    assert not list(tmp_path.glob(".atk-export-*"))


@pytest.mark.parametrize("blocked", [False, True])
def test_export_busy_reservation_uses_saved_result_database(monkeypatch, tmp_path, blocked):
    session = _session(monkeypatch, tmp_path)
    original_database = session.database
    plan = build_execution_plan("select 1", "gp")
    session._export_state = runtime.ExplorerExportState(plan, None, True, original_database)
    session.database = runtime.DatabaseSelection("other", "trino")
    workspace = SimpleNamespace(tab_id="tab", session=session, busy=False)
    checked = []
    workers = []
    app = SimpleNamespace(
        _workspaces={"tab": workspace},
        _active_tab_id="tab",
        _database_is_busy=lambda alias: checked.append(alias) or blocked,
        _set_notice=lambda *_args: None,
        _update_status=lambda *_args: None,
        _export_in_worker=lambda *args: workers.append(args),
    )
    target = tmp_path / "result.csv"
    SqlExplorerExportCommandsMixin._write_export(app, "csv", target)
    assert checked == [original_database.connection_key]
    assert workspace.busy is (not blocked)
    if not blocked:
        assert workspace.operation_database is original_database
        assert session._operation.database is original_database
        assert workers == [("csv", target, "tab", session)]
    else:
        assert not workers


@pytest.mark.parametrize("failed", [False, True])
def test_closing_export_drains_waiting_queries_before_exit(failed, tmp_path):
    events = []
    workspace = SimpleNamespace(
        tab_id="tab", closing=True, reset_query_state=lambda: events.append("reset")
    )
    app = SimpleNamespace(
        _workspaces={"tab": workspace},
        _active_tab_id="tab",
        _remove_workspace=lambda _tab: events.append("remove"),
        _drain_query_queue=lambda: events.append("drain"),
        _finish_exit_if_ready=lambda: events.append("exit"),
    )
    if failed:
        SqlExplorerExportCommandsMixin._finish_export_error(app, OSError("failed"))
    else:
        SqlExplorerExportCommandsMixin._finish_export(app, tmp_path / "result.csv")
    assert events == ["reset", "remove", "drain", "exit"]


@pytest.mark.parametrize("failed", [False, True])
def test_stale_stop_callback_cannot_change_new_operation_ui(failed):
    workspace = SimpleNamespace(
        session=SimpleNamespace(active_query_label="new", last_query=None), cancelling=False
    )
    app = SimpleNamespace(_workspaces={"tab": workspace})
    request = SimpleNamespace(label="old")
    if failed:
        SqlExplorerQueryCommandsMixin._finish_cancel_error_for(
            app, "tab", OSError("old cancellation failed"), request
        )
    else:
        SqlExplorerQueryCommandsMixin._finish_cancel_for(app, "tab", None, request)
    assert workspace.cancelling is False
