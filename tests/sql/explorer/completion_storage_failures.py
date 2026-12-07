"""Ranking and physical columns survive optional cache failures without guessing names."""

from __future__ import annotations

from dataclasses import replace
from unittest.mock import Mock

import pytest
from analytics_toolkit.sql_explorer import completion, completion_history
from analytics_toolkit.sql_explorer.background_metadata import BackgroundMetadata
from analytics_toolkit.sql_explorer.completion import CompletionCoordinator, CompletionRequest
from analytics_toolkit.sql_explorer.journal import QueryJournal
from analytics_toolkit.sql_explorer.metadata_listing import IncompleteMetadataError
from analytics_toolkit.sql_explorer.metadata_store import MetadataStore

from tests.sql._support.completion import FakeProvider, _wait_for


def close(coordinator):
    coordinator.stop()
    _wait_for(lambda: coordinator.is_stopped)


def request_columns(coordinator, table):
    results, errors = [], []
    coordinator.enqueue(
        CompletionRequest(
            "trino",
            "trino",
            "column",
            "",
            context=f"SELECT __explorer_cursor_column__ FROM {table}",
        ),
        on_success=results.append,
        on_error=lambda _result, exc: errors.append(exc),
    )
    _wait_for(lambda: bool(results or errors))
    assert errors == []
    return results[0].suggestions


@pytest.mark.parametrize("backend", ["gp", "trino"])
def test_schema_acceptance_ranks_the_same_namespace_independently_of_table_scope(backend):
    coordinator = CompletionCoordinator(backend, backend, provider=FakeProvider())
    catalog = "iceberg" if backend == "trino" else ""
    coordinator._resolved_namespace = (catalog, "public")
    schema = CompletionRequest(backend, backend, "schema", "", catalog=catalog, schema="old")
    namespace = replace(schema, kind="table", schema=None)
    try:
        coordinator.record_completion(schema, "sales")
        assert coordinator.rank_suggestions(replace(schema, schema="new"), ("aaa", "sales")) == (
            "sales",
            "aaa",
        )
        coordinator.record_completion(namespace, "sales.", namespace=True)
        assert coordinator.rank_suggestions(namespace, ("aaa.", "sales."), namespace=True) == (
            "sales.",
            "aaa.",
        )
        assert coordinator.rank_suggestions(replace(schema, catalog="other"), ("aaa", "sales")) == (
            "aaa",
            "sales",
        )
        coordinator._invalidate_column_objects([("table", catalog, "sales", "orders")])
        assert coordinator.rank_suggestions(schema, ("aaa", "sales"))[0] == "sales"
    finally:
        close(coordinator)


def test_unmarked_column_context_has_only_local_frequency_and_never_resolves_a_namespace():
    coordinator = CompletionCoordinator("gp", "gp", provider=FakeProvider())
    request = CompletionRequest("gp", "gp", "column", "", context="SELECT id FROM sales.orders")
    try:
        assert completion_history.resolve_namespace(coordinator, "sales.orders")
        coordinator.record_completion(request, "id")
        assert coordinator.rank_suggestions(request, ("aaa", "id")) == ("id", "aaa")
        physical = replace(request, context="SELECT __explorer_cursor_column__ FROM sales.orders")
        assert coordinator.rank_suggestions(physical, ("aaa", "id")) == ("aaa", "id")
    finally:
        close(coordinator)


def test_fake_provider_without_any_namespace_cannot_guess_an_unqualified_table(monkeypatch):
    discovery = BackgroundMetadata(
        "trino",
        "trino",
        FakeProvider(),
        None,
        context={"identity": "unknown-session"},
        on_error=lambda exc: None,
    )
    coordinator = CompletionCoordinator(
        "trino", "trino", provider=FakeProvider(), discovery=discovery
    )
    monkeypatch.setattr(
        completion, "table_column_names", lambda *_args: pytest.fail("guessed table was probed")
    )
    try:
        with pytest.raises(IncompleteMetadataError, match="Current metadata namespace"):
            coordinator._columns_for_table("orders")
        assert coordinator._table_columns == {}
        assert coordinator._table_bindings == {}
    finally:
        close(coordinator)


@pytest.mark.parametrize("with_journal", [False, True])
def test_column_cache_and_stale_marker_failures_keep_live_physical_results_available(
    tmp_path, monkeypatch, with_journal
):
    class Provider(FakeProvider):
        def resolve_reference(self, _key, _name):
            return "iceberg", "sales"

    provider = Provider()
    store = MetadataStore(tmp_path, "trino")
    journal = QueryJournal(tmp_path) if with_journal else None
    discovery = BackgroundMetadata(
        "trino",
        "trino",
        provider,
        store,
        journal=journal,
        context={"catalog": "iceberg", "schema": "sales"},
        on_error=lambda exc: pytest.fail(str(exc)),
    )
    coordinator = CompletionCoordinator(
        "trino", "trino", provider=provider, discovery=discovery, journal=journal
    )
    monkeypatch.setattr(store, "column_names", Mock(side_effect=OSError("column cache unreadable")))
    monkeypatch.setattr(store, "mark_columns_stale", Mock(side_effect=OSError("stale marker busy")))
    reads = []

    def columns(_key, table):
        reads.append(table)
        return ("old_name",) if len(reads) == 1 else ("new_name",)

    monkeypatch.setattr(completion, "table_column_names", columns)
    try:
        assert request_columns(coordinator, "orders") == ("old_name",)
        assert reads == ['"iceberg"."sales"."orders"']
        # Keep a qualified use too: invalidation must not confuse its cached
        # spelling with an unqualified search-path binding of the same table.
        assert request_columns(coordinator, "iceberg.sales.orders") == ("old_name",)
        assert len(reads) == 1
        if journal:
            with journal.action(
                "trino",
                "trino",
                "user",
                user_sql="ALTER TABLE iceberg.sales.orders ADD COLUMN new_name INTEGER",
            ):
                pass
            discovery._consume_history()
        else:
            coordinator._invalidate_column_objects([("table", "iceberg", "sales", "orders")])
        assert request_columns(coordinator, "iceberg.sales.orders") == ("new_name",)
        assert reads == [
            '"iceberg"."sales"."orders"',
            '"iceberg"."sales"."orders"' if journal else "iceberg.sales.orders",
        ]
        if journal:
            assert journal.take_warning() is None
            diagnostics = (journal.directory / "metadata-diagnostics.jsonl").read_text()
            assert "column cache unreadable" in diagnostics
            assert "stale marker busy" in diagnostics
    finally:
        close(coordinator)


@pytest.mark.parametrize("with_journal", [False, True])
def test_acceptance_storage_failure_falls_back_to_session_ranking(
    tmp_path, monkeypatch, with_journal
):
    store = MetadataStore(tmp_path, "gp")
    journal = QueryJournal(tmp_path) if with_journal else None
    discovery = BackgroundMetadata(
        "gp", "gp", FakeProvider(), store, context={"schema": "sales"}, on_error=lambda exc: None
    )
    coordinator = CompletionCoordinator(
        "gp", "gp", provider=FakeProvider(), discovery=discovery, journal=journal
    )
    monkeypatch.setattr(store, "accept_completion", Mock(side_effect=OSError("usage read only")))
    request = CompletionRequest("gp", "gp", "table", "", schema="sales")
    try:
        coordinator.record_completion(request, "orders")
        assert coordinator.rank_suggestions(request, ("aaa", "orders")) == ("orders", "aaa")
        if journal:
            assert journal.take_warning() is None
            assert (
                "usage read only" in (journal.directory / "metadata-diagnostics.jsonl").read_text()
            )
    finally:
        close(coordinator)
