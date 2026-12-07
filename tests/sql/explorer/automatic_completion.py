"""Automatic completion remains editable and respects explicit user actions."""

from __future__ import annotations

import asyncio
from dataclasses import replace

import pytest
import sqlglot
from analytics_toolkit.sql_explorer.app import SqlExplorerApp
from analytics_toolkit.sql_explorer.completion import CompletionResult

from tests.sql._support.completion import _install_stub
from tests.sql._support.explorer import FakeSession


@pytest.mark.parametrize("prefix", ["sel", ""])
def test_new_automatic_popup_first_layout_contains_candidates(prefix):
    async def exercise():
        app = SqlExplorerApp(FakeSession())
        async with app.run_test(size=(208, 47)):
            _install_stub(app)
            workspace = app.active_workspace
            workspace.editor.text = prefix
            workspace.editor.cursor_location = (0, len(prefix))
            app._request_completion(workspace, automatic=True)
            app.screen._refresh_layout()
            menu = workspace.completion_menu
            rows = [
                strip.crop(menu.region.x, menu.region.right).text
                for strip in app.screen._compositor.render_strips()[
                    menu.region.y : menu.region.bottom
                ]
            ]
            assert any(menu.suggestions[0] in row for row in rows), (menu.region, rows)

    asyncio.run(exercise())


def test_automatic_single_match_opens_menu_and_only_acceptance_changes_text():
    async def exercise():
        app = SqlExplorerApp(FakeSession())
        async with app.run_test() as pilot:
            _install_stub(app)
            workspace = app.active_workspace
            workspace.editor.text = "sel"
            workspace.editor.cursor_location = (0, 3)
            app._request_completion(workspace, automatic=True)
            assert workspace.editor.text == "sel"
            assert workspace.completion_menu.suggestions == ("select",)
            await pilot.press("enter")
            assert workspace.editor.text == "select "
            assert app.session.executed == []

    asyncio.run(exercise())


@pytest.mark.parametrize("backend", ["gp", "ch", "trino"])
def test_automatic_alias_dot_opens_columns_and_preserves_qualifier(backend):
    async def exercise():
        session = FakeSession()
        session.database.backend = backend
        assert session.settings.aggressive_autocomplete
        app = SqlExplorerApp(session)
        async with app.run_test():
            stub = _install_stub(app)
            stub.table_cache = ("id", "name")
            workspace = app.active_workspace
            query = "select * from public.users as t1 where t1."
            workspace.editor.text = query
            workspace.editor.cursor_location = (0, len(query))
            app._request_completion(workspace, automatic=True)
            assert workspace.completion_context.request.kind == "column"
            assert workspace.completion_menu.suggestions == ("id", "name")
            assert workspace.editor.text == query
            app._accept_completion(workspace)
            assert workspace.editor.text == query + "id "
            assert session.executed == []

    asyncio.run(exercise())


def test_automatic_refresh_preserves_a_user_highlight_when_candidates_are_unchanged():
    async def exercise():
        app = SqlExplorerApp(FakeSession())
        async with app.run_test():
            _install_stub(app)
            workspace = app.active_workspace
            workspace.editor.text = "SELECT * FROM sales.orders L"
            workspace.editor.cursor_location = (0, len(workspace.editor.text))
            app._request_completion(workspace, automatic=True)
            assert workspace.completion_menu.suggestions == ("left join", "limit")
            workspace.completion_menu.move_highlight(1)
            app._request_completion(workspace, automatic=True)
            assert workspace.completion_menu.selected_suggestion() == "limit"
            app._accept_completion(workspace)
            assert workspace.editor.text == "SELECT * FROM sales.orders limit "

    asyncio.run(exercise())


@pytest.mark.parametrize(
    ("fragment", "candidate", "name"),
    [('" i"', '" id"', " id"), ('"w"', '"where"', "where"), ('"""i"', '"""id"', '"id')],
)
def test_automatic_quoted_column_completion_preserves_exact_identifier_identity(
    fragment, candidate, name
):
    async def exercise():
        app = SqlExplorerApp(FakeSession())
        async with app.run_test():
            stub = _install_stub(app)
            stub.table_cache = (candidate,)
            workspace = app.active_workspace
            original = f"SELECT {fragment} FROM public.t"
            workspace.editor.text = original
            workspace.editor.cursor_location = (0, len(f"SELECT {fragment}"))
            assert app._completion_at_cursor().request.kind == "column"
            app._request_completion(workspace, automatic=True)
            assert workspace.editor.text == original
            assert workspace.completion_menu.suggestions == (candidate,)
            app._accept_completion(workspace)
            assert workspace.editor.text == f"SELECT {candidate} FROM public.t"
            assert (
                sqlglot.parse_one(workspace.editor.text, read="postgres").expressions[0].name
                == name
            )

    asyncio.run(exercise())


