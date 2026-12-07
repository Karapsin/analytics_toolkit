"""Regressions for metadata durability, cache identity and extraction ownership."""

from __future__ import annotations

import json
from threading import Event

import pytest
from analytics_toolkit.sql_explorer import completion
from analytics_toolkit.sql_explorer.background_metadata import BackgroundMetadata
from analytics_toolkit.sql_explorer.completion import CompletionCoordinator, CompletionRequest
from analytics_toolkit.sql_explorer.journal import QueryJournal
from analytics_toolkit.sql_explorer.metadata_ledger import MetadataLedger
from analytics_toolkit.sql_explorer.metadata_store import MetadataStore

from tests.sql._support.completion import FakeProvider, _wait_for


def make_coordinator(tmp_path, provider=None):
    provider = provider or FakeProvider()
    store = MetadataStore(tmp_path, "gp")
    discovery = BackgroundMetadata("gp", "gp", provider, store, on_error=lambda exc: None)
    return CompletionCoordinator("gp", "gp", provider=provider, discovery=discovery), store


def stop(coordinator):
    coordinator.stop()
    _wait_for(lambda: coordinator.is_stopped)


def test_sibling_prefixes_share_full_namespace_extraction(tmp_path):
    entered, release = Event(), Event()

    class Provider(FakeProvider):
        def list_tables(self, **kwargs):
            self.calls.append("read")
            entered.set()
            assert release.wait(3)
            return ("orders", "users")

    coordinator, _store = make_coordinator(tmp_path, Provider())
    replies = []
    try:
        for prefix in ("or", "us"):
            coordinator.enqueue(
                CompletionRequest("gp", "gp", "table", prefix, schema="sales"),
                on_success=replies.append,
            )
            assert entered.wait(2)
        release.set()
        _wait_for(lambda: len(replies) == 2)
        assert coordinator.provider.calls == ["read"]
    finally:
        release.set()
        stop(coordinator)


def test_physical_aliases_share_fresh_columns_and_outage_retains_them(tmp_path, monkeypatch):
    coordinator, store = make_coordinator(tmp_path)
    values = [("old",)]
    calls = []

    def read(key, table):
        calls.append(table)
        if values[0] is None:
            raise ConnectionError
        return values[0]

    monkeypatch.setattr(completion, "table_column_names", read)
    try:
        assert coordinator._columns_for_table("sales.orders") == ("old",)
        assert coordinator._columns_for_table('"sales"."orders"') == ("old",)
        values[0] = ("new",)
        coordinator._invalidate_column_objects([("table", "", "sales", "orders")])
        assert coordinator._columns_for_table('"sales"."orders"') == ("new",)
        assert coordinator._columns_for_table("sales.orders") == ("new",)
        assert len(calls) == 2
        values[0] = None
        coordinator._invalidate_column_objects([("table", "", "sales", "orders")])
        assert coordinator._columns_for_table("sales.orders") == ("new",)
        assert store.columns_stale(json.dumps(("", "sales", "orders")))
    finally:
        stop(coordinator)


def test_column_write_failure_does_not_hide_live_names(tmp_path, monkeypatch):
    coordinator, store = make_coordinator(tmp_path)
    monkeypatch.setattr(completion, "table_column_names", lambda *args: ("id",))

    def unavailable(*args):
        raise OSError

    monkeypatch.setattr(store, "save_columns", unavailable)
    try:
        assert coordinator._columns_for_table("sales.orders") == ("id",)
    finally:
        stop(coordinator)


def test_restart_resumes_new_unconsumed_events_without_replaying_old_history(tmp_path):
    journal = QueryJournal(tmp_path)
    with journal.action("gp", "gp", "user", user_sql="select * from ancient.orders"):
        pass
    store = MetadataStore(tmp_path, "gp")
    first = BackgroundMetadata(
        "gp", "gp", FakeProvider(), store, journal=journal, on_error=lambda exc: None
    )
    first.stop()
    with journal.action(
        "gp",
        "gp",
        "user",
        user_sql="select * from recent.orders",
        context={"metadata": {"schema": "public"}},
    ):
        pass
    second = BackgroundMetadata(
        "gp", "gp", FakeProvider(), store, journal=journal, on_error=lambda exc: None
    )
    try:
        second._consume_history()
        assert ("table", "", "recent") in second._pending_scopes
        assert ("table", "", "ancient") not in second._pending_scopes
        third = BackgroundMetadata(
            "gp", "gp", FakeProvider(), store, journal=journal, on_error=lambda exc: None
        )
        try:
            assert ("table", "", "recent") in third._pending_scopes
        finally:
            third.stop()
    finally:
        second.stop()


def test_scope_claim_handles_large_batches_without_sqlite_expression_limit(tmp_path):
    ledger = MetadataLedger(MetadataStore(tmp_path, "gp"))
    keys = tuple(("table", "", f"schema-{index}") for index in range(1500))
    try:
        ledger.ensure(keys)
        assert ledger.claim(100, keys=keys) is not None
        assert ledger.pending_delay(keys, 101) is not None
    finally:
        ledger.close()


