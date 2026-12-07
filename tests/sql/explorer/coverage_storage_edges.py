"""Private metadata recovery and conservative namespace fallback regressions."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pandas as pd
import pytest
from analytics_toolkit.sql.execution.cancellation import AsyncSqlCancelled, SqlCancellationScope
from analytics_toolkit.sql_explorer import completion, completion_candidates
from analytics_toolkit.sql_explorer.background_metadata import BackgroundMetadata
from analytics_toolkit.sql_explorer.completion import CompletionCoordinator, CompletionRequest
from analytics_toolkit.sql_explorer.journal import QueryJournal
from analytics_toolkit.sql_explorer.journal_workers import cancel_metadata
from analytics_toolkit.sql_explorer.metadata_coverage import _table_scope_keys, scope_keys
from analytics_toolkit.sql_explorer.metadata_providers import GreenplumCompletionProvider
from analytics_toolkit.sql_explorer.metadata_store import MetadataStore
from analytics_toolkit.sql_explorer.metadata_usage import ReferenceContext, _unqualified

from tests.sql._support.completion import FakeProvider, _wait_for


def close(coordinator):
    coordinator.stop()
    _wait_for(lambda: coordinator.is_stopped)


def test_history_boundary_lookup_does_not_create_a_missing_journal(tmp_path):
    store = QueryJournal(tmp_path).store("gp")
    assert not store.path.exists()
    assert store.completion_sequence_before("2026-01-01T00:00:00Z") == 0
    assert not store.path.exists()


def test_failed_cancel_is_private_and_does_not_replace_user_control_flow(tmp_path, capsys):
    journal = QueryJournal(tmp_path)
    scope = SqlCancellationScope()
    scope.register_alias("gp")
    failure = ConnectionError("cancellation transport unavailable")

    def cancel(_scope):
        raise failure

    cancel_metadata(scope, journal, "gp", "gp", cancel)
    captured = capsys.readouterr()
    assert captured.out == captured.err == ""
    assert journal.take_warning() is None
    diagnostic = json.loads((journal.directory / "metadata-diagnostics.jsonl").read_text())
    assert diagnostic["type"] == "ConnectionError"
    assert diagnostic["message"] == str(failure)


def test_unknown_metadata_kind_and_namespace_do_not_schedule_guessed_tables():
    assert (
        scope_keys(
            "column", None, None, backend="trino", context={}, snapshots={}, default_catalog=None
        )
        is None
    )
    assert _table_scope_keys("lake", None, ("sales",)) is None


@pytest.mark.parametrize("values", [[], [None]])
def test_empty_or_null_current_schema_never_falls_back_to_public(monkeypatch, values):
    queries = []

    def read(alias, query):
        assert alias == "gp"
        queries.append(query)
        return pd.DataFrame({"schema": values})

    monkeypatch.setattr(completion, "_metadata_frame", read)
    assert GreenplumCompletionProvider().resolve_reference("gp", "") is None
    assert queries == ["SELECT current_schema()"]


@pytest.mark.parametrize("bad_key", [json.dumps({"future": "format"}), json.dumps(["short"])])
def test_parent_pruning_does_not_guess_the_identity_of_unknown_column_keys(tmp_path, bad_key):
    store = MetadataStore(tmp_path, "gp")
    removed = json.dumps(("old", "sales", "orders"))
    retained = json.dumps(("current", "sales", "orders"))
    for key in (bad_key, removed, retained):
        store.save_columns(key, ("id",))
    store.update(("catalog", "", ""), ("current",))
    assert store.column_names(removed) is None
    assert store.column_names(retained) == ("id",)
    assert store.column_names(bad_key) == ("id",)


@pytest.mark.parametrize("backend", ["gp", "ch"])
def test_unresolved_unqualified_reference_does_not_invent_a_default_schema(backend):
    context = ReferenceContext(backend, {}, {}, lambda *args: None, False)
    assert _unqualified("orders", "", context) is None


def make_coordinator(tmp_path):
    journal, store = QueryJournal(tmp_path), MetadataStore(tmp_path, "gp")
    provider = FakeProvider()
    discovery = BackgroundMetadata(
        "gp", "gp", provider, store, journal=journal, on_error=lambda exc: None
    )
    coordinator = CompletionCoordinator(
        "gp", "gp", provider=provider, discovery=discovery, journal=journal
    )
    return coordinator, store, journal


def test_failed_column_snapshot_write_retains_live_names_and_private_diagnostic(
    tmp_path, monkeypatch
):
    coordinator, store, journal = make_coordinator(tmp_path)
    calls = []

    def read(*args):
        calls.append(args)
        return ("fresh",)

    def fail_write(*args):
        message = "column snapshot is read only"
        raise OSError(message)

    monkeypatch.setattr(completion, "table_column_names", read)
    monkeypatch.setattr(store, "save_columns", fail_write)
    try:
        assert coordinator._columns_for_table("sales.orders") == ("fresh",)
        assert coordinator._columns_for_table('"sales"."orders"') == ("fresh",)
        assert len(calls) == 1
        assert journal.take_warning() is None
        assert (
            "column snapshot is read only"
            in (journal.directory / "metadata-diagnostics.jsonl").read_text()
        )
    finally:
        close(coordinator)


@pytest.mark.parametrize("cancelled", [False, True])
def test_cancellation_beats_cached_columns_but_an_outage_can_offer_them(
    tmp_path, monkeypatch, cancelled
):
    coordinator, _store, journal = make_coordinator(tmp_path)
    key = json.dumps(("", "sales", "orders"))
    coordinator._physical_columns[key] = ("certified",)
    coordinator._stale_columns.add(key)
    failure = AsyncSqlCancelled("cancelled") if cancelled else ConnectionError("probe unavailable")

    def read(*args):
        raise failure

    monkeypatch.setattr(completion, "table_column_names", read)
    try:
        if cancelled:
            with pytest.raises(AsyncSqlCancelled, match="cancelled") as caught:
                coordinator._columns_for_table("sales.orders")
            assert caught.value is failure
        else:
            result = coordinator._columns_for_table("sales.orders")
            assert result == ("certified",)
            assert not result.complete
            assert not result.extracted
            assert (
                "probe unavailable"
                in (journal.directory / "metadata-diagnostics.jsonl").read_text()
            )
        assert coordinator._physical_columns[key] == ("certified",)
        assert key in coordinator._stale_columns
        assert journal.take_warning() is None
    finally:
        close(coordinator)


def test_revoke_unknown_owner_preserves_standalone_coordinator_compatibility():
    coordinator = CompletionCoordinator("gp", "gp", provider=FakeProvider())
    replies = []
    try:
        coordinator.revoke_owner("unknown")
        assert coordinator._owners is None
        coordinator.enqueue(
            CompletionRequest("gp", "gp", "keyword", "sel"),
            owner_id="unmanaged",
            on_success=replies.append,
        )
        assert replies[0].suggestions == ("select",)
        assert coordinator.provider.calls == []
    finally:
        close(coordinator)


def test_mixed_candidate_cache_still_filters_nonmatching_table_names():
    request = CompletionRequest("gp", "gp", "table", "or", schema="sales")
    context = SimpleNamespace(request=request, local_relations=())
    coordinator = SimpleNamespace(cached=lambda _: ("orders", "users"))
    assert completion_candidates.relation_candidates(context, coordinator) == {
        "orders": ("table", "orders")
    }
