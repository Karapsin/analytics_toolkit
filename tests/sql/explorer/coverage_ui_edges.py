"""Completion and cancellation callbacks preserve the current tab's UI state."""

from __future__ import annotations

from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from analytics_toolkit.sql.execution.cancellation import AsyncSqlCancelled
from analytics_toolkit.sql_explorer.completion import (
    CompletionContext,
    CompletionRequest,
    CompletionResult,
)
from analytics_toolkit.sql_explorer.completion_commands import SqlExplorerCompletionCommandsMixin
from analytics_toolkit.sql_explorer.query_commands import SqlExplorerQueryCommandsMixin


class Menu:
    def __init__(self, suggestions=()):
        self.suggestions = suggestions
        self.highlighted = 0
        self.user_highlight = False
        self.has_focus = False
        self.closed = False
        self.styles = SimpleNamespace(display="block")

    def selected_suggestion(self):
        return self.suggestions[self.highlighted] if self.suggestions else None

    def open(self, suggestions):
        self.suggestions = suggestions
        self.highlighted = 0
        self.user_highlight = False

    def action_close(self):
        self.closed = True
        self.suggestions = ()


class Commands(SqlExplorerCompletionCommandsMixin, SqlExplorerQueryCommandsMixin):
    def __init__(self, kind="column", prefix="id"):
        self.context = CompletionContext(
            CompletionRequest("gp", "gp", kind, prefix), 0, len(prefix), prefix, prefix
        )
        editor = SimpleNamespace(
            text=prefix,
            cursor_location=(0, len(prefix)),
            cursor_count=1,
            has_focus=True,
            selection=SimpleNamespace(is_empty=True),
        )
        self.active_workspace = SimpleNamespace(
            tab_id="one",
            is_mounted=True,
            editor=editor,
            session=SimpleNamespace(database=SimpleNamespace(connection_key="gp", backend="gp")),
            completion=SimpleNamespace(
                cached=Mock(return_value=None),
                metadata_incomplete=False,
                remove_owner=Mock(),
            ),
            completion_menu=Menu(),
            completion_context=self.context,
            completion_requested_text=editor.text,
            completion_cursor=editor.cursor_location,
            completion_epoch=0,
            completion_catalog_scope=None,
            completion_candidates=(),
            completion_candidate_details={},
            completion_menu_scope=None,
            completion_rank_generation=0,
            completion_rank_pending=False,
            completion_automatic=True,
            completion_loading_notice=None,
            metadata_incomplete_notice=False,
            metadata_notice_text=None,
            busy=False,
            running_job_id=None,
            operation_database=None,
            cancelling=False,
            exit_after_cancel=False,
            closing=False,
        )
        self._workspaces = {"one": self.active_workspace}
        self._active_tab_id = "one"
        self._exit_requested = False
        self._connections_restart = None
        self.screen_stack = [object()]
        self._set_notice = Mock()
        self._update_status = Mock()
        self._position_completion = Mock()
        self._stop_automatic_completion = Mock()
        self._automatic_completion_allowed = Mock(return_value=True)
        self._suppress_quoted_keyword = Mock(return_value=False)
        self._completion_at_cursor = Mock(side_effect=lambda workspace: self.context)
        self.call_after_refresh = Mock()
        self.call_from_thread = Mock()
        self.show_error = Mock()


def test_orphaned_metadata_error_and_wrong_connection_replacement_do_not_touch_tab():
    app = Commands()
    workspace = app.active_workspace
    original = workspace.completion
    app._post_metadata = Mock()
    app._metadata_error_from_thread = Mock()
    app._metadata_state_from_thread("one", original, None, ValueError("unscoped"))
    app._post_metadata.assert_not_called()
    app._metadata_error_from_thread.assert_not_called()
    app._replace_completion_coordinator("one", SimpleNamespace(connection_key="other"))
    assert workspace.completion is original
    assert not workspace.completion_menu.closed
    replacement = SimpleNamespace(
        connection_key="gp", metadata_incomplete=False, remove_owner=Mock()
    )
    app._replace_completion_coordinator("one", replacement)
    assert workspace.completion is replacement
    assert workspace.completion_menu.closed
    assert workspace.completion_requested_text is None