def test_frequency_provenance_preserves_alias_cte_and_literal_dot(tmp_path):
    coordinator, _store = make_coordinator(tmp_path)
    table = CompletionRequest(
        "gp", "gp", "table", "", schema="sales", context="WITH orders AS (SELECT 1) SELECT * FROM "
    )
    try:
        coordinator.record_completion(
            table, "orders", candidate_kind="local_table", candidate_name="orders"
        )
        assert coordinator.rank_suggestions(table, ("orders", "aaa")) == ("aaa", "orders")
        namespace = CompletionRequest("gp", "gp", "schema", "")
        coordinator.record_completion(
            namespace, "sales.", namespace=True, candidate_kind="schema", candidate_name="sales."
        )
        assert coordinator.rank_suggestions(namespace, ("sales", "aaa"), namespace=True) == (
            "aaa",
            "sales",
        )
        qualified = CompletionRequest(
            "gp",
            "gp",
            "column",
            "",
            context=(
                "SELECT a.__explorer_cursor_column__ FROM sales.orders a "
                "JOIN sales.users b ON a.id=b.id"
            ),
        )
        coordinator.record_completion(qualified, "id")
        single = CompletionRequest(
            "gp", "gp", "column", "", context="SELECT __explorer_cursor_column__ FROM sales.orders"
        )
        assert coordinator.rank_suggestions(single, ("id", "aaa")) == ("id", "aaa")
    finally:
        stop(coordinator)


def test_foreground_configuration_change_cannot_publish_to_old_identity(tmp_path):
    identity = ["old"]

    class Provider(FakeProvider):
        def list_tables(self, **kwargs):
            identity[0] = "new"
            return ("replacement_server",)

    coordinator, store = make_coordinator(tmp_path, Provider())
    coordinator.discovery.context["identity"] = "old"
    coordinator.discovery.identity_provider = lambda: identity[0]
    failed = Event()
    try:
        coordinator.enqueue(
            CompletionRequest("gp", "gp", "table", "", schema="sales"),
            on_success=lambda result: pytest.fail("replacement identity published"),
            on_error=lambda *args: failed.set(),
        )
        assert failed.wait(3)
        assert ("table", "", "sales") not in store.load()
    finally:
        stop(coordinator)


def test_foreground_result_straddling_user_ddl_is_refetched_before_certification(tmp_path):
    entered, release, finished = Event(), Event(), Event()

    class Provider(FakeProvider):
        def list_tables(self, **kwargs):
            self.calls.append("read")
            if len(self.calls) == 1:
                entered.set()
                assert release.wait(3)
                return ("old",)
            return ("fresh", "old")

    journal = QueryJournal(tmp_path)
    provider, store = Provider(), MetadataStore(tmp_path, "gp")
    discovery = BackgroundMetadata(
        "gp", "gp", provider, store, journal=journal, on_error=lambda exc: None
    )
    coordinator = CompletionCoordinator("gp", "gp", provider=provider, discovery=discovery)
    replies = []

    def complete(result):
        replies.append(result.suggestions)
        finished.set()

    try:
        coordinator.enqueue(
            CompletionRequest("gp", "gp", "table", "", schema="sales"),
            on_success=complete,
        )
        assert entered.wait(2)
        with journal.action(
            "gp",
            "gp",
            "user",
            user_sql="CREATE TABLE sales.fresh (id int)",
            context={"metadata": {"schema": "sales"}},
        ):
            pass
        release.set()
        assert finished.wait(3)
        assert replies == [("fresh", "old")]
        assert provider.calls == ["read", "read"]
        assert store.load()[("table", "", "sales")] == ("fresh", "old")
    finally:
        release.set()
        stop(coordinator)


def test_listing_omission_does_not_delete_explicit_partition_columns(tmp_path):
    store = MetadataStore(tmp_path, "gp")
    key = json.dumps(("", "sales", "partition_child"))
    store.save_columns(key, ("id",))
    store.update(("table", "", "sales"), ("partition_parent",))
    assert store.column_names(key) == ("id",)


def test_foreground_certification_cannot_cover_another_owners_newer_sql(tmp_path):
    store = MetadataStore(tmp_path, "gp")
    first, second = MetadataLedger(store), MetadataLedger(store)
    key = ("table", "", "sales")
    first.ensure([key])
    second.consume(1, 100, {key: "ddl"}, [])
    ticket = second.claim(101, keys=(key,))
    assert ticket is not None
    try:
        assert second.finish(ticket, ("fresh",), 102)
        assert not first.observed(key, ("obsolete",), 103, expected_sequence=0)
        assert store.load()[key] == ("fresh",)
    finally:
        first.close()
        second.close()
