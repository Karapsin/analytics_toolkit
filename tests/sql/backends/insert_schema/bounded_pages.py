"""Input iteration and normalization are bounded by the acknowledged insert page."""

from __future__ import annotations

from types import SimpleNamespace

import pandas as pd
import pytest
from analytics_toolkit.sql.backends import get_backend_adapter
from analytics_toolkit.sql.backends.gp import insert as gp
from analytics_toolkit.sql.backends.trino import insert as trino

from tests.sql._support.backend_helpers import RecordingConnection


def test_gp_does_not_consume_or_normalize_future_pages(monkeypatch):
    connection = RecordingConnection()
    adapter = SimpleNamespace(build_dataframe_batch_insert_sql=lambda *a, **k: "insert %s")
    produced = []
    written = []

    def rows():
        for value in range(5):
            produced.append(value)
            yield (value,)

    def write(cursor, query, page, *, page_size):
        assert len(produced) == len(written) + len(page)
        assert len(page) <= 2
        written.extend(page)

    monkeypatch.setattr(gp, "execute_values", write)
    gp.insert_rows(adapter, connection, "target", ["id"], rows(), gp_insert_chunk_size=2)
    assert written == [(0,), (1,), (2,), (3,), (4,)]
    assert connection.commits == 1


def test_gp_late_encoding_failure_rolls_back_all_pages(monkeypatch):
    connection = RecordingConnection()
    adapter = SimpleNamespace(build_dataframe_batch_insert_sql=lambda *a, **k: "insert %s")
    writes = []
    monkeypatch.setattr(gp, "execute_values", lambda *a, **k: writes.extend(a[2]))

    def normalize(adapter, rows):
        if any(row[0] == "bad" for row in rows):
            message = "bad encoding"
            raise ValueError(message)
        return list(rows)

    monkeypatch.setattr(gp, "normalize_insert_rows", normalize)
    with pytest.raises(ValueError, match="bad encoding"):
        gp.insert_rows(
            adapter, connection, "target", ["id"], [(1,), ("bad",)], gp_insert_chunk_size=1
        )
    assert writes == [(1,)]
    assert connection.commits == 0
    assert connection.rollbacks == 1


def test_trino_dataframe_rows_are_not_materialized_before_first_page(monkeypatch):
    batch = pd.DataFrame({"id": [1, 2, 3, 4, 5]})
    produced = []
    submitted = []
    original = pd.DataFrame.itertuples

    def rows(frame, *args, **kwargs):
        for row in original(frame, *args, **kwargs):
            produced.append(row)
            yield row

    class Cursor:
        def execute(self, _query, params):
            assert len(produced) == len(submitted) + len(params)
            assert len(params) <= 2
            submitted.extend(params)

        def close(self):
            pass

    monkeypatch.setattr(pd.DataFrame, "itertuples", rows)
    trino.insert_dataframe_batch(
        get_backend_adapter("trino"),
        SimpleNamespace(cursor=Cursor),
        "target",
        batch,
        target_column_types={"id": "BIGINT"},
        trino_insert_chunk_size=2,
    )
    assert submitted == [1, 2, 3, 4, 5]