@pytest.mark.parametrize("callback", ["_receive_completion", "_receive_namespace"])
@pytest.mark.parametrize("unavailable", ["missing", "unmounted", "exit"])
def test_late_metadata_reply_cannot_reopen_an_unavailable_workspace(callback, unavailable):
    app = Commands()
    workspace = app.active_workspace
    workspace.completion_menu.open(("keep",))
    if unavailable == "missing":
        app._workspaces.clear()
    elif unavailable == "unmounted":
        workspace.is_mounted = False
    else:
        app._exit_requested = True
    getattr(app, callback)(CompletionResult(app.context.request, 1, ("late",)), "one", 0)
    assert workspace.completion_menu.suggestions == ("keep",)
    app._set_notice.assert_not_called()


def test_namespace_reply_cancels_loading_when_editor_lost_focus():
    app = Commands(kind="table", prefix="or")
    workspace = app.active_workspace
    workspace.editor.has_focus = False
    app._receive_namespace(CompletionResult(app.context.request, 1, ("orders",)), "one", 0)
    assert workspace.completion_requested_text is None
    workspace.completion.remove_owner.assert_called_once_with("one")


def test_namespace_reply_for_non_table_context_does_not_request_again():
    app = Commands()
    app._request_completion = Mock()
    app._receive_namespace(CompletionResult(app.context.request, 1, ("id",)), "one", 0)
    app._request_completion.assert_not_called()


def test_empty_automatic_reply_closes_menu_without_no_match_notice():
    app = Commands()
    workspace = app.active_workspace
    workspace.completion_menu.open(("old",))
    app._receive_completion(CompletionResult(app.context.request, 1, ()), "one", 0)
    assert workspace.completion_menu.closed
    app._set_notice.assert_not_called()


def test_metadata_recovery_preserves_a_newer_notice():
    app = Commands()
    workspace = app.active_workspace
    workspace.metadata_incomplete_notice = True
    workspace.metadata_notice_text = "Old metadata notice"
    workspace.query_one = Mock(return_value=SimpleNamespace(tooltip="File saved."))
    app._receive_metadata_complete("one", workspace.completion)
    assert not workspace.metadata_incomplete_notice
    assert workspace.metadata_notice_text is None
    app._set_notice.assert_not_called()


def test_empty_cached_columns_do_not_schedule_or_open_completion():
    app = Commands()
    workspace = app.active_workspace
    workspace.completion.cached.return_value = ()
    workspace.completion.enqueue = Mock()
    app._open_completion = Mock()
    assert app._request_metadata_completion(app.context, workspace)
    workspace.completion.enqueue.assert_not_called()
    app._open_completion.assert_not_called()


def test_reranked_menu_keeps_the_user_selected_candidate():
    app = Commands()
    workspace = app.active_workspace
    menu = workspace.completion_menu
    menu.open(("other", "id"))
    menu.highlighted = 1
    menu.user_highlight = True
    workspace.completion_menu_scope = app.context.request.scope
    app._open_completion(app.context, ("id", "other"), accept_single=False, rank=False)
    assert menu.selected_suggestion() == "id"
    assert menu.highlighted == 0
    assert menu.user_highlight


def test_stale_menu_candidate_cannot_be_inserted_after_eligibility_changes():
    app = Commands()
    workspace = app.active_workspace
    workspace.completion_menu.open(("removed",))
    workspace.completion_candidates = ("id", "other")
    app._insert_completion = Mock()
    app._accept_completion(workspace)
    assert workspace.completion_menu.closed
    app._insert_completion.assert_not_called()
    assert workspace.editor.text == "id"


