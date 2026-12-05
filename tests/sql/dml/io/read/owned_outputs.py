"""Owned public outputs release raw vectors without mutating compatibility inputs."""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from unittest.mock import Mock

import numpy as np
import pandas as pd
import pytest
from analytics_toolkit.sql.backends.models import ReadColumnResult
from analytics_toolkit.sql.dml.io import dataframes, read_results


def test_owned_dataframe_releases_each_column_before_normalizing_the_next(monkeypatch):
    columns = ([1, None], [True, None], [Decimal("1.2300"), None])
    result = ReadColumnResult(("n", "flag", "amount"), columns, 2)
    normalize = dataframes._modern_array
    calls = []

    def normalizing(values):
        index = len(calls)
        assert all(not earlier for earlier in columns[:index])
        assert values is columns[index]
        calls.append(index)
        return normalize(values)

    monkeypatch.setattr(dataframes, "_modern_array", normalizing)
    frame = dataframes._dataframe_from_owned_column_result(result)
    assert calls == [0, 1, 2]
    assert columns == ([], [], [])
    assert frame.dtypes.astype(str).tolist() == ["Int64", "boolean", "object"]
    assert frame.n.iloc[0] == 1
    assert frame.amount.iloc[0] == Decimal("1.2300")
    assert frame.amount.iloc[1] is None


def test_compatibility_dataframe_formatter_does_not_clear_caller_columns():
    columns = ([1, None], [Decimal("1.2300"), None])
    result = ReadColumnResult(("n", "amount"), columns, 2)
    frame = dataframes.dataframe_from_column_result(result)
    assert columns == ([1, None], [Decimal("1.2300"), None])
    frame.iloc[0, 0] = 99
    assert columns[0][0] == 1


def test_owned_zero_column_frame_keeps_row_count():
    result = ReadColumnResult((), (), 3)
    frame = dataframes._dataframe_from_owned_column_result(result)
    assert frame.shape == (3, 0)


def test_opaque_array_adopts_only_its_initialized_private_buffer(monkeypatch):
    nested = {"x": [1, 2]}
    values = [nested, Decimal("1.2300"), None]
    construct = pd.array
    adopted = []

    def array(objects, *, dtype, copy):
        assert isinstance(objects, np.ndarray)
        assert objects.dtype == np.dtype(object)
        assert list(objects) == values
        assert copy is False
        adopted.append(objects)
        return construct(objects, dtype=dtype, copy=copy)

    monkeypatch.setattr(pd, "array", array)
    output = dataframes._object_array(values)
    assert len(adopted) == 1
    assert output[0] is nested
    assert output[1] is values[1]
    assert output[2] is None
    output[2] = "new"
    assert adopted[0][2] == "new"
    assert values[2] is None


@pytest.mark.parametrize(
    "values",
    [
        [1, None, 2],
        [2**63, None, 2**63 + 1],
        [True, None, False],
        [1.5, None, 2.5],
        ["x", None, "z"],
        [1, 1.5, None],
        [1, True, None],
        [None, None, None],
        [np.int8(1), np.int8(2), None],
        [Decimal("1.2300"), None, Decimal("4.5600")],
        [[1, 2], None, {"x": 1}],
        [datetime(2026, 1, 1), None, datetime(2026, 1, 3)],  # noqa: DTZ001 -- public naive timestamp coercion.
    ],
)
def test_owned_list_reuses_retained_list_with_bounded_pandas_tolist_pages(monkeypatch, values):
    expected = dataframes._modern_array(values).tolist()
    result = read_results.collect_read_columns(
        iter([ReadColumnResult(("n",), (values,), len(values))]), "list"
    )
    owned = result.columns[0]
    normalize = dataframes._modern_array
    pages = []
    copied = []

    class Array:
        def __init__(self, array):
            self.array = array

        def __len__(self):
            return len(self.array)

        def __getitem__(self, key):
            assert owned == expected[: key.start]
            block = self.array[key]
            pages.append(len(block))
            return block

    def normalizing(source):
        assert source is owned
        copied.append(True)
        return Array(normalize(source))

    monkeypatch.setattr(dataframes, "_modern_array", normalizing)
    monkeypatch.setattr(read_results, "_OUTPUT_PAGE_SIZE", 2)
    output = read_results.format_column_output(result, "list")
    assert output is owned
    assert copied == [True]
    assert pages == [2, 1]
    assert len(output) == len(expected)
    for actual, wanted in zip(output, expected):
        assert type(actual) is type(wanted)
        if wanted is pd.NA or wanted is pd.NaT:
            assert actual is wanted
        else:
            assert actual == wanted


def test_empty_owned_list_requires_no_array_and_returns_the_retained_list(monkeypatch):
    result = read_results.collect_read_columns(iter([ReadColumnResult(("n",), ([],), 0)]), "list")
    normalize = Mock(side_effect=AssertionError("Empty output needs no array."))
    monkeypatch.setattr(dataframes, "_modern_array", normalize)
    assert read_results.format_column_output(result, "list") is result.columns[0]
    normalize.assert_not_called()


def test_compatibility_list_formatter_does_not_clear_caller_values():
    values = [1, None]
    result = ReadColumnResult(("n",), (values,), 2)
    output = read_results.format_column_output(result, "list")
    assert values == [1, None]
    assert output is not values
    assert output[0] == 1
    assert output[1] is pd.NA
