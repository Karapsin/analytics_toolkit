"""Regression coverage for ownership and persistence edges in metadata discovery."""

from __future__ import annotations

import json
import sqlite3
from threading import Event
from types import SimpleNamespace

import pytest
from analytics_toolkit.sql_explorer import completion_cache, completion_execution, completion_pool
from analytics_toolkit.sql_explorer.background_metadata import BackgroundMetadata
from analytics_toolkit.sql_explorer.completion import (
    CompletionCoordinator,
    CompletionRequest,
    CompletionResult,
    _CompletionTask,
)
from analytics_toolkit.sql_explorer.completion_history import refresh_used_columns, remove_columns
from analytics_toolkit.sql_explorer.journal import QueryJournal
from analytics_toolkit.sql_explorer.metadata_ledger import MetadataLedger
from analytics_toolkit.sql_explorer.metadata_store import MetadataStore

from tests.sql._support.completion import FakeProvider, _wait_for


def close(value):
    value.stop()
    _wait_for(lambda: value.is_stopped)


@pytest.mark.parametrize("failure", ["snapshot", "ledger"])
def test_failed_persistent_startup_keeps_private_diagnostic_and_offline_fallback(tmp_path, failure):
    store, journal = MetadataStore(tmp_path, "gp"), QueryJournal(tmp_path)
    store.save({("schema", "", ""): ("sales",)})
    with store.connect() as connection, connection:
        if failure == "snapshot":
            connection.execute("UPDATE snapshots SET names='invalid json'")
        else:
            connection.execute("PRAGMA user_version=99")
    errors, provider = [], FakeProvider()
    discovery = BackgroundMetadata(
        "gp", "gp", provider, store, journal=journal, on_error=errors.append
    )
    try:
        assert discovery.store is None
        assert len(errors) == 1
        assert journal.take_warning() is None
        saved = json.loads((journal.directory / "metadata-diagnostics.jsonl").read_text())
        assert saved["type"] == type(errors[0]).__name__
        assert provider.calls == []
    finally:
        close(discovery)


def test_memory_fallback_does_not_invent_a_checkpoint_after_failed_cold_history_read(
    tmp_path, monkeypatch
):
    journal = QueryJournal(tmp_path)

    def unavailable(_alias):
        raise sqlite3.OperationalError

    monkeypatch.setattr(journal, "store", unavailable)
    discovery = BackgroundMetadata(
        "gp", "gp", FakeProvider(), None, journal=journal, on_error=lambda exc: None
    )
    try:
        key = ("table", "", "requested")
        discovery._pending_scopes.add(key)
        discovery._switch_to_memory()
        assert not discovery.ledger.has_checkpoint()
        assert discovery._pending_scopes == {key}
    finally:
        close(discovery)


def test_obsolete_scan_ticket_uses_foreground_certification_without_another_read(
    tmp_path, monkeypatch
):
    store, provider = MetadataStore(tmp_path, "gp"), FakeProvider()
    discovery = BackgroundMetadata("gp", "gp", provider, store, on_error=lambda exc: None)
    original = discovery.ledger.owns

    def certify_first(ticket):
        discovery.ledger.observed(ticket.key, ("certified",), 100)
        return original(ticket)

    monkeypatch.setattr(discovery.ledger, "owns", certify_first)
    try:
        assert discovery._discover(0)
        assert discovery._resume_scope is None
        assert provider.calls == []
        assert not discovery._discover(0)
        assert discovery.cached("schema") == ("certified",)
    finally:
        close(discovery)