@pytest.mark.parametrize("text", ["-- sel", "select 'sel", "/* sel", "select `sel"])
def test_automatic_completion_does_not_open_in_comments_or_literals(text):
    async def exercise():
        app = SqlExplorerApp(FakeSession())
        async with app.run_test():
            _install_stub(app)
            workspace = app.active_workspace
            workspace.editor.text = text
            workspace.editor.cursor_location = (0, len(text))
            assert not app._request_completion(workspace, automatic=True)
            assert not workspace.completion_menu.is_open
            assert workspace.editor.text == text

    asyncio.run(exercise())


def test_blank_keyword_prefix_opens_without_automatic_insertion():
    async def exercise():
        app = SqlExplorerApp(FakeSession())
        async with app.run_test():
            _install_stub(app)
            workspace = app.active_workspace
            app._request_completion(workspace, automatic=True)
            assert "select" in workspace.completion_menu.suggestions
            assert workspace.editor.text == ""

    asyncio.run(exercise())


def test_disabled_automatic_completion_schedules_no_requests(monkeypatch):
    async def exercise():
        session = FakeSession()
        session.settings = replace(session.settings, aggressive_autocomplete=False)
        app = SqlExplorerApp(session)
        async with app.run_test():
            _install_stub(app)
            workspace = app.active_workspace
            workspace.editor.focus()
            workspace.editor.text = "sel"
            workspace.editor.cursor_location = (0, 3)
            timers = []
            monkeypatch.setattr(app, "set_timer", lambda *args: timers.append(args))
            app._queue_automatic_completion(workspace)
            assert timers == []
            assert workspace.editor.text == "sel"
            app._request_completion(workspace)
            assert workspace.editor.text == "select "

    asyncio.run(exercise())


def test_debounced_callback_is_stale_after_edit_or_escape(monkeypatch):
    async def exercise():
        app = SqlExplorerApp(FakeSession())
        async with app.run_test():
            _install_stub(app)
            workspace = app.active_workspace
            editor = workspace.editor
            editor.focus()
            callbacks = []

            class Timer:
                stopped = False

                def stop(self):
                    self.stopped = True

            def timer(delay, callback):
                assert delay == 0.12
                callbacks.append(callback)
                return Timer()

            monkeypatch.setattr(app, "set_timer", timer)
            editor.text = "s"
            editor.cursor_location = (0, 1)
            app._queue_automatic_completion(workspace)
            first = callbacks[-1]
            editor.text = "sel"
            editor.cursor_location = (0, 3)
            app._queue_automatic_completion(workspace)
            first()
            assert not workspace.completion_menu.is_open
            callbacks[-1]()
            assert workspace.completion_menu.suggestions == ("select",)
            app._dismiss_completion(workspace)
            callbacks[-1]()
            app._queue_automatic_completion(workspace)
            assert not workspace.completion_menu.is_open
            app._request_completion(workspace)
            assert editor.text == "select "

    asyncio.run(exercise())


def test_disabled_automatic_completion_keeps_explicit_trino_namespace_chain():
    async def exercise():
        session = FakeSession()
        session.database.backend = "trino"
        session.settings = replace(session.settings, aggressive_autocomplete=False)
        app = SqlExplorerApp(session)
        async with app.run_test() as pilot:
            stub = _install_stub(app)
            stub.catalogs = ("hive", "iceberg")
            stub.schemas["iceberg"] = ("analytics", "sandbox")
            stub.table_cache = ("orders", "users")
            workspace = app.active_workspace
            editor = workspace.editor
            editor.text = "select"
            editor.cursor_location = (0, len(editor.text))
            await pilot.press("tab", "tab")
            assert editor.text == "select *\nfrom "
            assert workspace.completion_menu.suggestions == ("hive", "iceberg")
            app._receive_completion(
                CompletionResult(app._completion_at_cursor().request, 1, stub.table_cache)
            )
            assert workspace.completion_menu.suggestions == ("hive", "iceberg")
            await pilot.press("down", "tab")
            assert editor.text == "select *\nfrom iceberg."
            assert workspace.completion_menu.suggestions == ("analytics", "sandbox")
            await pilot.press("tab")
            assert editor.text == "select *\nfrom iceberg.analytics."
            assert session.executed == []

    asyncio.run(exercise())


