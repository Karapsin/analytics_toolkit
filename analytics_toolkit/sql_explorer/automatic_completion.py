"""Debounce editor-driven completion without inserting text or reopening dismissals."""

# ruff: noqa: SLF001 -- application mixin shares tab-owned editor state.

from __future__ import annotations

from typing import TYPE_CHECKING, Any, cast

from .editor_actions import code_context

if TYPE_CHECKING:
    from .editor import SqlEditor
    from .workspace import SqlExplorerWorkspace


class SqlExplorerAutomaticCompletionMixin:
    def _complete_select_shortcut(self, editor: SqlEditor) -> bool:
        app = cast("Any", self)
        if not editor.select_shortcut():
            return False
        workspace = app.active_workspace
        workspace.completion_menu.action_close()
        row, column = editor.cursor_location
        if workspace.session.database.backend == "trino" and editor.document[row][:column].endswith(
            "from "
        ):
            app._request_catalog_completion(workspace)
        return True

    def _request_catalog_completion(self, workspace: SqlExplorerWorkspace) -> None:
        app = cast("Any", self)
        workspace.completion_catalog_scope = app._completion_at_cursor(workspace).request.scope
        app._request_completion(workspace, automatic=True)

    def _stop_automatic_completion(self, workspace: SqlExplorerWorkspace) -> None:
        workspace.completion_auto_generation += 1
        timer = workspace.completion_auto_timer
        workspace.completion_auto_timer = None
        if timer is not None:
            timer.stop()

    def _queue_automatic_completion(self, workspace: SqlExplorerWorkspace) -> None:
        app = cast("Any", self)
        editor = workspace.editor
        signature = (editor.text, editor.cursor_location)
        if signature != workspace.completion_auto_signature:
            workspace.completion_dismissed_signature = None
            workspace.completion_auto_handled_signature = None
            app._stop_automatic_completion(workspace)
        workspace.completion_auto_signature = signature
        if (
            workspace.completion_requested_text == editor.text
            and workspace.completion_cursor == editor.cursor_location
        ):
            return
        if signature == workspace.completion_auto_handled_signature:
            return
        if (
            signature == workspace.completion_auto_signature
            and workspace.completion_auto_timer is not None
        ):
            return
        app._stop_automatic_completion(workspace)
        if (
            not workspace.session.settings.aggressive_autocomplete
            or signature == workspace.completion_dismissed_signature
            or not editor.has_focus
            or len(app.screen_stack) > 1
            or editor.cursor_count != 1
            or not editor.selection.is_empty
        ):
            return

        generation = workspace.completion_auto_generation

        def request() -> None:
            if workspace.completion_auto_generation != generation:
                return
            workspace.completion_auto_timer = None
            if (
                app._exit_requested
                or not workspace.is_mounted
                or workspace is not app.active_workspace
                or not editor.has_focus
                or len(app.screen_stack) > 1
                or not workspace.session.settings.aggressive_autocomplete
                or (editor.text, editor.cursor_location) != signature
                or signature == workspace.completion_dismissed_signature
            ):
                return
            app._request_completion(workspace, automatic=True)

        workspace.completion_auto_timer = app.set_timer(0.12, request)

    def _automatic_completion_allowed(self, workspace: SqlExplorerWorkspace) -> bool:
        app = cast("Any", self)
        editor = workspace.editor
        if editor.cursor_count != 1 or not editor.selection.is_empty:
            return False
        row, column = editor.cursor_location
        lines = editor.text.splitlines(keepends=True)
        offset = sum(map(len, lines[:row])) + column
        if code_context(editor.text, offset):
            return True
        # Quoted relation/column identifiers are valid completion targets. The
        # scope parser rejects comments and string literals before this check.
        return bool(app._completion_at_cursor(workspace).request.kind != "keyword")

    def _dismiss_completion(self, workspace: SqlExplorerWorkspace) -> None:
        workspace.completion_catalog_scope = None
        workspace.completion_dismissed_signature = (
            workspace.editor.text,
            workspace.editor.cursor_location,
        )
        workspace.completion_auto_signature = workspace.completion_dismissed_signature
        workspace.completion_menu.action_close()

    def _chain_namespace_completion(
        self,
        workspace: SqlExplorerWorkspace,
        expected: tuple[str, tuple[int, int]],
    ) -> None:
        app = cast("Any", self)
        if (
            not workspace.is_mounted
            or workspace is not app.active_workspace
            or not workspace.editor.has_focus
            or (workspace.editor.text, workspace.editor.cursor_location) != expected
            or expected == workspace.completion_dismissed_signature
        ):
            return
        # Explicitly accepted namespace completion continues even if implicit
        # popups are disabled. Keep the next level editable, even for one name.
        workspace.completion_auto_signature = expected
        app._request_completion(workspace, automatic=True)
