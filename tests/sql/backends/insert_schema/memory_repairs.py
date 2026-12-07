"""Public transfer and driver entry points retain bounded preparation and legacy values."""

from __future__ import annotations

import json
import sys
from itertools import islice
from types import SimpleNamespace
from uuid import UUID

import numpy as np
import pandas as pd
import pytest
from analytics_toolkit.sql.backends.ch import client_validation
from analytics_toolkit.sql.backends.ch import insert as ch_insert
from analytics_toolkit.sql.backends.ch.native_client import NativeClickHouseClient
from analytics_toolkit.sql.backends.ch.validation_rows import PreparedRows
from analytics_toolkit.sql.backends.gp import insert as gp
from analytics_toolkit.sql.dml.load import load_sql_table

from tests.sql._support.backend_helpers import RecordingConnection
from tests.sql.backends.ch._support.exact_transport import native_context


@pytest.mark.parametrize("backend", ["gp", "trino", "ch"])
def test_transfer_wrapper_passes_existing_replayable_rows_to_paged_writer(monkeypatch, backend):
    rows = [(index,) for index in range(23)]
    seen = []
    adapter = SimpleNamespace(insert_rows_batch=lambda *args, **kwargs: seen.append(args[3]))
    monkeypatch.setattr(load_sql_table, "get_backend_adapter", lambda _: adapter)
    result = load_sql_table.insert_rows_batch(
        backend,
        {"connection": object()},
        "target",
        ["id"],
        rows,
        lambda **kwargs: kwargs["operation"](1),
        1,
        0,
    )
    assert result == len(rows)
    assert seen == [rows]
    assert seen[0] is rows


def test_gp_huge_page_size_keeps_legacy_small_input_and_nested_json(monkeypatch):
    connection = RecordingConnection()
    adapter = SimpleNamespace(build_dataframe_batch_insert_sql=lambda *args, **kwargs: "insert %s")
    captured = []
    monkeypatch.setattr(
        gp, "execute_values", lambda _cursor, _query, rows, **kwargs: captured.extend(rows)
    )
    identifier = UUID("12345678-1234-5678-9abc-123456789abc")
    frame = pd.DataFrame({"payload": [{"missing": pd.NA, "id": identifier}]})
    gp.insert_rows(
        adapter,
        connection,
        "target",
        ["payload"],
        frame.itertuples(index=False, name=None),
        gp_insert_chunk_size=sys.maxsize + 2,
        target_column_types={"payload": "JSONB"},
    )
    assert json.loads(captured[0][0].dumps(captured[0][0].adapted)) == {
        "missing": None,
        "id": str(identifier),
    }
    assert frame.iloc[0, 0]["missing"] is pd.NA


@pytest.mark.parametrize("iterator", [False, True])
def test_typed_native_custom_conversion_runs_once_before_any_block(iterator):
    calls = []

    class Value:
        def __int__(self):
            calls.append(1)
            if len(calls) > 1:
                message = "custom conversion repeated"
                raise AssertionError(message)
            return 7

    class Driver:
        def __init__(self):
            self.client_settings = {}

        def execute(self, _query, data, **kwargs):
            assert calls == [1]
            return [row for block in iter(lambda: list(islice(data, 2)), []) for row in block]

    rows = [(1,), (Value(),), (3,)]
    result = NativeClickHouseClient(Driver()).insert(
        "target", iter(rows) if iterator else rows, ["id"], ["UInt64"]
    )
    assert result == [(1,), (7,), (3,)]
    assert calls == [1]


def test_native_mixed_binary_string_insert_uses_effective_per_insert_encoding():
    class Driver:
        def __init__(self):
            self.client_settings = {"strings_as_bytes": True, "strings_encoding": "utf-8"}

        def execute(self, _query, data, **kwargs):
            assert kwargs["settings"] == {"strings_encoding": "shift_jis"}
            return list(data)

    result = NativeClickHouseClient(Driver()).insert(
        "target",
        [(b"raw",), ("表",)],
        ["text"],
        ["String"],
        settings={"strings_encoding": "shift_jis"},
    )
    assert result == [(b"raw",), ("表".encode("shift_jis"),)]


def test_stable_numpy_direct_rows_remain_lazy_after_required_validation(monkeypatch):
    calls = []
    original = ch_insert.normalize_typed_row

    def normalize(*args, **kwargs):
        calls.append(1)
        return original(*args, **kwargs)

    monkeypatch.setattr(ch_insert, "normalize_typed_row", normalize)

    class Driver:
        def __init__(self):
            self.client_settings = {}

        def execute(self, _query, data, **kwargs):
            assert len(calls) == 3
            result = list(data)
            assert len(calls) == 6
            return result

    assert NativeClickHouseClient(Driver()).insert(
        "target", np.array([[1], [2], [3]]), ["id"], ["Int64"]
    ) == [(1,), (2,), (3,)]


def test_native_preflight_prepares_each_bounded_row_once_for_all_column_encoders(monkeypatch):
    calls = []
    source = [(1, 2, 3), (4, 5, 6), (7, 8, 9)]

    def prepare(row):
        calls.append(row)
        return row

    context = native_context()
    context.client_settings = {**context.client_settings, "insert_block_size": 2}
    rows = PreparedRows(source, prepare)
    monkeypatch.setattr(client_validation, "_native_batch_context", lambda *_: (context, rows))
    schema = tuple((name, "Int64") for name in ("a", "b", "c"))
    codecs = SimpleNamespace(schema=schema, encoded={name for name, _ in schema})
    assert client_validation._encode_native_batch(codecs, rows) == [2, 1]
    assert calls == source
