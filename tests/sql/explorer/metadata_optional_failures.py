"""Optional discovery storage failures preserve live names and demand boundaries."""

from __future__ import annotations

import sqlite3
from time import time
from unittest.mock import Mock

import pytest
from analytics_toolkit.sql_explorer.background_metadata import (
    BackgroundMetadata,
    persistent_discovery,
)
from analytics_toolkit.sql_explorer.journal import QueryJournal
from analytics_toolkit.sql_explorer.metadata_ledger import MetadataLedger
from analytics_toolkit.sql_explorer.metadata_store import MetadataStore

from tests.sql._support.completion import FakeProvider, _wait_for


def close(discovery):
    discovery.stop()
    _wait_for(lambda: discovery.is_stopped)


def test_unreadable_history_checkpoint_stays_private_and_live_names_remain_available(
    tmp_path, monkeypatch
):
    journal = QueryJournal(tmp_path)
    monkeypatch.setattr(
        journal, "store", Mock(side_effect=sqlite3.OperationalError("history busy"))
    )
    errors = []
    discovery = persistent_discovery(
        tmp_path, "gp", "gp", FakeProvider(), errors.append, journal=journal
    )
    try:
        discovery.record_listing("schema", None, None, ("sales",))
        assert discovery.cached("schema") == ("sales",)
        assert journal.take_warning() is None
        assert "history busy" in (journal.directory / "metadata-diagnostics.jsonl").read_text()
        assert errors == []
    finally:
        close(discovery)


@pytest.mark.parametrize("with_journal", [False, True])
def test_failed_listing_persistence_publishes_live_names_but_shutdown_rejects_late_updates(
    tmp_path, monkeypatch, with_journal
):
    journal = QueryJournal(tmp_path) if with_journal else None
    errors = []
    discovery = BackgroundMetadata(
        "gp", "gp", FakeProvider(), None, journal=journal, on_error=errors.append
    )
    monkeypatch.setattr(discovery.ledger, "observed", Mock(side_effect=OSError("read only")))
    try:
        discovery.note_incomplete("table", None, "sales")
        discovery.record_listing("table", None, "sales", ("orders",))
        assert discovery.cached("table", schema="sales") == ("orders",)
        assert not discovery.scope_incomplete("table", None, "sales")
        assert [str(error) for error in errors] == ["read only"]
        if journal:
            assert journal.take_warning() is None
            assert "read only" in (journal.directory / "metadata-diagnostics.jsonl").read_text()
        close(discovery)
        discovery.record_listing("table", None, "sales", ("late",))
        assert discovery.cached("table", schema="sales") == ("orders",)
        assert len(errors) == 1
    finally:
        close(discovery)


def test_failed_unqualified_lookup_waits_for_namespace_and_never_starts_a_retry_crawl():
    provider = FakeProvider()
    discovery = BackgroundMetadata(
        "trino", "trino", provider, None, default_catalog="iceberg", on_error=lambda exc: None
    )
    try:
        assert discovery.cached("table") is None
        discovery.note_incomplete("table", None, None)
        assert discovery.scope_incomplete("table", None, None)
        assert discovery._discover(0)
        assert provider.calls == ["catalog"]
        assert provider.table_calls == []
        discovery.context["schema"] = "sales"
        assert not discovery._discover(0)
        assert discovery.scope_incomplete("table", None, "sales")
        assert provider.table_calls == []
        discovery.record_listing("table", "iceberg", "sales", ("orders",))
        assert not discovery.scope_incomplete("table", None, None)
        assert discovery.cached("table") == ("orders",)
    finally:
        close(discovery)


def test_unavailable_memory_ledger_keeps_failed_demand_unresolved(monkeypatch):
    provider = FakeProvider()
    discovery = BackgroundMetadata("gp", "gp", provider, None, on_error=lambda exc: None)
    monkeypatch.setattr(
        discovery.ledger, "request_retry", Mock(side_effect=sqlite3.OperationalError("ledger busy"))
    )
    try:
        with pytest.raises(sqlite3.OperationalError, match="ledger busy"):
            discovery.note_incomplete("schema", None, None)
        with pytest.raises(sqlite3.OperationalError, match="ledger busy"):
            discovery._discover(0)
        assert discovery.scope_incomplete("schema", None, None)
        assert provider.calls == []
    finally:
        close(discovery)


def test_worker_respects_another_scanners_lease_and_waits_without_reading(tmp_path, monkeypatch):
    provider = FakeProvider()
    store = MetadataStore(tmp_path, "gp")
    discovery = BackgroundMetadata("gp", "gp", provider, store, on_error=lambda exc: None)
    other = MetadataLedger(store)
    key = ("schema", "", "")
    other.ensure((key,))
    ticket = other.claim(time())
    assert ticket is not None
    waits = []

    def wait(delay):
        waits.append(delay)
        if delay is not None:
            discovery._stopping = True
        return True

    monkeypatch.setattr(discovery._wake, "wait", wait)
    try:
        discovery._run_worker()
        assert len(waits) == 2
        assert waits[0] is None
        assert waits[1] > 0
        assert provider.calls == []
        assert discovery._pending_scopes == {key}
    finally:
        close(discovery)
        other.close()
