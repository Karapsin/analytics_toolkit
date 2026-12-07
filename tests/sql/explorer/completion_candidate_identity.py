"""Visible completion choices retain their real relation and namespace identities."""

from __future__ import annotations

import asyncio

from analytics_toolkit.sql_explorer.app import SqlExplorerApp
from analytics_toolkit.sql_explorer.completion import CompletionCoordinator

from tests.sql._support.completion import FakeProvider, _install_stub, _wait_for
from tests.sql._support.explorer import FakeSession


def bind_ranking(app):
    stub = _install_stub(app)
    coordinator = CompletionCoordinator("gp", "gp", provider=FakeProvider())
    coordinator._resolved_namespace = ("", "public")
    stub.rank_suggestions = coordinator.rank_suggestions
    stub.record_completion = coordinator.record_completion
    return stub, coordinator


def close(coordinator):
    coordinator.stop()
    _wait_for(lambda: coordinator.is_stopped)


def test_accepting_a_cte_does_not_promote_the_same_named_physical_table():
    async def exercise():
        app = SqlExplorerApp(FakeSession())
        async with app.run_test():
            stub, coordinator = bind_ranking(app)
            try:
                stub.table_cache = ("orders", "order_archive")
                workspace = app.active_workspace
                editor = workspace.editor
                editor.text = "WITH orders AS (SELECT 1) SELECT * FROM ord"
                editor.cursor_location = (0, len(editor.text))
                app._request_completion(workspace, automatic=True)
                workspace.completion_menu.highlighted = workspace.completion_menu.suggestions.index(
                    "orders"
                )
                app._accept_completion(workspace)
                editor.text = "SELECT * FROM ord"
                editor.cursor_location = (0, len(editor.text))
                app._request_completion(workspace, automatic=True)
                assert workspace.completion_menu.suggestions == ("order_archive", "orders")
            finally:
                close(coordinator)

    asyncio.run(exercise())


def test_literal_trailing_dot_namespaces_keep_distinct_acceptance_keys():
    async def exercise():
        app = SqlExplorerApp(FakeSession())
        async with app.run_test():
            stub, coordinator = bind_ranking(app)
            try:
                stub.schemas[None] = ("archive", "archive.")
                workspace = app.active_workspace
                editor = workspace.editor
                editor.text = "SELECT * FROM arch"
                editor.cursor_location = (0, len(editor.text))
                app._request_completion(workspace, automatic=True)
                workspace.completion_menu.highlighted = workspace.completion_menu.suggestions.index(
                    "archive."
                )
                app._accept_completion(workspace)
                assert editor.text == 'SELECT * FROM "archive.".'
                editor.text = "SELECT * FROM arch"
                editor.cursor_location = (0, len(editor.text))
                app._request_completion(workspace, automatic=True)
                assert workspace.completion_menu.suggestions == ("archive.", "archive")
            finally:
                close(coordinator)

    asyncio.run(exercise())


def test_bare_column_popup_after_alias_records_only_that_physical_join_source():
    async def exercise():
        app = SqlExplorerApp(FakeSession())
        async with app.run_test():
            stub, coordinator = bind_ranking(app)
            try:
                stub.table_cache = ("aaa", "id")
                coordinator._table_columns = {
                    "sales.orders": ("aaa", "id"),
                    "hr.orders": ("aaa", "id"),
                }
                workspace = app.active_workspace
                prefix = "SELECT * FROM sales.orders a JOIN hr.orders b ON a.id=b.id WHERE "
                workspace.editor.text = prefix + "a."
                workspace.editor.cursor_location = (0, len(workspace.editor.text))
                app._request_completion(workspace, automatic=True)
                workspace.completion_menu.highlighted = workspace.completion_menu.suggestions.index(
                    "id"
                )
                app._accept_completion(workspace)
                assert workspace.editor.text == prefix + "a.id "
                workspace.editor.text = prefix + "b."
                workspace.editor.cursor_location = (0, len(workspace.editor.text))
                app._request_completion(workspace, automatic=True)
                assert workspace.completion_menu.suggestions == ("aaa", "id")
                workspace.editor.text = prefix + "a."
                workspace.editor.cursor_location = (0, len(workspace.editor.text))
                app._request_completion(workspace, automatic=True)
                assert workspace.completion_menu.suggestions == ("id", "aaa")
            finally:
                close(coordinator)

    asyncio.run(exercise())
