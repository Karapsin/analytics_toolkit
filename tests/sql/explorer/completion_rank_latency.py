"""A locked optional usage store never holds up typing or a newer popup."""

from __future__ import annotations

import asyncio
from threading import Event, get_ident

import pytest
from analytics_toolkit.sql_explorer.app import SqlExplorerApp
from analytics_toolkit.sql_explorer.background_metadata import BackgroundMetadata
from analytics_toolkit.sql_explorer.completion import CompletionCoordinator, CompletionRequest
from analytics_toolkit.sql_explorer.journal import QueryJournal
from analytics_toolkit.sql_explorer.metadata_store import MetadataStore

from tests.sql._support.completion import FakeProvider, _install_stub, _wait_for
from tests.sql._support.explorer import FakeSession


@pytest.mark.parametrize("leave_editor", [False, True])
def test_slow_frequency_reads_leave_typing_responsive_and_cannot_replace_newer_choices(
    tmp_path, monkeypatch, leave_editor
):
    async def exercise():
        store = MetadataStore(tmp_path, "gp")
        discovery = BackgroundMetadata(
            "gp",
            "gp",
            FakeProvider(),
            store,
            context={"schema": "public"},
            on_error=lambda exc: None,
        )
        coordinator = CompletionCoordinator(
            "gp", "gp", provider=FakeProvider(), discovery=discovery
        )
        coordinator._store_result(
            CompletionRequest("gp", "gp", "table", "", schema="sales"), ("orders", "users")
        )
        entered, release = Event(), Event()
        ui_thread, calls = get_ident(), []

        def counts(_keys):
            calls.append(get_ident())
            assert get_ident() != ui_thread
            entered.set()
            assert release.wait(20)
            return {}

        monkeypatch.setattr(store, "acceptance_counts", counts)
        app = SqlExplorerApp(FakeSession())
        try:
            async with app.run_test() as pilot:
                _install_stub(app)
                app._completion = coordinator
                workspace = app.active_workspace
                workspace.editor.text = "SELECT * FROM sales."
                workspace.editor.cursor_location = (0, len(workspace.editor.text))
                try:
                    app._request_completion(workspace, automatic=True)
                    assert await asyncio.get_running_loop().run_in_executor(None, entered.wait, 5)
                    if leave_editor:
                        workspace.command_input.focus()
                        await pilot.pause()
                        assert workspace.command_input.has_focus
                    else:
                        await pilot.press("u")
                        assert workspace.editor.text == "SELECT * FROM sales.u"
                        for _attempt in range(100):
                            await pilot.pause(0.01)
                            if workspace.completion_menu.suggestions == ("users",):
                                break
                        assert workspace.completion_menu.suggestions == ("users",)
                    assert not release.is_set()
                    assert len(calls) == 1
                finally:
                    release.set()
                await app.workers.wait_for_complete()
                assert workspace.completion_menu.suggestions == (() if leave_editor else ("users",))
                if leave_editor:
                    assert workspace.command_input.has_focus
        finally:
            release.set()
            coordinator.stop()
            _wait_for(lambda: coordinator.is_stopped)

    asyncio.run(exercise())


@pytest.mark.parametrize("with_journal", [False, True])
def test_unavailable_frequency_reader_keeps_eligible_choices_and_errors_private(
    tmp_path, monkeypatch, with_journal
):
    async def exercise():
        journal = QueryJournal(tmp_path) if with_journal else None
        discovery = BackgroundMetadata(
            "gp",
            "gp",
            FakeProvider(),
            MetadataStore(tmp_path, "gp"),
            context={"schema": "public"},
            on_error=lambda exc: None,
        )
        coordinator = CompletionCoordinator(
            "gp", "gp", provider=FakeProvider(), discovery=discovery, journal=journal
        )
        coordinator._store_result(
            CompletionRequest("gp", "gp", "table", "", schema="sales"), ("orders", "users")
        )

        def unavailable(*_args, **_kwargs):
            message = "usage unavailable"
            raise OSError(message)

        monkeypatch.setattr(coordinator, "rank_suggestions", unavailable)
        app = SqlExplorerApp(FakeSession())
        try:
            async with app.run_test() as pilot:
                _install_stub(app)
                app._completion = coordinator
                workspace = app.active_workspace
                workspace.editor.text = "SELECT * FROM sales."
                workspace.editor.cursor_location = (0, len(workspace.editor.text))
                app._request_completion(workspace, automatic=True)
                for _attempt in range(100):
                    await pilot.pause(0.01)
                    if not workspace.completion_rank_pending:
                        break
                assert not workspace.completion_rank_pending
                assert workspace.completion_menu.suggestions == ("orders", "users")
                if journal:
                    assert journal.take_warning() is None
                    assert (
                        "usage unavailable"
                        in (journal.directory / "metadata-diagnostics.jsonl").read_text()
                    )
        finally:
            coordinator.stop()
            _wait_for(lambda: coordinator.is_stopped)

    asyncio.run(exercise())
