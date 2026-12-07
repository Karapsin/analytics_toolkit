"""Namespace menus and delayed replies respect the current editing context."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from unittest.mock import Mock

import pytest
from analytics_toolkit.sql_explorer.app import SqlExplorerApp
from analytics_toolkit.sql_explorer.completion import CompletionResult

from tests.sql._support.completion import _install_stub
from tests.sql._support.explorer import FakeSession


def test_cold_typed_trino_catalog_waits_and_reparses_before_reading_descendants():
    async def exercise():
        session = FakeSession()
        session.database.backend = "trino"
        app = SqlExplorerApp(session)
        async with app.run_test():
            stub = _install_stub(app)
            stub.catalogs = None
            requests = []
            stub.enqueue = lambda request, **kwargs: requests.append(request) or 1
            workspace = app.active_workspace
            workspace.editor.text = "SELECT * FROM ICEBERG."
            workspace.editor.cursor_location = (0, len(workspace.editor.text))
            app._request_completion(workspace, automatic=True)
            assert [request.kind for request in requests] == ["catalog"]
            stub.catalogs = ("iceberg",)
            stub.schemas["iceberg"] = ("sales",)
            app._receive_namespace(
                CompletionResult(requests[0], 1, stub.catalogs),
                workspace.tab_id,
                workspace.completion_epoch,
            )
            assert workspace.completion_context.request.catalog == "iceberg"
            assert workspace.completion_context.request.schema is None
            assert workspace.completion_menu.suggestions == ("sales",)
            assert [request.kind for request in requests] == ["catalog"]

    asyncio.run(exercise())


def test_explicit_trino_schema_never_offers_catalogs_in_the_table_slot():
    async def exercise():
        session = FakeSession()
        session.database.backend = "trino"
        app = SqlExplorerApp(session)
        async with app.run_test():
            stub = _install_stub(app)
            stub.catalogs = ("oracle",)
            stub.table_cache = ("orders",)
            workspace = app.active_workspace
            workspace.editor.text = "SELECT * FROM sales.or"
            workspace.editor.cursor_location = (0, len(workspace.editor.text))
            app._request_completion(workspace, automatic=True)
            assert workspace.completion_menu.suggestions == ("orders",)
            assert workspace.completion_context.request.schema == "sales"

    asyncio.run(exercise())


def test_trino_second_tab_keeps_ctes_and_default_tables_out_of_catalog_menu():
    async def exercise():
        session = FakeSession()
        session.database.backend = "trino"
        app = SqlExplorerApp(session)
        async with app.run_test() as pilot:
            stub = _install_stub(app)
            stub.catalogs = ("hive", "iceberg")
            stub.table_cache = ("orders",)
            workspace = app.active_workspace
            workspace.editor.text = "WITH recent AS (SELECT 1)\nselect *"
            workspace.editor.cursor_location = (1, len("select *"))
            await pilot.press("tab")
            assert workspace.editor.text.endswith("\nfrom ")
            assert workspace.completion_menu.suggestions == ("hive", "iceberg")

    asyncio.run(exercise())


def test_default_tables_and_namespaces_survive_each_others_replies():
    async def exercise():
        app = SqlExplorerApp(FakeSession())
        async with app.run_test():
            stub = _install_stub(app)
            stub.schemas[None] = ("sales_eu", "sales_us")
            stub.table_cache = ("sales",)
            workspace = app.active_workspace
            workspace.editor.text = "SELECT * FROM sal"
            workspace.editor.cursor_location = (0, len(workspace.editor.text))
            app._request_completion(workspace, automatic=True)
            assert set(workspace.completion_menu.suggestions) == {"sales", "sales_eu.", "sales_us."}
            request = workspace.completion_context.request
            stub.table_cache = ()
            app._receive_completion(
                CompletionResult(request, 1, ()), workspace.tab_id, workspace.completion_epoch
            )
            assert set(workspace.completion_menu.suggestions) == {"sales_eu", "sales_us"}

    asyncio.run(exercise())


def test_namespace_chain_replaces_existing_table_after_reusing_dot():
    async def exercise():
        app = SqlExplorerApp(FakeSession())
        async with app.run_test():
            stub = _install_stub(app)
            stub.schemas[None] = ("sandbox",)
            workspace = app.active_workspace
            workspace.editor.text = "SELECT * FROM san.orders"
            workspace.editor.cursor_location = (0, len("SELECT * FROM san"))
            app._request_completion(workspace, automatic=True)
            app._accept_completion(workspace)
            assert workspace.editor.text == "SELECT * FROM sandbox.orders"
            stub.table_cache = ("users",)
            app._chain_namespace_completion(
                workspace, (workspace.editor.text, workspace.editor.cursor_location)
            )
            app._accept_completion(workspace)
            assert workspace.editor.text == "SELECT * FROM sandbox.users "

    asyncio.run(exercise())


@pytest.mark.parametrize("automatic", [False, True])
def test_delayed_completion_after_focus_change_never_reopens_or_edits(automatic):
    async def exercise():
        app = SqlExplorerApp(FakeSession())
        async with app.run_test() as pilot:
            stub = _install_stub(app)
            workspace = app.active_workspace
            workspace.editor.text = "SELECT * FROM sales.ord"
            workspace.editor.cursor_location = (0, len(workspace.editor.text))
            app._request_completion(workspace, automatic=automatic)
            request, epoch = workspace.completion_context.request, workspace.completion_epoch
            workspace.command_input.focus()
            await pilot.pause()
            stub.table_cache = ("orders",)
            app._receive_completion(
                CompletionResult(request, 1, ("orders",)), workspace.tab_id, epoch
            )
            assert workspace.command_input.has_focus
            assert not workspace.completion_menu.is_open
            assert workspace.completion_loading_notice is None
            assert workspace.editor.text == "SELECT * FROM sales.ord"
            app.action_plain_tab()
            assert workspace.editor.text == "SELECT * FROM sales.ord"
            workspace.editor.focus()
            for _attempt in range(100):
                await pilot.pause(0.01)
                if workspace.completion_menu.suggestions:
                    break
            assert workspace.completion_menu.suggestions == ("orders",)
            assert workspace.editor.text == "SELECT * FROM sales.ord"

    asyncio.run(exercise())


def test_dismissed_pending_completion_cannot_reopen_the_same_context():
    async def exercise():
        app = SqlExplorerApp(FakeSession())
        async with app.run_test():
            stub = _install_stub(app)
            workspace = app.active_workspace
            workspace.editor.text = "SELECT * FROM sales.ord"
            workspace.editor.cursor_location = (0, len(workspace.editor.text))
            app._request_completion(workspace, automatic=True)
            request, epoch = workspace.completion_context.request, workspace.completion_epoch
            app._dismiss_completion(workspace)
            stub.table_cache = ("orders",)
            app._receive_completion(
                CompletionResult(request, 1, ("orders",)), workspace.tab_id, epoch
            )
            assert workspace.completion_menu.suggestions == ()
            assert workspace.editor.text == "SELECT * FROM sales.ord"

    asyncio.run(exercise())


def test_escape_clears_hidden_candidates_and_rearms_after_edit_and_return():
    async def exercise():
        app = SqlExplorerApp(FakeSession())
        async with app.run_test() as pilot:
            _install_stub(app)
            workspace = app.active_workspace
            workspace.editor.text = "sel"
            workspace.editor.cursor_location = (0, 3)
            app._request_completion(workspace, automatic=True)
            workspace.completion_menu.styles.display = "none"
            app.action_escape()
            assert workspace.completion_menu.suggestions == ()
            workspace.editor.text = "sele"
            workspace.editor.cursor_location = (0, 4)
            app._queue_automatic_completion(workspace)
            workspace.editor.text = "sel"
            workspace.editor.cursor_location = (0, 3)
            app._queue_automatic_completion(workspace)
            await pilot.pause(0.2)
            assert workspace.completion_menu.suggestions == ("select",)

    asyncio.run(exercise())


def test_escape_from_a_focused_menu_does_not_reopen_on_return_to_editor():
    async def exercise():
        app = SqlExplorerApp(FakeSession())
        async with app.run_test() as pilot:
            _install_stub(app)
            workspace = app.active_workspace
            workspace.editor.text = "sel"
            workspace.editor.cursor_location = (0, 3)
            app._request_completion(workspace, automatic=True)
            workspace.completion_menu.focus()
            await pilot.pause()
            app._dismiss_completion(workspace)
            await pilot.pause(0.2)
            assert workspace.editor.has_focus
            assert workspace.completion_menu.suggestions == ()
            assert workspace.editor.text == "sel"

    asyncio.run(exercise())


def test_no_popup_means_no_synchronous_parse_or_focus_change_when_disabled(monkeypatch):
    async def exercise():
        session = FakeSession()
        session.settings = replace(session.settings, aggressive_autocomplete=False)
        app = SqlExplorerApp(session)
        async with app.run_test() as pilot:
            _install_stub(app)
            workspace = app.active_workspace
            workspace.editor.text = "-- comment"
            workspace.command_input.focus()
            await pilot.pause()
            parse = Mock(side_effect=AssertionError("unexpected synchronous parse"))
            monkeypatch.setattr(app, "_automatic_completion_allowed", parse)
            app._refresh_open_completion(workspace)
            assert workspace.command_input.has_focus
            parse.assert_not_called()

    asyncio.run(exercise())


@pytest.mark.parametrize(("fragment", "candidate"), [("i", "id"), ('"w"', '"where"')])
def test_certified_column_fallback_stays_available_when_fresh_cache_is_stale(fragment, candidate):
    async def exercise():
        app = SqlExplorerApp(FakeSession())
        async with app.run_test():
            _install_stub(app)
            workspace = app.active_workspace
            workspace.editor.text = f"SELECT {fragment} FROM sales.orders"
            workspace.editor.cursor_location = (0, len("SELECT " + fragment))
            app._request_completion(workspace, automatic=True)
            request = workspace.completion_context.request
            assert request.kind == "column"
            app._receive_completion(
                CompletionResult(request, 1, (candidate,)),
                workspace.tab_id,
                workspace.completion_epoch,
            )
            app._receive_metadata_error(workspace.tab_id, RuntimeError("metadata unavailable"))
            assert workspace.completion_menu.suggestions == (candidate,)
            assert workspace.editor.text == f"SELECT {fragment} FROM sales.orders"
            app._accept_completion(workspace)
            assert workspace.editor.text == f"SELECT {candidate} FROM sales.orders"

    asyncio.run(exercise())