@pytest.mark.parametrize("persistent", [False, True])
def test_scan_commit_failure_preserves_primary_failure_or_reports_private_recovery(
    tmp_path, monkeypatch, persistent
):
    journal = QueryJournal(tmp_path)
    store = MetadataStore(tmp_path, "gp") if persistent else None
    errors = []
    discovery = BackgroundMetadata(
        "gp", "gp", FakeProvider(), store, journal=journal, on_error=errors.append
    )
    key = ("schema", "", "")
    discovery.ledger.ensure((key,))
    ticket = discovery.ledger.claim(100, keys=(key,))
    assert ticket is not None

    def fail_commit(*args):
        message = "commit unavailable"
        raise sqlite3.OperationalError(message)

    monkeypatch.setattr(discovery.ledger, "finish", fail_commit)
    try:
        if persistent:
            discovery._finish_listing(ticket, ("sales",), 0)
            assert discovery.cached("schema") == ("sales",)
            assert discovery.store is None
            assert len(errors) == 1
            assert (
                "commit unavailable"
                in (journal.directory / "metadata-diagnostics.jsonl").read_text()
            )
        else:
            with pytest.raises(sqlite3.OperationalError, match="commit unavailable"):
                discovery._finish_listing(ticket, ("sales",), 0)
            assert discovery.cached("schema") is None
        assert journal.take_warning() is None
    finally:
        close(discovery)


def test_stale_foreground_publication_adopts_other_owners_newer_snapshot(tmp_path):
    store = MetadataStore(tmp_path, "gp")
    key = ("table", "", "sales")
    store.update(key, ("old",))
    discovery = BackgroundMetadata("gp", "gp", FakeProvider(), store, on_error=lambda exc: None)
    coordinator = CompletionCoordinator("gp", "gp", provider=FakeProvider(), discovery=discovery)
    other = MetadataLedger(store)
    other.consume(1, 100, {key: "ddl"}, [])
    ticket = other.claim(101, keys=(key,))
    assert ticket is not None
    assert other.finish(ticket, ("fresh",), 102)
    request = CompletionRequest("gp", "gp", "table", "", schema="sales")
    task = _CompletionTask(request, 1, [], observed_sequence=0)
    try:
        assert completion_execution.persist_result(coordinator, task, ("obsolete",)) == ("fresh",)
        assert discovery.cached("table", schema="sales") == ("fresh",)
        assert coordinator.cached(request) == ("fresh",)
        assert store.load()[key] == ("fresh",)
        assert coordinator.provider.calls == []
    finally:
        close(coordinator)
        other.close()


def test_unrelated_user_sql_during_lookup_does_not_requery_current_namespace(tmp_path):
    entered, release, done = Event(), Event(), Event()

    class Provider(FakeProvider):
        def list_tables(self, **kwargs):
            self.calls.append(kwargs["schema"])
            entered.set()
            assert release.wait(3)
            return ("orders",)

    provider, journal = Provider(), QueryJournal(tmp_path)
    store = MetadataStore(tmp_path, "gp")
    store.save({("schema", "", ""): ("other", "sales")})
    discovery = BackgroundMetadata(
        "gp",
        "gp",
        provider,
        store,
        journal=journal,
        on_error=lambda exc: None,
    )
    coordinator = CompletionCoordinator("gp", "gp", provider=provider, discovery=discovery)
    results = []

    def receive(result):
        results.append(result.suggestions)
        done.set()

    try:
        coordinator.enqueue(
            CompletionRequest("gp", "gp", "table", "", schema="sales"), on_success=receive
        )
        assert entered.wait(2)
        with journal.action(
            "gp",
            "gp",
            "user",
            user_sql="SELECT * FROM other.audit",
            context={"metadata": {"schema": "other"}},
        ):
            pass
        release.set()
        assert done.wait(3)
        assert results == [("orders",)]
        assert provider.calls == ["sales"]
        assert ("table", "", "other") in discovery._pending_scopes
    finally:
        release.set()
        close(coordinator)


