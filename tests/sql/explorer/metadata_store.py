from __future__ import annotations

import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from typing import TYPE_CHECKING

import pytest
from analytics_toolkit.sql_explorer.metadata_store import MetadataStore

if TYPE_CHECKING:
    from pathlib import Path


def test_concurrent_schema_writes_preserve_other_snapshots(tmp_path: Path) -> None:
    first = MetadataStore(tmp_path, "connection-a")
    second = MetadataStore(tmp_path, "connection-b")
    first.save({})

    def update(index: int) -> None:
        store = first if index % 2 else second
        store.update(("table", "", str(index)), (f"table_{index}",))

    with ThreadPoolExecutor(max_workers=4) as executor:
        list(executor.map(update, range(20)))
    for index in range(20):
        snapshot = (first if index % 2 else second).load()
        assert snapshot[("table", "", str(index))] == (f"table_{index}",)
    first.save({})
    assert len(second.load()) == 10


@pytest.mark.parametrize("payload", ["[1]", "{}", '"names"'])
def test_invalid_snapshot_payload_is_rejected(tmp_path: Path, payload: str) -> None:
    store = MetadataStore(tmp_path, "connection")
    store.save({("table", "", "public"): ("orders",)})
    with closing(sqlite3.connect(store.path)) as connection, connection:
        connection.execute("UPDATE snapshots SET names = ?", (payload,))
    with pytest.raises(ValueError, match="Invalid cached metadata"):
        store.load()


def test_column_snapshots_refresh_intent_and_acceptance_counts_are_identity_scoped(tmp_path):
    store = MetadataStore(tmp_path, "first")
    other = MetadataStore(tmp_path, "other")
    key = json.dumps(("lake", "sales", "orders"))
    assert store.column_names(key) is None
    assert not store.columns_stale(key)
    store.mark_columns_stale((key,))
    assert store.columns_stale(key)
    store.save_columns(key, ())
    assert store.column_names(key) == ()
    assert not store.columns_stale(key)
    assert other.column_names(key) is None
    store.accept_completion("orders")
    store.accept_completion("orders")
    assert store.acceptance_counts() == {"orders": 2}
    assert other.acceptance_counts() == {}
    store.mark_columns_stale((key,))
    store.forget_columns((key,))
    assert store.column_names(key) is None
    assert not store.columns_stale(key)


@pytest.mark.parametrize(
    ("parent", "names"),
    [
        (("catalog", "", ""), ("other",)),
        (("schema", "lake", ""), ("other",)),
        (("table", "lake", "sales"), ("other",)),
    ],
)
def test_complete_parent_prunes_only_removed_columns_and_refresh_markers(tmp_path, parent, names):
    store = MetadataStore(tmp_path, "first")
    removed = json.dumps(("lake", "sales", "orders"))
    kept = json.dumps(("other", "other", "other"))
    marker = json.dumps(("lake", "sales", "not_extracted"))
    for key in (removed, kept):
        store.save_columns(key, ("id",))
    store.mark_columns_stale((removed, kept, marker))
    store.update(parent, names)
    if parent[0] == "table":
        # Table suggestion lists hide valid partitions and are not deletion proof.
        assert store.column_names(removed) == ("id",)
        assert store.columns_stale(removed)
        assert store.columns_stale(marker)
    else:
        assert store.column_names(removed) is None
        assert not store.columns_stale(removed)
        assert not store.columns_stale(marker)
    assert store.column_names(kept) == ("id",)
    assert store.columns_stale(kept)


@pytest.mark.parametrize("payload", ["[1]", "{}", '"columns"'])
def test_invalid_cached_column_payload_is_rejected(tmp_path, payload):
    store = MetadataStore(tmp_path, "first")
    store.save_columns("table", ("id",))
    with closing(store.connect()) as connection, connection:
        connection.execute("UPDATE column_snapshots SET names=?", (payload,))
    with pytest.raises(ValueError, match="Invalid cached column"):
        store.column_names("table")
