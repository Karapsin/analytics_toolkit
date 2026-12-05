"""Native driver owns insert block geometry; adapters retain no full row-list copies."""

from __future__ import annotations

import pandas as pd
import pytest
from analytics_toolkit.sql.backends import get_backend_adapter
from analytics_toolkit.sql.backends.ch import insert
from analytics_toolkit.sql.backends.ch.native_client import NativeClickHouseClient

from tests.sql.backends.ch._support.native_insert import BlockDriver


def test_native_dataframe_validates_before_submit_and_replays_for_driver_blocks(monkeypatch):
    normalizations = [0]
    original_normalize = insert.normalize_typed_row

    def normalize(*args, **kwargs):
        normalizations[0] += 1
        return original_normalize(*args, **kwargs)

    monkeypatch.setattr(insert, "normalize_typed_row", normalize)
    raw = BlockDriver(normalizations, 25_001)
    client = NativeClickHouseClient(raw)
    batch = pd.DataFrame({"id": range(25_001)})
    before = batch.copy(deep=True)
    get_backend_adapter("ch")._insert_dataframe_batch(
        client,
        "public.target",
        batch,
        target_column_types={"id": "Int64"},
    )
    assert raw.calls == 1
    assert raw.rows == len(batch)
    assert normalizations[0] == 2 * len(batch)
    pd.testing.assert_frame_equal(batch, before)


def test_native_row_batch_replays_validated_normalization_once_for_driver_blocks(monkeypatch):
    normalizations = [0]
    original_normalize = insert.normalize_typed_row

    def normalize(*args, **kwargs):
        normalizations[0] += 1
        return original_normalize(*args, **kwargs)

    monkeypatch.setattr(insert, "normalize_typed_row", normalize)
    raw = BlockDriver(normalizations, 2501)
    rows = [(index,) for index in range(2501)]
    get_backend_adapter("ch")._insert_rows(
        NativeClickHouseClient(raw),
        "public.target",
        ["id"],
        rows,
        {"id": "Int64"},
    )
    assert raw.calls == 1
    assert raw.rows == len(rows)
    assert normalizations[0] == 2 * len(rows)


@pytest.mark.parametrize("entry", ["frame", "rows", "leaf"])
def test_native_invalid_tail_fails_before_driver_submission(entry):
    raw = BlockDriver([0], 0)
    client = NativeClickHouseClient(raw)
    rows = [(index,) for index in range(2501)] + [("bad",)]
    adapter = get_backend_adapter("ch")

    def invoke():
        if entry == "frame":
            adapter._insert_dataframe_batch(
                client,
                "db.target",
                pd.DataFrame(rows, columns=["id"]),
                target_column_types={"id": "Int64"},
            )
        elif entry == "rows":
            adapter._insert_rows(client, "db.target", ["id"], rows, {"id": "Int64"})
        else:
            client.insert("db.target", rows, ["id"], ["Int64"])

    with pytest.raises(ValueError, match="invalid literal"):
        invoke()
    assert raw.calls == 0


def test_native_late_binary_encoding_failure_precedes_driver_submission():
    raw = BlockDriver([0], 0)
    raw.client_settings = {"strings_as_bytes": True, "strings_encoding": "ascii"}
    with pytest.raises(UnicodeEncodeError):
        NativeClickHouseClient(raw).insert(
            "db.target", [(b"binary",)] + [("text",)] * 2501 + [("é",)], ["s"], ["String"]
        )
    assert raw.calls == 0