def test_invalidation_during_unpersisted_lookup_retries_instead_of_stranding_subscriber():
    entered, release, done = Event(), Event(), Event()

    class Provider(FakeProvider):
        def list_tables(self, **kwargs):
            self.calls.append("read")
            if len(self.calls) == 1:
                entered.set()
                assert release.wait(3)
                return ("obsolete",)
            return ("fresh",)

    provider = Provider()
    coordinator = CompletionCoordinator("gp", "gp", provider=provider)
    replies = []

    def receive(result):
        replies.append(result.suggestions)
        done.set()

    try:
        coordinator.enqueue(
            CompletionRequest("gp", "gp", "table", "", schema="sales"), on_success=receive
        )
        assert entered.wait(2)
        coordinator.invalidate_scopes({("table", "", "sales"): "ddl"})
        release.set()
        assert done.wait(3)
        assert replies == [("fresh",)]
        assert provider.calls == ["read", "read"]
    finally:
        release.set()
        close(coordinator)


@pytest.mark.parametrize(
    "context", ["SELECT * FROM (", "WITH t AS (SELECT 1) SELECT __explorer_cursor_column__ FROM t"]
)
def test_incomplete_and_derived_projection_scopes_do_not_invent_physical_tables(context):
    task = _CompletionTask(CompletionRequest("gp", "gp", "column", "", context=context), 1, [])
    assert completion_execution._request_scopes(SimpleNamespace(), task, "", "sales") == [
        ("column", "", "sales"),
        ("schema", "", ""),
    ]


@pytest.mark.parametrize("stale", [False, True])
def test_unparseable_projection_cache_preserves_stale_guard(stale):
    coordinator = SimpleNamespace(_stale_columns={"known"} if stale else set())
    request = CompletionRequest("gp", "gp", "column", "", context="SELECT * FROM (")
    assert completion_cache._projection_stale_locked(coordinator, request) is stale


def test_parent_pruning_removes_physical_bindings_and_keeps_other_catalog():
    coordinator = CompletionCoordinator("trino", "trino", provider=FakeProvider())
    removed, kept = ("lake", "sales", "orders"), ("hive", "sales", "orders")
    coordinator._table_bindings.update(removed=removed, kept=kept)
    coordinator._physical_columns.update({json.dumps(removed): ("old",), json.dumps(kept): ("id",)})
    try:
        with coordinator._lock:
            completion_cache.prune_locked(coordinator, {("catalog", "", ""): ("hive",)})
        assert coordinator._table_bindings == {"kept": kept}
        assert coordinator._physical_columns == {json.dumps(kept): ("id",)}
        assert coordinator.provider.calls == []
    finally:
        close(coordinator)


@pytest.mark.parametrize(
    ("backend", "identity", "rendered"),
    [
        ("gp", ("", "", "orders"), '"orders"'),
        ("trino", ("lake", "sales", "orders"), '"lake"."sales"."orders"'),
    ],
)
def test_refresh_renders_only_certified_namespace_parts(backend, identity, rendered, monkeypatch):
    coordinator = CompletionCoordinator(backend, backend, provider=FakeProvider())
    coordinator._physical_columns[json.dumps(identity)] = ("id",)
    refreshed = []
    monkeypatch.setattr(coordinator, "_columns_for_table", refreshed.append)
    try:
        refresh_used_columns(coordinator, [("table", *identity)])
        assert refreshed == [rendered]
    finally:
        close(coordinator)


@pytest.mark.parametrize("persistent", [False, True])
def test_successful_drop_retires_only_target_columns_without_backend_reads(tmp_path, persistent):
    journal = QueryJournal(tmp_path)
    store = MetadataStore(tmp_path, "gp") if persistent else None
    provider = FakeProvider()
    discovery = BackgroundMetadata(
        "gp", "gp", provider, store, journal=journal, on_error=lambda exc: None
    )
    coordinator = CompletionCoordinator("gp", "gp", provider=provider, discovery=discovery)
    dropped, kept = json.dumps(("", "sales", "orders")), json.dumps(("", "other", "audit"))
    coordinator._physical_columns.update({dropped: ("old",), kept: ("id",)})
    if store is not None:
        store.save_columns(dropped, ("old",))
        store.save_columns(kept, ("id",))
    try:
        with journal.action(
            "gp",
            "gp",
            "user",
            user_sql="DROP TABLE sales.orders",
            context={"metadata": {"schema": "sales"}},
        ):
            pass
        discovery._consume_history()
        assert coordinator._physical_columns == {kept: ("id",)}
        if store is not None:
            assert store.column_names(dropped) is None
            assert store.column_names(kept) == ("id",)
        remove_columns(coordinator, [("schema", "", "unused", "unused")])
        assert coordinator._physical_columns == {kept: ("id",)}
        assert provider.calls == []
    finally:
        close(coordinator)


