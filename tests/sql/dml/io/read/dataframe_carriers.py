"""Legacy dataframe carriers retain public scalar/list validation and exact values."""

from __future__ import annotations

import importlib
from decimal import Decimal

import pandas as pd
import pytest
from analytics_toolkit import sql

from tests.sql._support.fakes import FakeDbapiConnection

read_module = importlib.import_module("analytics_toolkit.sql.dml.io.read_sql")


def frame_read(monkeypatch, frame, output_type):
    """Model an existing dataframe-returning read provider at its operation boundary."""
    connection = FakeDbapiConnection()
    monkeypatch.setattr(read_module, "get_sql_connection", lambda _key: connection)
    monkeypatch.setattr(read_module, "_read_backend", lambda *_args, **_kwargs: frame)
    result = sql.read(
        "gp", "select value", output_type=output_type, return_metadata=True, retry_cnt=1
    )
    assert connection.close_calls == 1
    assert result.rows == result.metadata.read_rows == len(frame)
    return result.data


@pytest.mark.parametrize(
    "value",
    [
        2**63 + 7,
        Decimal("1.234567890123456789"),
        pd.Timestamp("2025-01-01T00:00:00.000000001Z"),
        pd.NA,
    ],
)
def test_dataframe_scalar_provider_preserves_exact_cell_and_missing_identity(monkeypatch, value):
    frame = pd.DataFrame({"value": pd.array([value], dtype=object)})
    before = frame.copy(deep=True)
    result = frame_read(monkeypatch, frame, "scalar")
    if value is pd.NA:
        assert result is pd.NA
    else:
        assert result == value
        assert type(result) is type(value)
    pd.testing.assert_frame_equal(frame, before)


@pytest.mark.parametrize(
    "values",
    [
        [],
        [1, pd.NA],
        [Decimal("1.00"), None],
        [pd.Timestamp("2025-01-01T00:00:00.000000001Z"), pd.NaT],
    ],
)
def test_dataframe_list_provider_preserves_order_nulls_and_temporal_values(monkeypatch, values):
    frame = pd.DataFrame({"value": pd.array(values, dtype=object)})
    result = frame_read(monkeypatch, frame, "list")
    assert result == values
    assert result is not values
    assert frame["value"].tolist() == values


@pytest.mark.parametrize("shape", [(0, 1), (2, 1), (1, 0), (1, 2)])
def test_dataframe_scalar_provider_rejects_wrong_complete_shape(monkeypatch, shape):
    rows, columns = shape
    frame = pd.DataFrame(index=range(rows), columns=range(columns))
    with pytest.raises(
        read_module.InvalidSqlInputError, match=rf"received shape \({rows}, {columns}\)"
    ):
        frame_read(monkeypatch, frame, "scalar")
    assert frame.shape == shape


@pytest.mark.parametrize("columns", [0, 2])
def test_dataframe_list_provider_rejects_wrong_column_count(monkeypatch, columns):
    frame = pd.DataFrame(index=range(1), columns=range(columns))
    with pytest.raises(
        read_module.InvalidSqlInputError, match=rf"requires exactly one column; received {columns}"
    ):
        frame_read(monkeypatch, frame, "list")
