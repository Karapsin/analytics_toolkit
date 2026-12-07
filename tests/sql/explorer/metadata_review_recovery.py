"""Optional storage and namespace recovery must not invent new warehouse work."""

from __future__ import annotations

import json
import sqlite3
from threading import Event

import pytest
from analytics_toolkit.sql_explorer import completion
from analytics_toolkit.sql_explorer.background_metadata import BackgroundMetadata
from analytics_toolkit.sql_explorer.completion import CompletionCoordinator, CompletionRequest
from analytics_toolkit.sql_explorer.journal import QueryJournal
from analytics_toolkit.sql_explorer.metadata_store import MetadataStore

from tests.sql._support.completion import FakeProvider, _wait_for


def stop(coordinator):
    coordinator.stop()
    _wait_for(lambda: coordinator.is_stopped)


def test_initial_history_tail_failure_still_skips_preexisting_events(tmp_path, monkeypatch):
    journal = QueryJournal(tmp_path)
    with journal.action("gp", "gp", "user", user_sql="select * from old.orders"):
        pass
    store = journal.store("gp")
    original = store.latest_completion_sequence
    failed = [False]

    def tail():
        if not failed[0]:
            failed[0] = True
            raise sqlite3.OperationalError
        return original()

    monkeypatch.setattr(store, "latest_completion_sequence", tail)
    discovery = BackgroundMetadata(
        "gp",
        "gp",
        FakeProvider(),
        MetadataStore(tmp_path, "gp"),
        journal=journal,
        on_error=lambda exc: None,
    )
    try:
        with journal.action(
            "gp",
            "gp",
            "user",
            user_sql="select * from recent.orders",
            context={"metadata": {"schema": "public"}},
        ):
            pass
        discovery._consume_history()
        assert discovery.ledger.checkpoint() == 2
        assert ("table", "", "recent") in discovery._pending_scopes
        assert ("table", "", "old") not in discovery._pending_scopes
        assert journal.take_warning() is None
    finally:
        discovery.stop()


def test_complete_scan_survives_failed_disk_commit_and_keeps_other_active_work(
    tmp_path, monkeypatch
):
    class Provider(FakeProvider):
        def list_schemas(self, **kwargs):
            return ("sales",)

    provider = Provider()
    discovery = BackgroundMetadata(
        "gp", "gp", provider, MetadataStore(tmp_path, "gp"), on_error=lambda exc: None
    )
    key = ("table", "", "sales")
    discovery.ledger.ensure([key])
    discovery._pending_scopes.add(key)

    def failed(*args):
        raise sqlite3.OperationalError

    monkeypatch.setattr(discovery.ledger, "finish", failed)
    try:
        assert discovery._discover(0)
        assert discovery.store is None
        assert discovery.cached("schema") == ("sales",)
        assert key in discovery._pending_scopes
        assert discovery._discover(0)
        assert discovery.cached("table", schema="sales") is not None
    finally:
        discovery.stop()


def test_failed_stale_marker_lookup_cannot_certify_old_columns(tmp_path, monkeypatch):
    store = MetadataStore(tmp_path, "gp")
    key = json.dumps(("", "sales", "orders"))
    store.save_columns(key, ("old",))
    discovery = BackgroundMetadata("gp", "gp", FakeProvider(), store, on_error=lambda exc: None)
    coordinator = CompletionCoordinator("gp", "gp", provider=FakeProvider(), discovery=discovery)
    calls = []

    def failed(*args):
        raise sqlite3.OperationalError

    monkeypatch.setattr(store, "columns_stale", failed)
    monkeypatch.setattr(
        completion, "table_column_names", lambda *args: calls.append(True) or ("new",)
    )
    try:
        assert coordinator._columns_for_table("sales.orders") == ("new",)
        assert calls == [True]
    finally:
        stop(coordinator)


