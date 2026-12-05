"""Native writer preflight uses replayable views without whole-payload copies."""

from __future__ import annotations

from types import SimpleNamespace

import pandas as pd
import pytest
from analytics_toolkit.sql.backends.ch import client_validation as validation
from analytics_toolkit.sql.backends.ch.validation_rows import (
    PreparedRows,
    dataframe_rows,
    prepared_rows,
)

from tests.sql.backends.ch._support.client_validation import client


def test_prepared_dataframe_is_lazy_replayable_and_keeps_wide_scalars(monkeypatch):
    frame = pd.DataFrame({"score": [0.5, 1.5, 2.5], "id": [2**53 + 1, 2**53 + 2, 2**53 + 3]})
    before = frame.copy(deep=True)
    calls = []

    def prepare(_codecs, row):
        calls.append(tuple(row))
        return tuple(row)

    monkeypatch.setattr(validation, "_prepare_row", prepare)
    codecs = SimpleNamespace(schema=(("id", "UInt64"), ("score", "Float64")))
    rows = validation._prepared_batch(codecs, frame)
    assert isinstance(rows, PreparedRows)
    assert len(rows) == 3
    assert calls == []
    assert rows[0] == (2**53 + 1, 0.5)
    assert calls == [(2**53 + 1, 0.5)]
    block = rows[1:]
    assert block.source is rows.source
    assert len(block) == 2
    assert len(calls) == 1
    assert list(block) == [(2**53 + 2, 1.5), (2**53 + 3, 2.5)]
    assert list(block) == [(2**53 + 2, 1.5), (2**53 + 3, 2.5)]
    assert rows[-1] == (2**53 + 3, 2.5)
    assert list(rows[::-1]) == [(2**53 + 3, 2.5), (2**53 + 2, 1.5), (2**53 + 1, 0.5)]
    assert list(rows.source[1:]) == [(2**53 + 2, 1.5), (2**53 + 3, 2.5)]
    assert list(block.mapped(lambda row: (row[0] + 1, row[1]))) == [
        (2**53 + 3, 1.5),
        (2**53 + 4, 2.5),
    ]
    pd.testing.assert_frame_equal(frame, before)


def test_positional_http_frame_rows_preserve_duplicate_source_labels_and_slices():
    frame = pd.DataFrame([[1, 2], [3, 4]], columns=["same", "same"])
    rows = dataframe_rows(frame)
    assert len(rows) == 2
    assert rows[0] == (1, 2)
    assert list(rows) == [(1, 2), (3, 4)]
    assert list(rows[1:]) == [(3, 4)]


def test_preflight_rejects_unknown_size_inner_batches_without_consuming_them():
    def rows():
        pytest.fail("Unknown-size batch must not be materialized before validation.")
        yield (1,)

    with pytest.raises(ValueError, match="replayable known-size"):
        prepared_rows(rows(), ["id"], tuple)


@pytest.mark.parametrize("transport", ["http", "native"])
def test_lazy_dataframe_preflight_keeps_actual_sdk_batch_geometry(transport):
    schema = {"value": "SimpleAggregateFunction(any, String)"}
    frame = pd.DataFrame({"value": ["a", "bbb", "c" * 100, None]}, dtype=object)
    # Use a non-nullable actual writer and valid input for this geometry comparison.
    frame.iloc[-1, 0] = "d"
    connection = client(transport)
    from_frame = validation.validate_client_write_capabilities(connection, schema, batches=[frame])
    from_rows = validation.validate_client_write_capabilities(
        connection,
        schema,
        batches=[[tuple(row) for row in frame.itertuples(index=False, name=None)]],
    )
    assert from_frame.geometry_digest == from_rows.geometry_digest
    assert from_frame.certified_input_count == from_rows.certified_input_count == len(frame)
    from_frame.require_complete(len(frame))


@pytest.mark.parametrize("transport", ["http", "native"])
def test_lazy_client_validation_still_rejects_the_last_invalid_value(transport):
    values = [7] * 1_000 + [2**80]
    frame = pd.DataFrame({"value": pd.Series(values, dtype=object)})
    with pytest.raises(validation.ClientWriteValidationError):
        validation.validate_client_write_capabilities(
            client(transport), {"value": "SimpleAggregateFunction(sum, UInt64)"}, batches=[frame]
        )
    assert frame.value.tolist() == values


def test_native_binary_preflight_is_lazy_and_keeps_active_context_private(monkeypatch):
    connection = client("native")
    connection.context.client_settings = {
        **connection.context.client_settings,
        "strings_as_bytes": True,
        "strings_encoding": "utf-8",
    }
    settings = dict(connection.context.client_settings)
    schema = (("text", "String"),)
    codecs = SimpleNamespace(
        active_context=connection.context,
        connection=connection,
        schema=schema,
        normalization=dict(schema),
    )
    source = [(b"a",), ("b",), ("c",)]
    rows = prepared_rows(source, ["text"], tuple)
    context, encoded = validation._native_batch_context(codecs, rows)
    assert isinstance(encoded, PreparedRows)
    assert encoded.source is rows.source
    assert len(encoded) == 3
    assert list(encoded[1:]) == [(b"b",), (b"c",)]
    assert list(encoded) == [(b"a",), (b"b",), (b"c",)]
    assert source == [(b"a",), ("b",), ("c",)]
    context.client_settings["strings_encoding"] = "ascii"
    assert connection.context.client_settings == settings