def test_trino_tab_chain_waits_for_catalog_bootstrap_without_requesting_default_tables():
    async def exercise():
        session = FakeSession()
        session.database.backend = "trino"
        session.settings = replace(session.settings, aggressive_autocomplete=False)
        app = SqlExplorerApp(session)
        async with app.run_test() as pilot:
            stub = _install_stub(app)
            stub.catalogs = None
            stub.table_cache = ("orders", "users")
            requested = []

            def enqueue(request, **kwargs):
                requested.append((request, kwargs))
                return len(requested)

            stub.enqueue = enqueue
            workspace = app.active_workspace
            editor = workspace.editor
            editor.text = "select *"
            editor.cursor_location = (0, len(editor.text))
            await pilot.press("tab")
            assert editor.text == "select *\nfrom "
            assert [request.kind for request, _ in requested] == ["catalog"]
            assert stub.schema_enqueues == 0
            assert not workspace.completion_menu.suggestions
            request, callbacks = requested[0]
            assert request.context == "startup"
            stub.catalogs = ("hive", "iceberg")
            callbacks["on_success"](CompletionResult(request, 1, stub.catalogs))
            assert workspace.completion_menu.suggestions == ("hive", "iceberg")
            assert editor.text == "select *\nfrom "
            assert [request.kind for request, _ in requested] == ["catalog"]

    asyncio.run(exercise())


def test_ordinary_unqualified_trino_table_completion_keeps_default_namespace_tables():
    async def exercise():
        session = FakeSession()
        session.database.backend = "trino"
        session.settings = replace(session.settings, aggressive_autocomplete=False)
        app = SqlExplorerApp(session)
        async with app.run_test():
            stub = _install_stub(app)
            stub.catalogs = ("hive", "iceberg")
            stub.table_cache = ("orders",)
            workspace = app.active_workspace
            workspace.editor.text = "select * from ord"
            workspace.editor.cursor_location = (0, len(workspace.editor.text))
            app._request_completion(workspace, automatic=True)
            assert workspace.completion_menu.suggestions == ("orders",)
            assert workspace.editor.text == "select * from ord"

    asyncio.run(exercise())


def test_popup_uses_scoped_ranking_and_records_only_the_accepted_option():
    async def exercise():
        app = SqlExplorerApp(FakeSession())
        async with app.run_test() as pilot:
            stub = _install_stub(app)
            stub.table_cache = ("orders", "users")
            accepted = []
            ranked = []

            def rank(request, values, *, namespace=False, candidate_details=None):
                ranked.append((request.schema, namespace, values))
                return tuple(reversed(values))

            def record(request, name, *, namespace=False, candidate_kind=None, candidate_name=None):
                accepted.append((request.schema, namespace, name))

            stub.rank_suggestions = rank
            stub.record_completion = record
            workspace = app.active_workspace
            editor = workspace.editor
            editor.text = "select * from sandbox."
            editor.cursor_location = (0, len(editor.text))
            app._request_completion(workspace, automatic=True)
            assert workspace.completion_menu.suggestions == ("users", "orders")
            assert ranked[-1] == ("sandbox", False, ("orders", "users"))
            assert accepted == []
            await pilot.press("tab")
            assert editor.text == "select * from sandbox.users "
            assert accepted == [("sandbox", False, "users")]

    asyncio.run(exercise())


def test_namespace_chain_callback_cannot_open_after_the_editor_context_changes(monkeypatch):
    async def exercise():
        session = FakeSession()
        session.settings = replace(session.settings, aggressive_autocomplete=False)
        app = SqlExplorerApp(session)
        async with app.run_test():
            stub = _install_stub(app)
            stub.schemas[None] = ("sandbox",)
            stub.table_cache = ()
            workspace = app.active_workspace
            editor = workspace.editor
            editor.text = "select * from san"
            editor.cursor_location = (0, len(editor.text))
            deferred = []
            monkeypatch.setattr(app, "call_after_refresh", lambda *args: deferred.append(args))
            app._request_completion(workspace)
            assert editor.text == "select * from sandbox."
            callback, *arguments = deferred[-1]
            editor.text = "select 1"
            editor.cursor_location = (0, len(editor.text))
            callback(*arguments)
            assert not workspace.completion_menu.is_open
            assert editor.text == "select 1"

    asyncio.run(exercise())
