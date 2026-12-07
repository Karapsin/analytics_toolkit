"""Metadata is fetched for a used scope and persisted without timer-driven reads."""

from __future__ import annotations

import json
from dataclasses import replace
from types import SimpleNamespace

import pytest
from analytics_toolkit.sql_explorer import completion
from analytics_toolkit.sql_explorer.background_metadata import BackgroundMetadata
from analytics_toolkit.sql_explorer.completion import CompletionCoordinator, CompletionRequest
from analytics_toolkit.sql_explorer.metadata_ledger import MetadataLedger
from analytics_toolkit.sql_explorer.metadata_store import MetadataStore

from tests.sql._support.completion import FakeProvider, _wait_for


class DemandProvider(FakeProvider):
    def __init__(self):
        super().__init__()
        self.reads = []

    def list_catalogs(self, **kwargs):
        self.reads.append(("catalog",))
        return ("iceberg", "other")

    def list_schemas(self, **kwargs):
        self.reads.append(("schema", kwargs.get("catalog")))
        return ("public", "unused")

    def list_tables(self, **kwargs):
        self.reads.append(("table", kwargs.get("catalog"), kwargs.get("schema"), kwargs["prefix"]))
        return ("orders", "users")


@pytest.mark.parametrize(
    ("backend", "top"), [("gp", "schema"), ("ch", "schema"), ("trino", "catalog")]
)
def test_startup_reads_only_top_level_even_with_saved_descendants(tmp_path, backend, top):
    store = MetadataStore(tmp_path, backend)
    store.save({("schema", "iceberg", ""): ("public",), ("table", "iceberg", "public"): ("old",)})
    provider = DemandProvider()
    discovery = BackgroundMetadata(
        backend,
        backend,
        provider,
        store,
        on_error=lambda exc: pytest.fail(str(exc)),
        context={"database": "public"},
    )
    try:
        assert discovery._discover(0)
        assert not discovery._discover(0)
        assert len(provider.reads) == 1
        assert provider.reads[0][0] == top
        assert not any(read[0] == "table" for read in provider.reads)
    finally:
        discovery.stop()


