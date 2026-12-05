"""Unqualified columns use the physical search-path relation, never current_schema guesses."""

from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor
from threading import Event

import pytest
from analytics_toolkit.sql.execution.cancellation import AsyncSqlCancelled
from analytics_toolkit.sql_explorer import completion
from analytics_toolkit.sql_explorer.background_metadata import BackgroundMetadata
from analytics_toolkit.sql_explorer.completion import CompletionCoordinator, CompletionRequest
from analytics_toolkit.sql_explorer.metadata_listing import IncompleteMetadataError
from analytics_toolkit.sql_explorer.metadata_store import MetadataStore

from tests.sql._support.completion import FakeProvider, _wait_for


class SearchPathProvider(FakeProvider):
    def __init__(self):
        super().__init__()
        self.bound_schema = "public"
        self.resolutions = []

    def resolve_reference(self, connection_key, name):
        self.resolutions.append(name)
        return ("", self.bound_schema) if name == "orders" else None


def coordinator_for(store, provider):
    discovery = BackgroundMetadata(
        "gp",
        "gp",
        provider,
        store,
        context={"schema": "x"},
        on_error=lambda exc: pytest.fail(str(exc)),
    )
    return CompletionCoordinator("gp", "gp", provider=provider, discovery=discovery)


def close(coordinator):
    coordinator.stop()
    _wait_for(lambda: coordinator.is_stopped)


def test_search_path_fallback_never_leaks_persisted_columns_to_explicit_schema_after_restart(
    tmp_path, monkeypatch
):
    store = MetadataStore(tmp_path, "gp")
    provider = SearchPathProvider()
    reads = []
    created = [False]

    def columns(key, table):
        reads.append(table)
        if table == '"public"."orders"':
            return ("id", "public_only")
        if table in {"x.orders", '"x"."orders"'} and created[0]:
            return ("id", "x_only")
        message = "x.orders does not exist"
        raise LookupError(message)

    monkeypatch.setattr(completion, "table_column_names", columns)
    request = CompletionRequest(
        "gp", "gp", "column", "", context="SELECT __explorer_cursor_column__ FROM orders"
    )
    first = coordinator_for(store, provider)
    try:
        assert first._columns_for_table("orders") == ("id", "public_only")
        assert reads == ['"public"."orders"']
        first.record_completion(request, "public_only")
        assert provider.resolutions == ["orders"]
        assert store.column_names(json.dumps(("", "public", "orders"))) == ("id", "public_only")
        assert store.column_names(json.dumps(("", "x", "orders"))) is None
    finally:
        close(first)

    second = coordinator_for(store, provider)
    try:
        # Ranking cannot discover or guess a physical relation before worker binding.
        assert second.rank_suggestions(request, ("public_only", "aaa")) == ("aaa", "public_only")
        assert provider.resolutions == ["orders"]
        assert second._columns_for_table("orders") == ("id", "public_only")
        assert reads == ['"public"."orders"']
        assert provider.resolutions == ["orders", "orders"]
        assert second.rank_suggestions(request, ("aaa", "public_only")) == ("public_only", "aaa")
        with pytest.raises(LookupError, match="does not exist"):
            second._columns_for_table("x.orders")
        assert store.column_names(json.dumps(("", "x", "orders"))) is None
        assert provider.resolutions == ["orders", "orders"]

        # A newly created nearer relation must shadow the formerly bound public table.
        created[0], provider.bound_schema = True, "x"
        second._invalidate_column_objects([("table", "", "x", "orders")])
        assert "orders" not in second._table_bindings
        assert second._columns_for_table("orders") == ("id", "x_only")
        assert provider.resolutions == ["orders", "orders", "orders"]
        assert reads[-1] == '"x"."orders"'
        assert store.column_names(json.dumps(("", "x", "orders"))) == ("id", "x_only")
        assert store.column_names(json.dumps(("", "public", "orders"))) == ("id", "public_only")
        assert second.rank_suggestions(request, ("x_only", "aaa")) == ("aaa", "x_only")
    finally:
        close(second)


def test_missing_physical_binding_never_reads_columns_or_uses_guessed_cache(tmp_path, monkeypatch):
    store = MetadataStore(tmp_path, "gp")
    store.save_columns(json.dumps(("", "x", "missing")), ("wrong",))
    provider = SearchPathProvider()
    coordinator = coordinator_for(store, provider)
    monkeypatch.setattr(
        completion,
        "table_column_names",
        lambda *args: pytest.fail("unbound physical relation was probed"),
    )
    try:
        with pytest.raises(IncompleteMetadataError, match="Physical"):
            coordinator._columns_for_table("missing")
        assert provider.resolutions == ["missing"]
        assert coordinator._table_bindings == {}
    finally:
        close(coordinator)


@pytest.mark.parametrize(
    ("source", "raw", "qualified"),
    [
        ('"Odd.Table"', "Odd.Table", '"public"."Odd.Table"'),
        ('"Mixed Name"', "Mixed Name", '"public"."Mixed Name"'),
        ('"a""b"', 'a"b', '"public"."a""b"'),
    ],
)
def test_unqualified_binding_preserves_quoted_physical_name(
    tmp_path, monkeypatch, source, raw, qualified
):
    provider = SearchPathProvider()

    def resolve(key, name):
        provider.resolutions.append(name)
        return "", "public"

    provider.resolve_reference = resolve
    coordinator = coordinator_for(MetadataStore(tmp_path, "gp"), provider)
    reads = []

    def columns(key, table):
        reads.append(table)
        return ("id",)

    monkeypatch.setattr(completion, "table_column_names", columns)
    try:
        assert coordinator._columns_for_table(source) == ("id",)
        assert provider.resolutions == [raw]
        assert coordinator._table_bindings[raw] == ("", "public", raw)
        assert reads == [qualified]
    finally:
        close(coordinator)


