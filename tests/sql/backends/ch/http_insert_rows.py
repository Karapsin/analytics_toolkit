"""HTTP inserts keep exact row values and SDK geometry without a full row-list copy."""

from __future__ import annotations

import pandas as pd
import pytest
from analytics_toolkit.sql.backends import get_backend_adapter
from analytics_toolkit.sql.backends.ch import insert
from analytics_toolkit.sql.backends.ch.http_codec import ExactHTTPClient
from clickhouse_connect.datatypes.registry import get_from_name
from clickhouse_connect.driver.insert import InsertContext


@pytest.mark.parametrize("block_size", [None, 127])
def test_http_insert_validates_then_exposes_replay_when_sdk_requests_blocks(
    monkeypatch, block_size
):
    frame = pd.DataFrame(
        {
            "id": range(2501),
            "value": ["x" * (index % 11) for index in range(2501)],
            "stamp": pd.Series([pd.Timestamp(1)] * 2501, dtype=object),
        }
    )
    reference_rows = list(frame.itertuples(index=False, name=None))
    columns = [get_from_name(native) for native in ("Int64", "String", "DateTime64(9)")]
    consumed = [0]
    original = pd.DataFrame.itertuples

    def tracked(dataframe, *args, **kwargs):
        for row in original(dataframe, *args, **kwargs):
            consumed[0] += 1
            yield row

    monkeypatch.setattr(pd.DataFrame, "itertuples", tracked)

    class Driver:
        calls = 0

        def insert(self, table, data, *, column_names, **kwargs):
            self.calls += 1
            assert table == "db.target"
            assert not isinstance(data, (list, tuple, pd.DataFrame))
            assert consumed[0] == len(frame)
            actual = InsertContext(table, column_names, columns, data, block_size=block_size)
            expected = InsertContext(
                table, column_names, columns, reference_rows, block_size=block_size
            )
            assert actual.block_row_count == expected.block_row_count
            total = 0
            for actual_block, expected_block in zip(actual.next_block(), expected.next_block()):
                assert actual_block.row_count == expected_block.row_count
                assert actual_block.column_data == expected_block.column_data
                total += actual_block.row_count
                assert consumed[0] == len(frame) + total
            assert total == len(frame)
            return total

    raw = Driver()
    assert ExactHTTPClient(raw).insert_df("db.target", frame) == len(frame)
    assert raw.calls == 1


def test_http_insert_preserves_positional_duplicate_columns_and_destination_renames():
    frame = pd.DataFrame([[pd.Timestamp(1), b"\x00\xff"]], columns=["same", "same"])
    calls = []

    class Driver:
        def insert(self, table, data, **kwargs):
            assert not isinstance(data, list)
            calls.append((table, list(data), kwargs))
            return 1

    assert (
        ExactHTTPClient(Driver()).insert_df(
            "db.target",
            frame,
            column_names=["instant", "payload"],
            settings={"async_insert": 0},
        )
        == 1
    )
    assert calls == [
        (
            "db.target",
            [(pd.Timestamp(1), b"\x00\xff")],
            {"column_names": ["instant", "payload"], "settings": {"async_insert": 0}},
        )
    ]


def test_http_empty_insert_retains_header_and_one_sdk_call():
    calls = []

    class Driver:
        def insert(self, table, data, **kwargs):
            assert len(data) == 0
            assert list(data) == []
            calls.append(kwargs)
            return 0

    assert ExactHTTPClient(Driver()).insert_df("db.target", pd.DataFrame(columns=["id"])) == 0
    assert calls == [{"column_names": ["id"]}]


@pytest.mark.parametrize("entry", ["frame", "rows"])
def test_http_invalid_tail_fails_before_driver_submission(entry):
    calls = []

    class Driver:
        def insert(self, **kwargs):
            calls.append(kwargs)

    rows = [(index,) for index in range(2501)] + [("bad",)]
    adapter = get_backend_adapter("ch")

    def invoke():
        if entry == "frame":
            adapter._insert_dataframe_batch(
                Driver(),
                "db.target",
                pd.DataFrame(rows, columns=["id"]),
                target_column_types={"id": "Int64"},
            )
        else:
            adapter._insert_rows(Driver(), "db.target", ["id"], rows, {"id": "Int64"})

    with pytest.raises(ValueError, match="invalid literal"):
        invoke()
    assert calls == []


@pytest.mark.parametrize("block_size", [None, 31])
def test_http_prepared_frame_preserves_legacy_values_and_sdk_geometry(block_size):
    frame = pd.DataFrame(
        {
            "id": pd.Series([2**63 + 7, None, 2**64 - 1] * 101, dtype=object),
            "text": ["é", b"\x00\xff", None] * 101,
            "items": [[1, None], [2**63 + 1], []] * 101,
            "opaque": [{"x": 1}, {"x": None}, {}] * 101,
            "fixed": ["a", b"b", None] * 101,
        }
    )
    schema = {
        "id": "Nullable(UInt64)",
        "text": "Nullable(String)",
        "items": "Array(Nullable(UInt64))",
        "opaque": "Object('json')",
        "fixed": "Nullable(FixedString(2))",
    }
    expected_frame = insert.normalize_typed_batch(frame, schema, native_transport=False)
    expected_rows = list(expected_frame.itertuples(index=False, name=None))
    before = frame.copy(deep=True)
    calls = []

    class Driver:
        def insert(self, *, table, data, column_names):
            calls.append(table)
            assert not isinstance(data, (list, tuple, pd.DataFrame))
            assert list(data) == expected_rows
            # Object's old normalized carrier is JSON text; use its String
            # carrier for block geometry on SDK versions without Object support.
            columns = [
                get_from_name("String" if native == "Object('json')" else native)
                for native in schema.values()
            ]
            actual = InsertContext(table, column_names, columns, data, block_size=block_size)
            expected = InsertContext(
                table, column_names, columns, expected_rows, block_size=block_size
            )
            assert actual.block_row_count == expected.block_row_count
            for left, right in zip(actual.next_block(), expected.next_block()):
                assert left.row_count == right.row_count
                assert left.column_data == right.column_data

    get_backend_adapter("ch")._insert_dataframe_batch(
        Driver(), "db.target", frame, target_column_types=schema
    )
    assert calls == ["db.target"]
    pd.testing.assert_frame_equal(frame, before)