def test_column_names_including_empty_results_survive_coordinator_restart(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(
        completion, "table_column_names", lambda key, table: calls.append(table) or ()
    )
    store = MetadataStore(tmp_path, "gp")
    for _ in range(2):
        discovery = BackgroundMetadata(
            "gp",
            "gp",
            DemandProvider(),
            store,
            on_error=lambda exc: pytest.fail(str(exc)),
            context={"schema": "public"},
        )
        coordinator = CompletionCoordinator(
            "gp", "gp", provider=DemandProvider(), discovery=discovery
        )
        try:
            assert coordinator._columns_for_table("public.empty") == ()
        finally:
            coordinator.stop()
            _wait_for(lambda coordinator=coordinator: coordinator.is_stopped)
    assert calls == ["public.empty"]


def test_acceptance_frequency_persists_and_is_namespace_scoped(tmp_path):
    store = MetadataStore(tmp_path, "gp")
    request = CompletionRequest("gp", "gp", "table", "", schema="x")
    for first in (True, False):
        discovery = BackgroundMetadata(
            "gp",
            "gp",
            DemandProvider(),
            store,
            on_error=lambda exc: pytest.fail(str(exc)),
            context={"schema": "public"},
        )
        coordinator = CompletionCoordinator(
            "gp", "gp", provider=DemandProvider(), discovery=discovery
        )
        try:
            if first:
                coordinator.record_completion(request, "users")
                coordinator.record_completion(request, "users")
            assert coordinator.rank_suggestions(request, ("orders", "users")) == ("users", "orders")
            assert coordinator.rank_suggestions(
                replace(request, schema="y"), ("users", "orders")
            ) == ("orders", "users")
        finally:
            coordinator.stop()
            _wait_for(lambda coordinator=coordinator: coordinator.is_stopped)


def test_saved_table_request_has_no_time_expiry(monkeypatch):
    coordinator = CompletionCoordinator("gp", "gp", provider=DemandProvider())
    request = CompletionRequest("gp", "gp", "table", "", schema="x")
    try:
        coordinator._store_result(request, ("orders", "users"))
        monkeypatch.setattr(completion, "monotonic", lambda: 10**12)
        assert coordinator.cached(replace(request, prefix="u")) == ("users",)
    finally:
        coordinator.stop()
        _wait_for(lambda: coordinator.is_stopped)


def test_active_demand_waits_for_lease_then_recovers_without_aging_other_scopes(tmp_path):
    store = MetadataStore(tmp_path, "gp")
    first = MetadataLedger(store)
    top = ("schema", "", "")
    unused = ("table", "", "unused")
    first.ensure([top, unused])
    ticket = first.claim(100, keys=(top,))
    assert ticket is not None
    second = MetadataLedger(store)
    second.request_retry([top])
    assert second.claim(101, keys=(top,)) is None
    assert second.pending_delay((top,), 101) == 5.0
    recovered = second.claim(401, keys=(top,))
    assert recovered is not None
    assert recovered.key == top
    assert second.finish(recovered, ("public",), 402)
    assert second.pending_delay((top,), 403) is None
    assert unused not in store.load()
    first.close()
    second.close()


def test_column_frequency_tracks_physical_table_across_alias_changes(tmp_path):
    store = MetadataStore(tmp_path, "gp")
    discovery = BackgroundMetadata(
        "gp",
        "gp",
        DemandProvider(),
        store,
        on_error=lambda exc: pytest.fail(str(exc)),
        context={"schema": "public"},
    )
    coordinator = CompletionCoordinator("gp", "gp", provider=DemandProvider(), discovery=discovery)
    request = CompletionRequest(
        "gp", "gp", "column", "", context="SELECT __explorer_cursor_column__ FROM x.orders a"
    )
    try:
        coordinator.record_completion(request, "a.user_id")
        renamed = replace(request, context="SELECT __explorer_cursor_column__ FROM x.orders b")
        assert coordinator.rank_suggestions(renamed, ("b.id", "b.user_id")) == ("b.user_id", "b.id")
        unrelated = replace(request, context="SELECT __explorer_cursor_column__ FROM y.orders b")
        assert coordinator.rank_suggestions(unrelated, ("b.user_id", "b.id")) == (
            "b.id",
            "b.user_id",
        )
    finally:
        coordinator.stop()
        _wait_for(lambda: coordinator.is_stopped)


def test_failed_frequency_persistence_keeps_session_ranking_private(tmp_path, monkeypatch):
    store = MetadataStore(tmp_path, "gp")
    discovery = BackgroundMetadata(
        "gp", "gp", DemandProvider(), store, on_error=lambda exc: pytest.fail(str(exc))
    )
    coordinator = CompletionCoordinator("gp", "gp", provider=DemandProvider(), discovery=discovery)
    errors = []
    coordinator.journal = SimpleNamespace(warn=errors.append)
    request = CompletionRequest("gp", "gp", "table", "", schema="x")

    def unavailable(*args):
        message = "private storage unavailable"
        raise OSError(message)

    monkeypatch.setattr(store, "accept_completion", unavailable)
    monkeypatch.setattr(store, "acceptance_counts", unavailable)
    try:
        coordinator.record_completion(request, "users")
        assert coordinator.rank_suggestions(request, ("orders", "users")) == ("users", "orders")
        assert len(errors) == 2
    finally:
        coordinator.stop()
        _wait_for(lambda: coordinator.is_stopped)


def test_user_sql_column_refresh_intent_survives_restart_without_deleting_names(
    tmp_path, monkeypatch
):
    store = MetadataStore(tmp_path, "gp")
    key = json.dumps(("", "public", "orders"))
    store.save_columns(key, ("old",))
    discovery = BackgroundMetadata(
        "gp",
        "gp",
        DemandProvider(),
        store,
        on_error=lambda exc: pytest.fail(str(exc)),
        context={"schema": "public"},
    )
    coordinator = CompletionCoordinator("gp", "gp", provider=DemandProvider(), discovery=discovery)
    coordinator._invalidate_column_objects([("table", "", "public", "orders")])
    coordinator.stop()
    _wait_for(lambda: coordinator.is_stopped)
    assert store.column_names(key) == ("old",)
    assert store.columns_stale(key)
    calls = []
    monkeypatch.setattr(
        completion, "table_column_names", lambda key, table: calls.append(table) or ("old", "new")
    )
    reopened = BackgroundMetadata(
        "gp",
        "gp",
        DemandProvider(),
        store,
        on_error=lambda exc: pytest.fail(str(exc)),
        context={"schema": "public"},
    )
    coordinator = CompletionCoordinator("gp", "gp", provider=DemandProvider(), discovery=reopened)
    try:
        assert calls == []
        assert coordinator._columns_for_table("public.orders") == ("old", "new")
        assert calls == ["public.orders"]
        assert not store.columns_stale(key)
    finally:
        coordinator.stop()
        _wait_for(lambda: coordinator.is_stopped)


def test_unqualified_gp_metadata_uses_lazy_current_schema_instead_of_guessed_public(tmp_path):
    class Provider(DemandProvider):
        def resolve_reference(self, connection_key, name):
            assert name == ""
            self.reads.append(("current_schema",))
            return "", "user_schema"

    store = MetadataStore(tmp_path, "gp")
    store.save({("table", "", "public"): ("wrong",)})
    provider = Provider()
    discovery = BackgroundMetadata(
        "gp", "gp", provider, store, on_error=lambda exc: pytest.fail(str(exc))
    )
    coordinator = CompletionCoordinator("gp", "gp", provider=provider, discovery=discovery)
    request = CompletionRequest("gp", "gp", "table", "")
    try:
        assert coordinator.cached(request) is None
        assert provider.reads == []
        assert coordinator._run(request) == ("orders", "users")
        assert provider.reads == [("current_schema",), ("table", "", "user_schema", "")]
        assert "schema" not in discovery.context
        assert coordinator._resolved_namespace == ("", "user_schema")
    finally:
        coordinator.stop()
        _wait_for(lambda: coordinator.is_stopped)


def test_interactive_certification_retires_stale_claim_and_clears_incompleteness(tmp_path):
    store = MetadataStore(tmp_path, "gp")
    discovery = BackgroundMetadata(
        "gp", "gp", DemandProvider(), store, on_error=lambda exc: pytest.fail(str(exc))
    )
    key = ("table", "", "public")
    discovery.ledger.ensure([key])
    ticket = discovery.ledger.claim(100, keys=(key,))
    assert ticket is not None
    discovery.incomplete.add(key)
    try:
        discovery.record_listing("table", None, "public", ("fresh",))
        assert discovery.incomplete == set()
        assert discovery.cached("table", schema="public") == ("fresh",)
        assert store.load()[key] == ("fresh",)
        assert not discovery.ledger.finish(ticket, ("late",), 101)
        assert store.load()[key] == ("fresh",)
    finally:
        discovery.stop()


def test_failure_in_new_namespace_does_not_mark_its_cached_ancestors_incomplete():
    provider = DemandProvider()
    discovery = BackgroundMetadata(
        "trino", "trino", provider, None, on_error=lambda exc: pytest.fail(str(exc))
    )
    discovery._snapshots[("catalog", "", "")] = ("old",)
    try:
        discovery.note_incomplete("table", "new", "schema")
        assert discovery.incomplete == {("table", "new", "schema")}
        assert provider.reads == []
        assert not discovery._wake.is_set()
    finally:
        discovery.stop()


def test_derived_completion_history_never_persists_source_sql(tmp_path):
    store = MetadataStore(tmp_path, "gp")
    discovery = BackgroundMetadata(
        "gp", "gp", DemandProvider(), store, on_error=lambda exc: pytest.fail(str(exc))
    )
    coordinator = CompletionCoordinator("gp", "gp", provider=DemandProvider(), discovery=discovery)
    request = CompletionRequest("gp", "gp", "column", "", context="SELECT 'private literal' FROM (")
    try:
        coordinator.record_completion(request, "id")
        assert "private literal" not in str(store.acceptance_counts())
        assert coordinator.rank_suggestions(request, ("another", "id")) == ("id", "another")
    finally:
        coordinator.stop()
        _wait_for(lambda: coordinator.is_stopped)
