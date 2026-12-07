"""One shared activation read serves foreground completion and background storage."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from threading import Event

import pytest
from analytics_toolkit.sql.execution.observation import observed_connection
from analytics_toolkit.sql_explorer import completion
from analytics_toolkit.sql_explorer.app import SqlExplorerApp
from analytics_toolkit.sql_explorer.background_metadata import BackgroundMetadata
from analytics_toolkit.sql_explorer.completion import CompletionCoordinatorPool, CompletionRequest
from analytics_toolkit.sql_explorer.journal import QueryJournal
from analytics_toolkit.sql_explorer.metadata_store import MetadataStore

from tests._support.concurrency import wait_event_async
from tests.sql._support.completion import FakeProvider, _wait_for
from tests.sql._support.explorer import FakeSession
from tests.sql.explorer.journal import Driver


class PausedTopProvider(FakeProvider):
    def __init__(self):
        super().__init__()
        self.entered = Event()
        self.release = Event()
        self.names = ("hive", "iceberg")
        self.fail = False

    def _top(self, kind):
        self._enter(kind)
        names = self.names
        try:
            self.entered.set()
            assert self.release.wait(10)
            if self.fail:
                message = "top-level unavailable"
                raise ConnectionError(message)
            return names
        finally:
            self._leave()

    def list_catalogs(self, **_kwargs):
        return self._top("catalog")

    def list_schemas(self, **_kwargs):
        return self._top("schema")


def _persistent_factory(monkeypatch, provider):
    monkeypatch.setattr(completion, "provider_for_backend", lambda backend: provider)

    def factory(directory, key, backend, source, on_error, **kwargs):
        return BackgroundMetadata(
            key,
            backend,
            source,
            MetadataStore(directory, backend),
            context=(
                {"catalog": "iceberg", "schema": "public"}
                if backend == "trino"
                else {"database": "public"}
                if backend == "ch"
                else {"schema": "public"}
            ),
            on_error=on_error,
            on_complete=kwargs.get("on_complete"),
            journal=kwargs.get("journal"),
        )

    monkeypatch.setattr(completion, "persistent_discovery", factory)


@pytest.mark.parametrize("backend", ["gp", "ch", "trino"])
@pytest.mark.parametrize("saved", [False, True])
def test_persistent_startup_and_foreground_request_share_one_read_per_activation(
    tmp_path, monkeypatch, backend, saved
):
    provider = PausedTopProvider()
    _persistent_factory(monkeypatch, provider)
    kind = "catalog" if backend == "trino" else "schema"
    key = (kind, "", "")
    if saved:
        MetadataStore(tmp_path, backend).save({key: ("saved",)})
    errors = []
    pool = CompletionCoordinatorPool(state_directory=tmp_path)
    try:
        coordinator = pool.acquire(
            "gp", backend, "owner", on_error=lambda *args: errors.append(args)
        )
        assert provider.entered.wait(2)
        completed = Event()
        coordinator.enqueue(
            CompletionRequest("gp", backend, kind, "", context="interactive"),
            owner_id="owner",
            on_success=lambda result: completed.set(),
        )
        if not saved:
            assert not completed.is_set()
        provider.release.set()
        assert completed.wait(2)
        _wait_for(lambda: not coordinator.snapshot()[2])
        _wait_for(lambda: coordinator.discovery.cached(kind) == provider.names)
        assert provider.calls == [kind]
        assert provider.max_active == 1
        assert provider.table_calls == []
    finally:
        provider.release.set()
        pool.stop()
        _wait_for(lambda: pool.is_stopped)
    again = CompletionCoordinatorPool(state_directory=tmp_path)
    try:
        coordinator = again.acquire("gp", backend, "second")
        _wait_for(lambda: len(provider.calls) == 2 and not coordinator.snapshot()[2])
        assert provider.calls == [kind, kind]
        assert errors == []
    finally:
        again.stop()
        _wait_for(lambda: again.is_stopped)


def test_persistent_trino_tab_waits_for_original_catalog_reply(tmp_path, monkeypatch):
    provider = PausedTopProvider()
    _persistent_factory(monkeypatch, provider)

    async def exercise():
        session = FakeSession()
        session.database.backend = "trino"
        session.explorer_state_dir = tmp_path
        session.settings = replace(session.settings, aggressive_autocomplete=False)
        app = SqlExplorerApp(session)
        received = Event()
        original = app._receive_namespace

        def receive(*args):
            original(*args)
            received.set()

        monkeypatch.setattr(app, "_receive_namespace", receive)
        try:
            async with app.run_test() as pilot:
                assert provider.entered.wait(2)
                workspace = app.active_workspace
                workspace.editor.text = "select *"
                workspace.editor.cursor_location = (0, len(workspace.editor.text))
                await pilot.press("tab")
                assert workspace.editor.text == "select *\nfrom "
                assert workspace.completion.snapshot()[1] == 0
                assert provider.calls == ["catalog"]
                provider.release.set()
                await wait_event_async(received)
                for _attempt in range(100):
                    await pilot.pause(0.01)
                    if not workspace.completion_rank_pending:
                        break
                assert not workspace.completion_rank_pending
                assert workspace.completion_menu.suggestions == ("hive", "iceberg")
                assert provider.calls == ["catalog"]
                assert provider.table_calls == []
        finally:
            provider.release.set()
            app._completion_pool.stop()
            _wait_for(lambda: app._completion_pool.is_stopped)

    asyncio.run(exercise())


def test_successful_sql_waits_for_activation_before_refreshing_its_scope(tmp_path, monkeypatch):
    provider = PausedTopProvider()
    provider.names = ("public",)
    _persistent_factory(monkeypatch, provider)
    journal = QueryJournal(tmp_path)
    pool = CompletionCoordinatorPool(state_directory=tmp_path, journal=journal)
    try:
        coordinator = pool.acquire("gp", "gp", "owner")
        assert provider.entered.wait(2)
        provider.names = ("born", "public")
        with journal.action("gp", "gp", "user", user_sql="CREATE SCHEMA born"):
            observed_connection(Driver()).execute("CREATE SCHEMA born")
        assert provider.calls == ["schema"]
        provider.release.set()
        _wait_for(lambda: coordinator.discovery.cached("schema") == provider.names)
        assert [call for call in provider.calls if call == "schema"] == ["schema", "schema"]
        assert provider.max_active == 1
    finally:
        provider.release.set()
        pool.stop()
        _wait_for(lambda: pool.is_stopped)


def test_startup_failure_releases_background_gate_without_automatic_retry(tmp_path, monkeypatch):
    provider = PausedTopProvider()
    provider.fail = True
    _persistent_factory(monkeypatch, provider)
    errors = []
    pool = CompletionCoordinatorPool(state_directory=tmp_path)
    try:
        coordinator = pool.acquire(
            "gp", "trino", "owner", on_error=lambda *args: errors.append(args)
        )
        assert provider.entered.wait(2)
        provider.release.set()
        _wait_for(lambda: bool(errors) and not coordinator.snapshot()[2])
        assert not coordinator.discovery._startup_gated
        assert provider.calls == ["catalog"]
        assert provider.table_calls == []
    finally:
        provider.release.set()
        pool.stop()
        _wait_for(lambda: pool.is_stopped)