@pytest.mark.parametrize("table", ['""', '"".orders', '"".public.orders', "UNNEST(ARRAY[1])"])
def test_derived_or_empty_physical_names_never_trigger_metadata_queries(
    tmp_path, monkeypatch, table
):
    provider = SearchPathProvider()
    coordinator = coordinator_for(MetadataStore(tmp_path, "gp"), provider)
    monkeypatch.setattr(
        completion,
        "table_column_names",
        lambda *args: pytest.fail("invalid physical name was probed"),
    )
    try:
        with pytest.raises(ValueError, match=r"Derived relation|must not be empty"):
            coordinator._columns_for_table(table)
        assert provider.resolutions == []
    finally:
        close(coordinator)


@pytest.mark.parametrize(
    "statement",
    [
        "WITH orders AS (SELECT 1 AS id) SELECT __explorer_cursor_column__ FROM orders",
        "SELECT __explorer_cursor_column__ FROM (SELECT 1 AS id) AS orders",
        "SELECT __explorer_cursor_column__ FROM UNNEST(ARRAY[1]) AS orders(id)",
    ],
)
def test_cte_and_derived_aliases_never_borrow_a_physical_table_frequency_identity(
    tmp_path, statement
):
    store = MetadataStore(tmp_path, "gp")
    provider = SearchPathProvider()
    coordinator = coordinator_for(store, provider)
    coordinator._table_bindings["orders"] = ("", "public", "orders")
    request = CompletionRequest("gp", "gp", "column", "", context=statement)
    try:
        coordinator.record_completion(request, "id")
        key, count = next(iter(store.acceptance_counts().items()))
        identity = json.loads(key)
        assert count == 1
        assert identity[0] == "local_column"
        assert identity[3].startswith("local:")
        assert coordinator.rank_suggestions(request, ("aaa", "id")) == ("id", "aaa")
        assert provider.resolutions == []
    finally:
        close(coordinator)


def test_binding_invalidated_during_resolution_cannot_certify_old_columns(tmp_path, monkeypatch):
    entered, release = Event(), Event()

    class SlowProvider(SearchPathProvider):
        def resolve_reference(self, connection_key, name):
            result = super().resolve_reference(connection_key, name)
            if len(self.resolutions) == 1:
                entered.set()
                assert release.wait(3)
            return result

    store = MetadataStore(tmp_path, "gp")
    provider = SlowProvider()
    coordinator = coordinator_for(store, provider)
    monkeypatch.setattr(completion, "table_column_names", lambda key, table: (table,))
    try:
        with ThreadPoolExecutor(max_workers=1) as executor:
            pending = executor.submit(coordinator._columns_for_table, "orders")
            try:
                assert entered.wait(2)
                provider.bound_schema = "x"
                coordinator._invalidate_column_objects([("table", "", "x", "orders")])
            finally:
                release.set()
            with pytest.raises(AsyncSqlCancelled):
                pending.result(timeout=3)
        assert coordinator._table_bindings == {}
        assert store.column_names(json.dumps(("", "public", "orders"))) is None
        assert coordinator._columns_for_table("orders") == ('"x"."orders"',)
        assert coordinator._table_bindings["orders"] == ("", "x", "orders")
    finally:
        release.set()
        close(coordinator)


def test_unique_unqualified_join_column_reuses_its_certified_physical_frequency(
    tmp_path, monkeypatch
):
    class Provider(SearchPathProvider):
        def resolve_reference(self, connection_key, name):
            self.resolutions.append(name)
            return "", "public" if name == "orders" else "accounts"

    store = MetadataStore(tmp_path, "gp")
    provider = Provider()
    coordinator = coordinator_for(store, provider)
    monkeypatch.setattr(
        completion,
        "table_column_names",
        lambda key, table: ("id", "order_id") if "orders" in table else ("id", "user_id"),
    )
    single = CompletionRequest(
        "gp", "gp", "column", "", context="SELECT __explorer_cursor_column__ FROM orders"
    )
    joined = CompletionRequest(
        "gp",
        "gp",
        "column",
        "",
        context="SELECT __explorer_cursor_column__ FROM orders o JOIN users u ON o.id = u.id",
    )
    try:
        coordinator._columns_for_table("orders")
        coordinator._columns_for_table("users")
        coordinator.record_completion(single, "order_id")
        assert coordinator.rank_suggestions(joined, ("aaa", "order_id")) == ("order_id", "aaa")
        coordinator.record_completion(joined, "order_id")
        assert provider.resolutions == ["orders", "users"]
        counts = store.acceptance_counts()
        assert len(counts) == 1
        key, count = next(iter(counts.items()))
        assert json.loads(key)[1:4] == ["", "public", "orders"]
        assert count == 2
    finally:
        close(coordinator)
