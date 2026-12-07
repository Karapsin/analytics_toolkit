"""Popup frequency lookups read only eligible candidate identities."""

from __future__ import annotations

import sqlite3
from contextlib import closing
from types import SimpleNamespace

import pytest
from analytics_toolkit.sql_explorer import completion_history
from analytics_toolkit.sql_explorer.completion import CompletionRequest
from analytics_toolkit.sql_explorer.metadata_store import MetadataStore


def test_candidate_count_query_is_parameterized_chunked_and_identity_scoped(tmp_path, monkeypatch):
    store = MetadataStore(tmp_path, "current")
    keys = tuple(f"table-{index}" for index in range(1001))
    with closing(store.connect()) as connection, connection:
        connection.executemany(
            "INSERT INTO completion_usage VALUES (?,?,?)",
            [("current", key, index + 1) for index, key in enumerate(keys)]
            + [("current", "unrelated-schema-table", 9999), ("other", keys[0], 9999)],
        )
    queries = []

    class TrackedConnection(sqlite3.Connection):
        def execute(self, statement, parameters=()):
            queries.append((statement, parameters))
            return super().execute(statement, parameters)

    reopened = MetadataStore(tmp_path, "current")
    monkeypatch.setattr(
        reopened, "_connect", lambda: sqlite3.connect(store.path, factory=TrackedConnection)
    )
    assert reopened.acceptance_counts((*keys, keys[0], "absent'quoted")) == {
        key: index + 1 for index, key in enumerate(keys)
    }
    assert [len(parameters) for _statement, parameters in queries] == [901, 103]
    for statement, parameters in queries:
        assert "WHERE identity=? AND object_key IN (" in statement
        assert parameters[0] == "current"
        assert statement.count("?") == len(parameters)
        assert "unrelated-schema-table" not in parameters
        assert "absent'quoted" not in statement


def test_empty_count_selection_does_not_open_storage(tmp_path, monkeypatch):
    store = MetadataStore(tmp_path, "current")
    monkeypatch.setattr(store, "_connect", lambda: pytest.fail("empty selection opened storage"))
    assert store.acceptance_counts(()) == {}


@pytest.mark.parametrize("persisted", [False, True, "failure"])
def test_ranking_reads_only_candidate_keys_without_copying_history(persisted):
    request = CompletionRequest("gp", "gp", "table", "", schema="used")
    queried = []

    class CandidateCounts(dict):
        def __iter__(self):
            pytest.fail("ranking iterated the complete fallback history")

        def keys(self):
            pytest.fail("ranking copied the complete fallback history")

        def get(self, key, default=None):
            queried.append(key)
            return super().get(key, default)

    coordinator = SimpleNamespace(
        connection_key="gp",
        backend="gp",
        journal=None,
        discovery=SimpleNamespace(context={"schema": "used"}, store=None),
        _acceptance_counts=CandidateCounts(),
    )
    keys = {
        name: completion_history.object_key(coordinator, request, name, namespace=False)
        for name in ("beta", "Alpha", "alpha")
    }
    coordinator._acceptance_counts.update({keys["beta"]: 2, "unrelated-history": 9999})
    selections = []

    def counts(selected):
        selections.append(selected)
        assert set(selected) == set(keys.values())
        if persisted == "failure":
            message = "cache unavailable"
            raise OSError(message)
        return {keys["beta"]: 3}

    if persisted:
        coordinator.discovery.store = SimpleNamespace(acceptance_counts=counts)
    assert completion_history.rank(coordinator, request, ("alpha", "beta", "Alpha")) == (
        "beta",
        "Alpha",
        "alpha",
    )
    assert set(queried) == set(keys.values())
    assert len(queried) == 3
    assert len(selections) == bool(persisted)
    assert completion_history.rank(coordinator, request, ()) == ()
    assert len(selections) == bool(persisted)
