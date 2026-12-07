"""Borrowed results keep their validation, exact carriers and ownership boundaries."""

from __future__ import annotations

from decimal import Decimal

import pandas as pd
import pytest
from analytics_toolkit.sql.backends.models import ReadColumnResult
from analytics_toolkit.sql.connection.errors import InvalidSqlInputError
from analytics_toolkit.sql.dml.io import read_results


def test_borrowed_duplicate_dictionary_names_fail_without_mutating_vectors():
    columns = ([1, 2], [3, 4])
    result = ReadColumnResult(("same", "same"), columns, 2)
    with pytest.raises(InvalidSqlInputError, match=r"duplicates:.*same"):
        read_results.format_column_output(result, "dict")
    assert columns == ([1, 2], [3, 4])


@pytest.mark.parametrize("width", [0, 2])
def test_borrowed_list_rejects_non_single_column_results(width):
    columns = tuple([index] for index in range(width))
    result = ReadColumnResult(tuple(f"column_{index}" for index in range(width)), columns, 1)
    with pytest.raises(InvalidSqlInputError, match=f"received {width}"):
        read_results.format_column_output(result, "list")
    assert columns == tuple([index] for index in range(width))


def test_borrowed_dataframe_preserves_duplicate_names_nullable_uint64_and_decimal():
    columns = ([2**63, None], [Decimal("1.2300"), None])
    result = ReadColumnResult(("value", "value"), columns, 2)
    frame = read_results.format_column_output(result, "df")
    assert frame.columns.tolist() == ["value", "value"]
    assert str(frame.dtypes.iloc[0]) == "UInt64"
    assert frame.iloc[0, 0] == 2**63
    assert frame.iloc[1, 0] is pd.NA
    assert frame.iloc[0, 1] == Decimal("1.2300")
    assert frame.iloc[1, 1] is None
    assert columns == ([2**63, None], [Decimal("1.2300"), None])


def test_mixed_owned_list_preserves_object_values_across_bounded_inference(monkeypatch):
    values = [1, "text", None, 1.25]
    original = values.copy()
    result = read_results._OwnedReadColumnResult(("value",), (values,), len(values))
    monkeypatch.setattr(read_results, "_OUTPUT_PAGE_SIZE", 2)
    output = read_results.format_column_output(result, "list")
    assert output is values
    assert output == original
    assert [type(value) for value in output] == [type(value) for value in original]
