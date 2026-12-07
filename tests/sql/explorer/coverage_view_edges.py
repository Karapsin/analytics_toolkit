"""View callbacks preserve selection, cached results and newer operation ownership."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import Mock

import pandas as pd
import pytest
from analytics_toolkit.sql_explorer import runtime, workspace
from analytics_toolkit.sql_explorer.automatic_completion import SqlExplorerAutomaticCompletionMixin
from analytics_toolkit.sql_explorer.column_completion import projection_context
from analytics_toolkit.sql_explorer.completion import CompletionContext, CompletionRequest
from analytics_toolkit.sql_explorer.completion_ranking import schedule_ranking
from analytics_toolkit.sql_explorer.editor import SqlEditor
from analytics_toolkit.sql_explorer.exports import SqlExplorerExportCommandsMixin
from analytics_toolkit.sql_explorer.statements import ExecutionRoute, build_execution_plan
from analytics_toolkit.sql_explorer.widgets import CompletionMenu


@pytest.fixture
def session(monkeypatch, tmp_path):
    monkeypatch.setattr(
        runtime, "validate_database", lambda key: runtime.DatabaseSelection(key, "gp")
    )
    return runtime.ExplorerSession("gp", settings_path=tmp_path / "settings.json")


@pytest.mark.parametrize(("count", "empty"), [(2, True), (1, False)])
def test_automatic_completion_rejects_multiple_cursors_and_active_selection(count, empty):
    editor = SimpleNamespace(cursor_count=count, selection=SimpleNamespace(is_empty=empty))
    app = SimpleNamespace(_completion_at_cursor=Mock())
    assert not SqlExplorerAutomaticCompletionMixin._automatic_completion_allowed(
        app, SimpleNamespace(editor=editor)
    )
    app._completion_at_cursor.assert_not_called()


def test_limit_expression_is_not_a_column_completion_scope():
    text = "SELECT id FROM orders LIMIT lim"
    assert projection_context(text, text.index("lim"), len(text), "gp") is None


def test_delayed_focus_of_inactive_editor_does_not_rearm_completion(monkeypatch):
    inactive = SimpleNamespace(completion_auto_handled_signature=("old", (0, 3)))
    app = SimpleNamespace(active_workspace=object(), _queue_automatic_completion=Mock())
    editor = SimpleNamespace(app=app, call_after_refresh=Mock())
    monkeypatch.setattr(workspace, "workspace_for", lambda editor: inactive)
    SqlEditor.on_focus(editor)
    editor.call_after_refresh.assert_not_called()
    assert inactive.completion_auto_handled_signature == ("old", (0, 3))


def test_menu_dismissal_is_sent_to_its_owning_workspace(monkeypatch):
    owner = object()
    app = SimpleNamespace(_dismiss_completion=Mock())
    menu = SimpleNamespace(app=app)
    monkeypatch.setattr(workspace, "workspace_for", lambda widget: owner)
    CompletionMenu.action_dismiss(menu)
    app._dismiss_completion.assert_called_once_with(owner)


def test_export_of_cached_frame_does_not_prepare_a_new_database_operation(tmp_path):
    database = runtime.DatabaseSelection("gp", "gp")
    plan = build_execution_plan("SELECT id FROM orders", "gp")
    state = runtime.ExplorerExportState(plan, pd.DataFrame({"id": [1]}), False, database)
    session = SimpleNamespace(
        database=database,
        _export_state=state,
        prepare_operation=Mock(),
        export_state=Mock(return_value=state),
    )
    owner = SimpleNamespace(tab_id="one", session=session)
    app = SimpleNamespace(
        _workspaces={"one": owner},
        _active_tab_id="one",
        _database_is_busy=Mock(return_value=False),
        _set_notice=Mock(),
        _update_status=Mock(),
        _export_in_worker=Mock(),
    )
    path = tmp_path / "result.csv"
    SqlExplorerExportCommandsMixin._write_export(app, "csv", path)
    session.prepare_operation.assert_not_called()
    app._export_in_worker.assert_called_once_with("csv", path, "one", session)
    assert owner.operation_database is database
    assert owner.query_state == "running"


@pytest.mark.parametrize("exporting", [False, True])
def test_finished_operation_does_not_clear_a_newer_prepared_operation(
    session, monkeypatch, exporting
):
    plan = build_execution_plan("SELECT id FROM orders", "gp")
    newer = []

    def complete(*args):
        newer.append(session.prepare_operation("run", ExecutionRoute.READ, session.database))
        return pd.DataFrame({"id": [1]})

    if exporting:
        monkeypatch.setattr(session, "_invoke_export_operation", complete)
        state = runtime.ExplorerExportState(plan, None, True, session.database)
        result = session._export_dataframe(state=state)
        assert result["id"].tolist() == [1]
    else:
        monkeypatch.setattr(session, "_invoke_operation", complete)
        result = session._execute(plan)
        assert result.dataframe["id"].tolist() == [1]
    assert session._operation is newer[0]
    assert session.active_query_label == newer[0].label
    assert session.active_query.label == newer[0].label


def test_capture_cancel_does_not_change_an_unrelated_active_query(session):
    prepared = session.prepare_operation("run", ExecutionRoute.READ, session.database)
    unrelated = runtime.ExplorerQueryState("newer", ExecutionRoute.READ, 1.0, None, "running")
    session.active_query = unrelated
    assert session.capture_cancel_request() is prepared
    assert prepared.scope.cancelled
    assert session.active_query is unrelated
    assert session._cancellation_requested_for == prepared.label


def test_failed_old_cancellation_preserves_newer_cancellation_marker(session, monkeypatch):
    old_label, new_label = "sql_explorer run=old", "sql_explorer run=new"
    session.active_query_label = old_label
    session.active_query = runtime.ExplorerQueryState(
        old_label, ExecutionRoute.READ, 1.0, None, "running"
    )
    monkeypatch.setattr(
        runtime.sql,
        "show_queries",
        lambda *args, **kwargs: pd.DataFrame({"query": [old_label], "query_id": [7]}),
    )

    def fail(*args, **kwargs):
        session._cancellation_requested_for = new_label
        session.active_query_label = new_label
        session.active_query = runtime.ExplorerQueryState(
            new_label, ExecutionRoute.READ, 2.0, None, "cancelling"
        )
        message = "old cancellation failed"
        raise RuntimeError(message)

    monkeypatch.setattr(runtime.sql, "cancel_queries", fail)
    with pytest.raises(RuntimeError, match="old cancellation failed"):
        session._cancel_active(query_label=old_label)
    assert session._cancellation_requested_for == new_label
    assert session.active_query.label == new_label
    assert session.active_query.state == "cancelling"


def test_async_ranking_without_candidate_details_reopens_the_current_menu():
    class Ranker:
        discovery = SimpleNamespace(store=object())

        def rank(self, request, values, **kwargs):
            assert kwargs == {"namespace": False}
            return tuple(reversed(values))

    owner = Ranker()
    editor = SimpleNamespace(text="o", cursor_location=(0, 1), has_focus=True)
    tab = SimpleNamespace(
        editor=editor,
        completion=owner,
        tab_id="one",
        is_mounted=True,
        completion_epoch=3,
        completion_rank_generation=0,
        completion_rank_pending=False,
    )
    app = SimpleNamespace(
        active_workspace=tab,
        _exit_requested=False,
        screen_stack=[object()],
        _open_completion=Mock(),
        _post_metadata=lambda callback, values: callback(values),
        run_worker=lambda callback, **kwargs: callback(),
    )
    context = CompletionContext(CompletionRequest("gp", "gp", "table", "o"), 0, 1, "o", "o")
    assert schedule_ranking(
        app, tab, context, ("orders", "other"), (owner.rank, {"namespace": False})
    )
    app._open_completion.assert_called_once_with(
        context, ("other", "orders"), workspace=tab, accept_single=False, rank=False
    )
    assert not tab.completion_rank_pending
