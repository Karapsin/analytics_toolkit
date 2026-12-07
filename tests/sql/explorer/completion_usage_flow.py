"""Accepting a UI candidate updates persistent, namespace-specific ranking."""

from __future__ import annotations

import asyncio
from dataclasses import replace

from analytics_toolkit.sql_explorer.app import SqlExplorerApp
from analytics_toolkit.sql_explorer.background_metadata import BackgroundMetadata
from analytics_toolkit.sql_explorer.completion import CompletionCoordinator, filter_suggestions
from analytics_toolkit.sql_explorer.metadata_store import MetadataStore

from tests.sql._support.completion import FakeProvider, _install_stub, _wait_for
from tests.sql._support.explorer import FakeSession


def test_accepted_table_ranking_survives_app_restart_and_stays_in_its_namespace(tmp_path):
    async def exercise(*, first):
        session = FakeSession()
        session.settings = replace(session.settings, aggressive_autocomplete=False)
        provider = FakeProvider()
        discovery = BackgroundMetadata(
            "gp",
            "gp",
            provider,
            MetadataStore(tmp_path, "gp"),
            context={"schema": "public"},
            on_error=errors.append,
        )
        coordinator = CompletionCoordinator("gp", "gp", provider=provider, discovery=discovery)
        app = SqlExplorerApp(session)
        try:
            async with app.run_test() as pilot:
                stub = _install_stub(app)
                stub.table_cache = ("orders", "users")
                stub.cached = lambda request: filter_suggestions(stub.table_cache, request.prefix)
                stub.rank_suggestions = coordinator.rank_suggestions
                stub.record_completion = coordinator.record_completion
                workspace = app.active_workspace
                editor = workspace.editor

                async def complete(namespace, prefix=""):
                    editor.text = f"select * from {namespace}.{prefix}"
                    editor.cursor_location = (0, len(editor.text))
                    await pilot.pause()
                    app._request_completion(workspace, automatic=True)
                    for _attempt in range(100):
                        await pilot.pause(0.01)
                        if not workspace.completion_rank_pending:
                            break
                    assert not workspace.completion_rank_pending

                await complete("sandbox")
                assert workspace.completion_menu.suggestions == (
                    ("orders", "users") if first else ("users", "orders")
                )
                if first:
                    await pilot.press("down", "tab")
                    assert editor.text == "select * from sandbox.users "
                await complete("sandbox")
                assert workspace.completion_menu.suggestions == ("users", "orders")
                await complete("sandbox", "o")
                assert workspace.completion_menu.suggestions == ("orders",)
                assert editor.text == "select * from sandbox.o"
                await complete("other")
                assert workspace.completion_menu.suggestions == ("orders", "users")
                assert session.executed == []
        finally:
            coordinator.stop()
            _wait_for(lambda: coordinator.is_stopped)

    errors = []
    asyncio.run(exercise(first=True))
    asyncio.run(exercise(first=False))
    assert errors == []