@pytest.mark.parametrize("replace_entry", [False, True])
def test_reentrant_pool_notifications_skip_retired_entry_or_removed_owner(replace_entry):
    pool = completion_pool.CompletionCoordinatorPool()
    coordinator, calls = SimpleNamespace(), []
    entry = completion_pool._CoordinatorPoolEntry(coordinator)
    pool._entries["gp"] = entry

    def first(*args):
        calls.append("first")
        if replace_entry:
            pool._entries["gp"] = completion_pool._CoordinatorPoolEntry(SimpleNamespace())
        else:
            entry.owners.pop("removed")

    entry.owners.update(
        {
            "first": completion_pool._Owner(on_state=first),
            "removed": completion_pool._Owner(on_complete=lambda: calls.append("removed")),
        }
    )
    pool._notify("gp", entry)
    assert calls == ["first"]
    pool._notify("stale", entry)
    assert calls == ["first"]


def test_legacy_pool_owner_receives_completion_notification():
    pool, calls = completion_pool.CompletionCoordinatorPool(), []
    entry = completion_pool._CoordinatorPoolEntry(SimpleNamespace())
    entry.owners["legacy"] = completion_pool._Owner(on_complete=lambda: calls.append("done"))
    pool._entries["gp"] = entry
    pool._notify("gp", entry)
    assert calls == ["done"]


@pytest.mark.parametrize("failure", ["incomplete", "unavailable"])
def test_pool_reports_persistent_startup_fault_privately_before_bootstrap(monkeypatch, failure):
    warnings, delivered, starts = [], [], []
    journal = SimpleNamespace(metadata_warning=warnings.append)
    pool = completion_pool.CompletionCoordinatorPool(state_directory="unused", journal=journal)
    discovery = SimpleNamespace(
        incomplete={("schema", "", "")},
        start=lambda **kwargs: starts.append(kwargs),
        finish_startup=lambda: starts.append("finished"),
    )

    def bootstrap(**kwargs):
        starts.append(kwargs["refresh"])
        if "on_success" in kwargs:
            kwargs["on_success"](None)

    coordinator = SimpleNamespace(
        connection_key="gp",
        backend="gp",
        discovery=None,
        start_bootstrap=bootstrap,
        bind_discovery=lambda: None,
        invalidate_scopes=lambda scopes: None,
    )
    entry = completion_pool._CoordinatorPoolEntry(coordinator)
    entry.owners["owner"] = completion_pool._Owner(
        on_error=lambda result, exc: delivered.append(exc)
    )
    pool._entries["gp"] = entry

    def persistent(*args, **kwargs):
        if failure == "unavailable":
            message = "private storage unavailable"
            raise OSError(message)
        return discovery

    monkeypatch.setattr(
        completion_pool,
        "_api",
        lambda: SimpleNamespace(
            provider_for_backend=lambda backend: FakeProvider(),
            JournalMetadataProvider=lambda provider, *args: provider,
            persistent_discovery=persistent,
            CompletionResult=CompletionResult,
            CompletionRequest=CompletionRequest,
            IncompleteMetadataError=RuntimeError,
        ),
    )
    pool._start("gp", entry)
    assert warnings == delivered
    assert len(warnings) == 1
    assert True in starts
    assert ("finished" in starts) is (failure == "incomplete")
