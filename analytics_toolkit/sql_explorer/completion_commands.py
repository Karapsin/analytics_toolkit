"""Tab-scoped completion commands backed by per-database metadata queues."""

# ruff: noqa: SLF001

from __future__ import annotations

from contextlib import suppress
from dataclasses import replace
from threading import get_ident
from typing import TYPE_CHECKING, Any, cast

from .automatic_completion import SqlExplorerAutomaticCompletionMixin
from .completion import (
    CompletionContext,
    CompletionRequest,
    CompletionResult,
    filter_suggestions,
    keyword_suggestions,
    parse_completion_context,
    schema_completion_values,
)
from .editor_actions import completion_text
from .identifier_completion import completion_identifier_parts, quote_completion_name

if TYPE_CHECKING:
    from .workspace import SqlExplorerWorkspace


_COMPLETION_MIN_HEIGHT = 3


class SqlExplorerCompletionCommandsMixin(SqlExplorerAutomaticCompletionMixin):
    """Keep completion UI and metadata callbacks attached to their owner tab."""

    def _start_completion_coordinator(
        self,
        workspace: SqlExplorerWorkspace | None = None,
    ) -> None:
        app = cast("Any", self)
        if app._exit_requested:
            return
        workspace = workspace or app.active_workspace
        database = workspace.session.database
        workspace.completion = app._completion_pool.acquire(
            database.connection_key,
            database.backend,
            workspace.tab_id,
            on_complete=lambda: app._post_metadata(
                app._receive_metadata_complete,
                workspace.tab_id,
                app._completion_pool.coordinator_for(database.connection_key),
            ),
            on_error=lambda result, exc: app._metadata_error_from_thread(
                workspace.tab_id,
                result,
                exc,
                coordinator=app._completion_pool.coordinator_for(database.connection_key),
            ),
            on_replace=lambda coordinator: app._replace_completion_coordinator(
                workspace.tab_id, coordinator
            ),
            on_state=lambda coordinator, result, exc: app._metadata_state_from_thread(
                workspace.tab_id, coordinator, result, exc
            ),
        )

    def _metadata_state_from_thread(
        self, tab_id: str, coordinator: Any, result: CompletionResult | None, exc: Exception | None
    ) -> None:
        app = cast("Any", self)
        if exc is None:
            app._post_metadata(app._receive_metadata_complete, tab_id, coordinator)
        elif result is not None:
            app._metadata_error_from_thread(tab_id, result, exc, coordinator=coordinator)

    def _replace_completion_coordinator(self, tab_id: str, coordinator: Any) -> None:
        app = cast("Any", self)
        workspace = app._workspaces.get(tab_id)
        if (
            workspace is None
            or workspace.session.database.connection_key != coordinator.connection_key
        ):
            return
        workspace.completion = coordinator
        app._cancel_completion_request(workspace)
        workspace.completion_menu.action_close()
        app._receive_metadata_complete(tab_id, coordinator)

    def _completion_at_cursor(
        self,
        workspace: SqlExplorerWorkspace | None = None,
    ) -> CompletionContext:
        app = cast("Any", self)
        workspace = workspace or app.active_workspace
        editor = workspace.editor
        row, column = editor.cursor_location
        lines = editor.text.splitlines(keepends=True)
        offset = sum(len(line) for line in lines[:row]) + column
        coordinator = workspace.completion
        catalogs = coordinator.known_catalogs() if coordinator is not None else None
        return parse_completion_context(
            editor.text,
            offset,
            backend=workspace.session.database.backend,
            connection_key=workspace.session.database.connection_key,
            trino_catalogs=catalogs,
            allow_empty_column_prefix=workspace.completion_allow_empty_columns,
        )

    def _request_completion(
        self,
        workspace: SqlExplorerWorkspace | None = None,
        *,
        columns_only: bool = False,
        automatic: bool = False,
    ) -> bool:
        app = cast("Any", self)
        workspace = workspace or app.active_workspace
        editor = workspace.editor
        app._stop_automatic_completion(workspace)
        workspace.completion_automatic = automatic
        workspace.completion_allow_empty_columns = columns_only or automatic
        if automatic:
            workspace.completion_auto_handled_signature = (editor.text, editor.cursor_location)
        if automatic and not app._automatic_completion_allowed(workspace):
            app._cancel_completion_request(workspace)
            workspace.completion_menu.action_close()
            return False
        if not automatic:
            workspace.completion_dismissed_signature = None
        context = (
            app._completion_at_cursor(workspace)
            if not app._exit_requested and editor.cursor_count == 1 and editor.selection.is_empty
            else None
        )
        if self._suppress_quoted_keyword(context, workspace):
            return True
        if context is None or (columns_only and context.request.kind != "column"):
            app._cancel_completion_request(workspace)
            workspace.completion_allow_empty_columns = False
            return False
        if workspace.completion_catalog_scope != context.request.scope:
            workspace.completion_catalog_scope = None
        workspace.completion_requested_text = editor.text
        workspace.completion_cursor = editor.cursor_location
        workspace.completion_candidates = ()
        if context.request.kind == "keyword":
            suggestions = keyword_suggestions(context.request.prefix)
            handled = bool((context.request.prefix or automatic) and suggestions)
            if handled:
                app._open_completion(context, suggestions, workspace=workspace)
            return handled

        return self._request_metadata_completion(context, workspace)

    def _request_metadata_completion(
        self, context: CompletionContext, workspace: SqlExplorerWorkspace
    ) -> bool:
        app = cast("Any", self)
        editor = workspace.editor
        coordinator = workspace.completion
        if coordinator is None:
            return self._open_local_relations(context, workspace)
        workspace.completion_context = context
        if context.request.kind == "table":
            before = editor.text
            app._open_namespace_completion(context, workspace)
            if editor.text != before:
                return True
            if workspace.completion_catalog_scope == context.request.scope:
                return True
            if (
                context.request.backend == "trino"
                and context.request.catalog
                and context.request.schema is None
            ):
                return True
        cached = coordinator.cached(context.request)
        if cached is not None:
            if context.local_relations:
                app._open_local_relations(context, workspace)
            elif cached:
                workspace.completion_candidates = ()
                app._open_completion(context, cached, workspace=workspace)
            return True
        tab_id = workspace.tab_id
        epoch = workspace.completion_epoch
        notice = f"Loading matching {context.request.kind} names..."
        if not workspace.completion_automatic:
            workspace.completion_loading_notice = notice
            app._set_notice(notice, workspace)
        coordinator.enqueue(
            replace(
                context.request,
                prefix=context.request.prefix if context.request.kind == "table" else "",
            ),
            on_success=lambda result: app._completion_from_thread(tab_id, result, epoch),
            on_error=lambda result, exc: app._metadata_error_from_thread(
                tab_id,
                result,
                exc,
                epoch,
                coordinator,
            ),
            owner_id=tab_id,
        )
        return True

    @staticmethod
    def _suppress_quoted_keyword(
        context: CompletionContext | None, workspace: SqlExplorerWorkspace
    ) -> bool:
        if (
            context is None
            or context.request.kind != "keyword"
            or not context.request.prefix.startswith(('"', "`"))
        ):
            return False
        workspace.completion_menu.action_close()
        return True

    def _open_namespace_completion(
        self,
        context: CompletionContext,
        workspace: SqlExplorerWorkspace | None = None,
        *,
        accept_single: bool = True,
    ) -> bool:
        app = cast("Any", self)
        workspace = workspace or app.active_workspace
        coordinator = workspace.completion
        if coordinator is None:
            return False
        request = context.request
        values: tuple[str, ...] | None
        if request.backend == "trino" and request.catalog is None:
            values = coordinator.known_catalogs()
            if values is None:
                tab_id = workspace.tab_id
                epoch = workspace.completion_epoch
                coordinator.enqueue(
                    CompletionRequest(
                        request.connection_key,
                        request.backend,
                        "catalog",
                        "",
                        context="startup",
                    ),
                    on_success=lambda result: app._namespace_from_thread(tab_id, result, epoch),
                    on_error=lambda result, exc: app._metadata_error_from_thread(
                        tab_id, result, exc, epoch, coordinator
                    ),
                    owner_id=tab_id,
                )
        elif request.backend == "trino" and request.schema is None:
            values = schema_completion_values(coordinator.cached_schemas(request.catalog))
            if values is None:
                tab_id = workspace.tab_id
                epoch = workspace.completion_epoch
                coordinator.enqueue_schemas(
                    catalog=request.catalog,
                    on_success=lambda result: app._namespace_from_thread(tab_id, result, epoch),
                    on_error=lambda result, exc: app._metadata_error_from_thread(
                        tab_id, result, exc, epoch, coordinator
                    ),
                    owner_id=tab_id,
                )
        elif request.schema is None:
            values = schema_completion_values(coordinator.cached_schemas(None))
            if values is None:
                tab_id = workspace.tab_id
                epoch = workspace.completion_epoch
                coordinator.enqueue_schemas(
                    on_success=lambda result: app._namespace_from_thread(tab_id, result, epoch),
                    on_error=lambda result, exc: app._metadata_error_from_thread(
                        tab_id,
                        result,
                        exc,
                        epoch,
                        coordinator,
                    ),
                    owner_id=tab_id,
                )
        else:
            values = None
        if context.local_relations:
            return self._open_local_relations(context, workspace, accept_single=False)
        suggestions = filter_suggestions(values or (), request.prefix)
        if suggestions:
            workspace.completion_candidates = values or ()
            app._open_completion(
                replace(context, namespace=True),
                suggestions,
                workspace=workspace,
                accept_single=accept_single,
            )
            return True
        return values is None

    def _local_relation_candidates(
        self, context: CompletionContext, workspace: SqlExplorerWorkspace
    ) -> tuple[str, ...]:
        """Merge SQL-rendered identifiers while filtering each raw identity."""
        coordinator = workspace.completion
        request = context.request
        prefix = request.prefix.casefold()
        names = {
            name
            for name in context.local_relations
            if completion_identifier_parts(name, request.backend)[-1].casefold().startswith(prefix)
        }
        if coordinator is not None:
            namespaces = (
                coordinator.known_catalogs()
                if request.backend == "trino" and request.catalog is None
                else schema_completion_values(coordinator.cached_schemas(request.catalog))
            )
            names.update(
                quote_completion_name(name, request.backend) + "."
                for name in namespaces or ()
                if name.casefold().startswith(prefix)
            )
            names.update(
                quote_completion_name(name, request.backend)
                for name in coordinator.cached(request) or ()
            )
        return tuple(sorted(names, key=str.casefold))

    def _open_local_relations(
        self,
        context: CompletionContext,
        workspace: SqlExplorerWorkspace,
        *,
        accept_single: bool = True,
    ) -> bool:
        app = cast("Any", self)
        if not context.local_relations:
            return False
        suggestions = app._local_relation_candidates(context, workspace)
        if suggestions:
            app._open_completion(
                replace(context, rendered_relations=True),
                suggestions,
                workspace=workspace,
                accept_single=accept_single,
            )
        return bool(suggestions)

    def _completion_from_thread(
        self, tab_id: str, result: CompletionResult, epoch: int | None = None
    ) -> None:
        app = cast("Any", self)
        app._post_metadata(app._receive_completion, result, tab_id, epoch)

    def _namespace_from_thread(
        self, tab_id: str, result: CompletionResult, epoch: int | None = None
    ) -> None:
        app = cast("Any", self)
        app._post_metadata(app._receive_namespace, result, tab_id, epoch)

    def _post_metadata(self, callback: Any, *args: Any) -> None:
        app = cast("Any", self)
        if get_ident() == app._thread_id:
            callback(*args)
        else:
            with suppress(RuntimeError):
                app.call_from_thread(callback, *args)

    def _metadata_error_from_thread(
        self,
        tab_id: str,
        _result: CompletionResult,
        exc: Exception,
        epoch: int | None = None,
        coordinator: Any = None,
    ) -> None:
        app = cast("Any", self)
        app._post_metadata(app._receive_metadata_error, tab_id, exc, epoch, coordinator)

    def _receive_metadata_error(
        self, tab_id: str, exc: Exception, epoch: int | None = None, coordinator: Any = None
    ) -> None:
        app = cast("Any", self)
        workspace = app._workspaces.get(tab_id)
        if (
            workspace is not None
            and (epoch is None or epoch == workspace.completion_epoch)
            and (coordinator is None or workspace.completion is coordinator)
        ):
            if (
                coordinator is not None
                and getattr(exc, "analytics_toolkit_metadata_listing_failure", False)
                and not coordinator.metadata_incomplete
            ):
                return
            app._finish_completion_loading(workspace)
            workspace.metadata_incomplete_notice = False
            workspace.metadata_notice_text = None

    def _receive_metadata_complete(self, tab_id: str, coordinator: Any = None) -> None:
        app = cast("Any", self)
        workspace = app._workspaces.get(tab_id)
        if (
            workspace is not None
            and (coordinator is None or workspace.completion is coordinator)
            and workspace.metadata_incomplete_notice
            and not getattr(workspace.completion, "metadata_incomplete", False)
        ):
            workspace.metadata_incomplete_notice = False
            notice = workspace.query_one("#notice")
            if (
                workspace.metadata_notice_text is None
                or notice.tooltip == workspace.metadata_notice_text
            ):
                app._set_notice("", workspace)
            workspace.metadata_notice_text = None

    def _receive_completion(
        self,
        result: CompletionResult,
        tab_id: str | None = None,
        epoch: int | None = None,
    ) -> None:
        app = cast("Any", self)
        workspace = app._workspaces.get(tab_id or app._active_tab_id)
        if workspace is None or len(app.screen_stack) > 1:
            return
        if (
            workspace.completion_requested_text is None
            or workspace.editor.cursor_count > 1
            or workspace.completion_cursor != workspace.editor.cursor_location
            or workspace.completion_requested_text != workspace.editor.text
            or (epoch is not None and epoch != workspace.completion_epoch)
        ):
            return
        context = app._completion_at_cursor(workspace)
        if context.request.scope != result.request.scope:
            return
        if workspace.completion_catalog_scope == context.request.scope:
            app._open_namespace_completion(context, workspace, accept_single=False)
            return
        app._finish_completion_loading(workspace)
        app._receive_metadata_complete(workspace.tab_id, workspace.completion)
        if context.local_relations and app._open_local_relations(
            context, workspace, accept_single=False
        ):
            return
        coordinator = workspace.completion
        suggestions = coordinator.cached(context.request) if coordinator else None
        if suggestions:
            workspace.completion_candidates = ()
            app._open_completion(
                context,
                suggestions,
                workspace=workspace,
                accept_single=workspace.completion_requested_text == workspace.editor.text,
            )
        else:
            workspace.completion_menu.action_close()
            if not workspace.completion_automatic:
                app._set_notice(f"No matching {context.request.kind} names found.", workspace)

    def _receive_namespace(
        self,
        result: CompletionResult,
        tab_id: str | None = None,
        epoch: int | None = None,
    ) -> None:
        app = cast("Any", self)
        workspace = app._workspaces.get(tab_id or app._active_tab_id)
        if workspace is None or len(app.screen_stack) > 1:
            return
        if (
            workspace.completion_requested_text is None
            or workspace.editor.cursor_count > 1
            or workspace.completion_cursor != workspace.editor.cursor_location
            or workspace.completion_requested_text != workspace.editor.text
            or (epoch is not None and epoch != workspace.completion_epoch)
        ):
            return
        context = app._completion_at_cursor(workspace)
        previous = workspace.completion_context
        if (
            context.request.kind == "table"
            and previous is not None
            and previous.request.scope == context.request.scope
            and result.request.connection_key == context.request.connection_key
        ):
            app._open_namespace_completion(
                context,
                workspace,
                accept_single=workspace.completion_requested_text == workspace.editor.text,
            )

    def _open_completion(
        self,
        context: CompletionContext,
        suggestions: tuple[str, ...],
        *,
        accept_single: bool = True,
        workspace: SqlExplorerWorkspace | None = None,
    ) -> None:
        app = cast("Any", self)
        workspace = workspace or app.active_workspace
        workspace.completion_context = context
        menu = workspace.completion_menu
        coordinator = workspace.completion
        rank = getattr(coordinator, "rank_suggestions", None)
        if callable(rank):
            suggestions = rank(context.request, suggestions, namespace=context.namespace)
        if accept_single and not workspace.completion_automatic and len(suggestions) == 1:
            app._insert_completion(context, suggestions[0], workspace)
            menu.action_close()
            return
        if (
            workspace.completion_menu_scope != context.request.scope
            or menu.suggestions != suggestions
        ):
            menu.open(suggestions)
        workspace.completion_menu_scope = context.request.scope
        app._position_completion(workspace)
        app.call_after_refresh(app._position_completion, workspace)

    def _position_completion(self, workspace: SqlExplorerWorkspace) -> None:
        """Position the screen overlay below (or above) the visible SQL row."""
        app = cast("Any", self)
        editor, menu = workspace.editor, workspace.completion_menu
        # Hidden layout retains candidates; an explicit close clears them.
        if not menu.suggestions or not editor.is_mounted:
            return
        if editor.cursor_count > 1 or not editor.selection.is_empty:
            menu.styles.display = "none"
            return
        cursor_x, cursor_y = editor.wrapped_document.location_to_offset(editor.cursor_location)
        viewport = editor.scrollable_content_region
        screen = app.screen.content_region
        row = viewport.y + cursor_y - int(editor.scroll_y)
        if not viewport.y <= row < viewport.bottom:
            menu.styles.display = "none"
            return
        width = min(32, screen.width)
        desired_height = min(12, len(menu.suggestions) + 2)
        below, above = viewport.bottom - row - 1, row - viewport.y
        height = min(desired_height, max(below, above))
        if height < _COMPLETION_MIN_HEIGHT:
            menu.styles.display = "none"
            return
        y = row + 1 if below >= desired_height or below >= above else row - height
        x = viewport.x + editor.gutter_width + cursor_x - int(editor.scroll_x)
        x = max(screen.x, min(x, screen.right - width))
        menu.styles.width = width
        menu.styles.height = height
        # Screen overlays escape clipping, but docking retains the parent's
        # content origin. Convert the visible screen position exactly once.
        origin = cast("Any", menu.parent).content_region
        menu.styles.offset = (x - origin.x, y - origin.y)
        menu.styles.display = "block"

    def _accept_completion(
        self,
        workspace: SqlExplorerWorkspace | None = None,
    ) -> None:
        app = cast("Any", self)
        workspace = workspace or app.active_workspace
        menu = workspace.completion_menu
        if workspace.editor.cursor_count > 1:
            menu.action_close()
            return
        suggestion = menu.selected_suggestion()
        if suggestion is None:
            menu.action_close()
            return
        context = app._completion_at_cursor(workspace)
        previous = workspace.completion_context
        if previous is not None and previous.request.scope != context.request.scope:
            menu.action_close()
            return
        if previous is None and context.request.kind != "keyword":
            menu.action_close()
            return
        if previous is not None:
            context = replace(
                context,
                namespace=previous.namespace,
                rendered_relations=previous.rendered_relations,
            )
        candidates = self._acceptance_candidates(context, workspace)
        if suggestion not in candidates:
            menu.action_close()
            return
        app._insert_completion(context, suggestion, workspace)
        menu.action_close()

    def _acceptance_candidates(
        self, context: CompletionContext, workspace: SqlExplorerWorkspace
    ) -> tuple[str, ...]:
        if context.request.kind == "keyword":
            return keyword_suggestions(context.request.prefix)
        if context.local_relations:
            return self._local_relation_candidates(context, workspace)
        if workspace.completion_candidates:
            return filter_suggestions(workspace.completion_candidates, context.request.prefix)
        coordinator = workspace.completion
        cached = coordinator.cached(context.request) if coordinator else None
        if cached is not None:
            return cached
        return filter_suggestions(workspace.completion_menu.suggestions, context.request.prefix)

    def _insert_completion(
        self,
        context: CompletionContext,
        suggestion: str,
        workspace: SqlExplorerWorkspace | None = None,
    ) -> None:
        app = cast("Any", self)
        workspace = workspace or app.active_workspace
        if self._suppress_quoted_keyword(context, workspace):
            return
        editor = workspace.editor
        start = app._offset_to_location(editor.text, context.replacement_start)
        end_offset = context.replacement_end
        namespace = context.namespace or (
            bool(context.local_relations) and suggestion.endswith(".")
        )
        original_suggestion = suggestion
        if context.request.kind not in {"keyword", "column"}:
            raw_name = (
                suggestion[:-1]
                if namespace and context.rendered_relations and suggestion.endswith(".")
                else suggestion
            )
            if not context.rendered_relations and suggestion not in context.local_relations:
                suggestion = quote_completion_name(raw_name, context.request.backend)
            else:
                suggestion = raw_name
        if namespace:
            suggestion = suggestion + "."
            if editor.text[end_offset : end_offset + 1] == ".":
                end_offset += 1
        end = app._offset_to_location(editor.text, end_offset)

        suggestion = completion_text(
            suggestion,
            editor.text[end_offset:],
            append_space=not namespace,
        )
        result = editor.replace(suggestion, start, end, maintain_selection_offset=False)
        editor.cursor_location = result.end_location
        record = getattr(workspace.completion, "record_completion", None)
        if callable(record):
            record(context.request, original_suggestion, namespace=namespace)
        if namespace:
            app.call_after_refresh(
                app._chain_namespace_completion,
                workspace,
                (editor.text, editor.cursor_location),
            )

    def _refresh_open_completion(
        self,
        workspace: SqlExplorerWorkspace | None = None,
    ) -> None:
        app = cast("Any", self)
        workspace = workspace or app.active_workspace
        menu = workspace.completion_menu
        editor = workspace.editor
        if (
            workspace.completion_cursor != editor.cursor_location
            or workspace.completion_requested_text != editor.text
            or editor.cursor_count > 1
        ):
            app._cancel_completion_request(workspace)
        if editor.cursor_count > 1 or not editor.selection.is_empty:
            menu.styles.display = "none"
            return
        if not app._automatic_completion_allowed(workspace):
            menu.action_close()
            return
        if not menu.suggestions:
            return
        previous = workspace.completion_context
        context = app._completion_at_cursor(workspace)
        if previous is None or previous.request.scope != context.request.scope:
            menu.action_close()
            return
        context = replace(context, namespace=previous.namespace)
        if context.local_relations:
            context = replace(context, rendered_relations=True)
        suggestions = self._acceptance_candidates(context, workspace)
        if suggestions:
            app._open_completion(
                context,
                suggestions,
                accept_single=False,
                workspace=workspace,
            )
        else:
            menu.action_close()

    def _cancel_completion_request(self, workspace: SqlExplorerWorkspace) -> None:
        app = cast("Any", self)
        app._stop_automatic_completion(workspace)
        app._finish_completion_loading(workspace)
        workspace.completion_requested_text = None
        workspace.completion_cursor = None
        workspace.completion_epoch += 1
        if workspace.completion is not None:
            workspace.completion.remove_owner(workspace.tab_id)

    def _finish_completion_loading(self, workspace: SqlExplorerWorkspace) -> None:
        app = cast("Any", self)
        if workspace.completion_loading_notice is not None:
            workspace.completion_loading_notice = None
            app._set_notice("", workspace)

    @staticmethod
    def _offset_to_location(text: str, offset: int) -> tuple[int, int]:
        before = text[:offset]
        row = before.count("\n")
        column = len(before.rsplit("\n", 1)[-1])
        return row, column


__all__ = ["SqlExplorerCompletionCommandsMixin"]