def test_stored_candidate_pool_is_filtered_before_acceptance():
    app = Commands(kind="table", prefix="or")
    workspace = app.active_workspace
    workspace.completion_candidates = ("orders", "users", "original")
    assert app._acceptance_candidates(app.context, workspace) == ("orders", "original")


def test_quoted_keyword_suppression_prevents_direct_insertion():
    app = Commands(kind="keyword", prefix='"sel')
    app._suppress_quoted_keyword.return_value = True
    app._offset_to_location = Mock()
    app._insert_completion(app.context, "select")
    app._offset_to_location.assert_not_called()
    assert app.active_workspace.editor.text == '"sel'


def test_local_relation_insertion_preserves_its_rendered_identifier():
    app = Commands(kind="table", prefix="ord")
    workspace = app.active_workspace
    context = replace(app.context, local_relations=("orders",), rendered_relations=True)
    workspace.completion = None
    inserted = []

    def replace_text(value, start, end, **kwargs):
        inserted.append((value, start, end))
        return SimpleNamespace(end_location=(0, len(value)))

    workspace.editor.replace = replace_text
    app._insert_completion(context, "orders")
    assert inserted == [("orders ", (0, 0), (0, 3))]


def test_open_menu_closes_when_automatic_completion_is_no_longer_allowed():
    app = Commands()
    workspace = app.active_workspace
    workspace.completion_menu.open(("id",))
    app._automatic_completion_allowed.return_value = False
    app._refresh_open_completion(workspace)
    assert workspace.completion_menu.closed
    app._completion_at_cursor.assert_not_called()


def test_scheduled_query_prepares_its_frozen_route_before_dispatch():
    app = Commands()
    workspace = app.active_workspace
    prepared = Mock()
    workspace.session.prepare_operation = prepared
    job = SimpleNamespace(
        tab_id="one",
        job_id=7,
        database=workspace.session.database,
        plan=SimpleNamespace(route="read"),
    )
    app._query_scheduler = SimpleNamespace(take_startable=Mock(return_value=[job]))
    app._execute_in_worker = Mock()
    app._drain_query_queue()
    prepared.assert_called_once_with("run", "read", job.database)
    app._execute_in_worker.assert_called_once_with(job, workspace.session)
    assert workspace.query_state == "running"
    assert workspace.running_job_id == 7


def test_worker_interruption_is_delivered_as_cancelled_query():
    app = Commands()
    job = SimpleNamespace(plan=object(), database=object())
    session = SimpleNamespace(execute=Mock(side_effect=AsyncSqlCancelled()))
    app._finish_query_job = Mock()
    SqlExplorerQueryCommandsMixin._execute_in_worker.__wrapped__(app, job, session)
    callback, received_job, result, error = app.call_from_thread.call_args.args
    assert callback is app._finish_query_job
    assert received_job is job
    assert result is None
    assert str(error) == "Query cancelled."


def test_cancel_request_captures_and_keeps_the_operation_identity():
    app = Commands()
    workspace = app.active_workspace
    workspace.busy = True
    request = SimpleNamespace(label="current")
    workspace.session.capture_cancel_request = Mock(return_value=request)
    workspace.session.active_query_label = "current"
    workspace.session.last_query = None
    app._query_scheduler = SimpleNamespace(remove_pending_tab=Mock(return_value=None))
    app._cancel_in_worker = Mock()
    app._request_cancel(workspace=workspace)
    app._cancel_in_worker.assert_called_once_with("one", workspace.session, request)
    app._finish_cancel_for("one", SimpleNamespace(status="Cancelled."), request)
    app._set_notice.assert_called_with("Cancelled.", workspace)
    error = RuntimeError("cancellation failed")
    app._finish_cancel_error_for("one", error, request)
    assert not workspace.cancelling
    assert workspace.query_state == "running"
    app.show_error.assert_called_once_with(error, workspace)
