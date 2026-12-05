"""Completion owners reject retired work and retain bounded reusable metadata."""

from __future__ import annotations

from dataclasses import replace

import pytest
from analytics_toolkit.sql_explorer.background_metadata import BackgroundMetadata
from analytics_toolkit.sql_explorer.completion import CompletionCoordinator, CompletionRequest
from analytics_toolkit.sql_explorer.metadata_listing import IncompleteMetadataError

from tests.sql._support.completion import FakeProvider, _wait_for


def close(coordinator):
    coordinator.stop()
    _wait_for(lambda: coordinator.is_stopped)


def test_completed_bootstrap_is_reused_and_a_retired_owner_cannot_serve_or_accept_requests():
    provider = FakeProvider()
    coordinator = CompletionCoordinator("gp", "gp", provider=provider)
    request = CompletionRequest("gp", "gp", "schema", "")
    try:
        coordinator._store_result(request, ("sales",))
        coordinator._recover_background()
        coordinator.start_bootstrap()
        assert coordinator.cached(request) == ("sales",)
        assert provider.calls == []
        close(coordinator)
        assert coordinator.cached(request) is None
        with pytest.raises(RuntimeError, match="stopped; reacquire"):
            coordinator.enqueue(request)
        assert provider.calls == []
    finally:
        close(coordinator)


def test_owner_retired_during_cache_lookup_cannot_register_late_metadata_work(monkeypatch):
    provider = FakeProvider()
    coordinator = CompletionCoordinator("gp", "gp", provider=provider)
    delivered = []

    def close_while_looking_up(_request):
        coordinator.stop()

    monkeypatch.setattr(coordinator, "cached", close_while_looking_up)
    try:
        with pytest.raises(RuntimeError, match="stopped; reacquire"):
            coordinator.enqueue(
                CompletionRequest("gp", "gp", "table", "", schema="sales"),
                on_success=delivered.append,
            )
        assert delivered == []
        assert provider.calls == []
    finally:
        close(coordinator)


def test_derived_projection_cache_evicts_old_contexts_without_losing_table_names():
    coordinator = CompletionCoordinator("gp", "gp", provider=FakeProvider())
    table = CompletionRequest("gp", "gp", "table", "", schema="sales")
    first = CompletionRequest(
        "gp", "gp", "column", "", context="SELECT __explorer_cursor_column__ FROM sales.t0"
    )
    try:
        coordinator._store_result(table, ("orders",))
        for index in range(65):
            request = replace(
                first, context=f"SELECT __explorer_cursor_column__ FROM sales.t{index}"
            )
            coordinator._store_result(request, (f"column_{index}",))
        assert coordinator.cached(first) is None
        assert coordinator.cached(
            replace(first, context="SELECT __explorer_cursor_column__ FROM sales.t1")
        ) == ("column_1",)
        assert coordinator.cached(request) == ("column_64",)
        assert coordinator.cached(table) == ("orders",)
    finally:
        close(coordinator)


def test_namespace_ddl_forgets_session_resolution_but_references_preserve_it():
    discovery = BackgroundMetadata(
        "trino",
        "trino",
        FakeProvider(),
        None,
        context={"catalog": "iceberg", "schema": "new"},
        on_error=lambda exc: None,
    )
    coordinator = CompletionCoordinator(
        "trino", "trino", provider=FakeProvider(), discovery=discovery
    )
    try:
        coordinator._resolved_namespace = ("iceberg", "old")
        coordinator._table_bindings["orders"] = ("iceberg", "old", "orders")
        coordinator.invalidate_scopes({("schema", "iceberg", "old"): "reference"})
        assert coordinator._default_namespace() == ("iceberg", "old")
        assert coordinator._table_bindings["orders"] == ("iceberg", "old", "orders")
        coordinator.invalidate_scopes({("schema", "iceberg", "old"): "ddl"})
        assert coordinator._default_namespace() == ("iceberg", "new")
        assert coordinator._table_bindings == {}
    finally:
        close(coordinator)


def test_missing_session_namespace_fails_without_table_reads_then_recovers_on_new_demand():
    class Provider(FakeProvider):
        namespace = None
        resolutions = 0

        def resolve_reference(self, _key, _name):
            self.resolutions += 1
            return self.namespace

    provider = Provider()
    discovery = BackgroundMetadata(
        "trino", "trino", provider, None, context={"identity": "session"}, on_error=lambda exc: None
    )
    coordinator = CompletionCoordinator("trino", "trino", provider=provider, discovery=discovery)
    errors, results = [], []
    request = CompletionRequest("trino", "trino", "table", "")
    try:
        coordinator.enqueue(request, on_error=lambda _result, exc: errors.append(exc))
        _wait_for(lambda: bool(errors))
        assert isinstance(errors[0], IncompleteMetadataError)
        assert results == []
        assert provider.table_calls == []
        provider.namespace = ("iceberg", "sales")
        coordinator.enqueue(request, on_success=results.append)
        _wait_for(lambda: bool(results))
        assert "sample_one" in results[0].suggestions
        assert provider.table_calls == [("", "sales", "iceberg")]
        # Once certified, another use needs no additional namespace query.
        assert coordinator._run(request) == results[0].suggestions
        assert coordinator._default_namespace() == ("iceberg", "sales")
        assert provider.resolutions == 2
    finally:
        close(coordinator)