def test_released_owner_cannot_submit_on_still_shared_coordinator():
    coordinator = CompletionCoordinator("gp", "gp", provider=FakeProvider())
    coordinator.register_owner("retired")
    coordinator.register_owner("live")
    coordinator.revoke_owner("retired")
    request, finished = CompletionRequest("gp", "gp", "table", "", schema="sales"), Event()
    try:
        with pytest.raises(RuntimeError, match="owner released"):
            coordinator.enqueue(request, owner_id="retired")
        assert coordinator.provider.calls == []
        coordinator.enqueue(request, owner_id="live", on_success=lambda result: finished.set())
        assert finished.wait(2)
    finally:
        stop(coordinator)


def test_unrelated_ddl_preserves_certified_unqualified_binding(monkeypatch):
    class Provider(FakeProvider):
        def resolve_reference(self, key, name):
            self.calls.append(name)
            return "", "public"

    coordinator = CompletionCoordinator("gp", "gp", provider=Provider())
    monkeypatch.setattr(completion, "table_column_names", lambda *args: ("id",))
    try:
        assert coordinator._columns_for_table("orders") == ("id",)
        coordinator._invalidate_column_objects([("table", "", "other", "audit")])
        coordinator.invalidate_scopes({("table", "", "other"): "ddl"})
        coordinator.invalidate_scopes({("schema", "", "other"): "ddl"})
        assert coordinator._columns_for_table("orders") == ("id",)
        assert coordinator.provider.calls == ["orders"]
    finally:
        stop(coordinator)


def test_namespace_invalidation_resolves_live_default_without_mutating_configuration(tmp_path):
    class Provider(FakeProvider):
        def resolve_reference(self, key, name):
            return "", "new_default"

    discovery = BackgroundMetadata(
        "gp",
        "gp",
        Provider(),
        MetadataStore(tmp_path, "gp"),
        context={"schema": "configured"},
        on_error=lambda exc: None,
    )
    coordinator = CompletionCoordinator("gp", "gp", provider=Provider(), discovery=discovery)
    coordinator._resolved_namespace = ("", "old_default")
    try:
        coordinator.invalidate_scopes({("schema", "", ""): "ddl"})
        coordinator._run(CompletionRequest("gp", "gp", "table", ""))
        assert coordinator.provider.table_calls[-1][1] == "new_default"
        assert discovery.context == {"schema": "configured"}
    finally:
        stop(coordinator)


def test_failed_projection_contexts_remain_bounded():
    coordinator = CompletionCoordinator("gp", "gp", provider=FakeProvider())
    try:
        for index in range(100):
            request = CompletionRequest("gp", "gp", "column", "", context=f"private query {index}")
            task = completion._CompletionTask(request, index, [])
            coordinator._publish_error(task, coordinator._cache_generation, RuntimeError())
        assert len(coordinator._incomplete_requests) == 64
        assert len(coordinator._incomplete_scopes) == 64
        assert request.metadata_scope in coordinator._incomplete_requests
    finally:
        stop(coordinator)


def test_outage_projection_does_not_hide_pending_column_refresh(tmp_path, monkeypatch):
    store = MetadataStore(tmp_path, "gp")
    discovery = BackgroundMetadata("gp", "gp", FakeProvider(), store, on_error=lambda exc: None)
    coordinator = CompletionCoordinator("gp", "gp", provider=FakeProvider(), discovery=discovery)
    request = CompletionRequest(
        "gp", "gp", "column", "", context="SELECT __explorer_cursor_column__ FROM sales.orders"
    )
    monkeypatch.setattr(completion, "table_column_names", lambda *args: ("old",))
    try:
        coordinator._columns_for_table("sales.orders")
        coordinator._invalidate_column_objects([("table", "", "sales", "orders")])
        coordinator._store_result(request, ("old",))
        assert coordinator.cached(request) is None
        monkeypatch.setattr(completion, "table_column_names", lambda *args: ("fresh",))
        coordinator._columns_for_table("sales.orders")
        coordinator._store_result(request, ("fresh",))
        assert coordinator.cached(request) == ("fresh",)
    finally:
        stop(coordinator)
