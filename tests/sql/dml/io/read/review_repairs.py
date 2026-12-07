"""Retain legacy read carriers and validate bounded stream shapes before formatting."""

from __future__ import annotations

import importlib
from decimal import Decimal

import numpy as np
import pandas as pd
import pytest
from analytics_toolkit import sql
from analytics_toolkit.sql.backends import get_backend_adapter
from analytics_toolkit.sql.backends.models import ReadColumnResult
from analytics_toolkit.sql.dml.io import dataframes
from analytics_toolkit.sql.dml.io.read_results import (
    _OwnedReadColumnResult,
    collect_read_columns,
    format_column_output,
)

from tests.sql._support.fakes import FakeDbapiConnection

read_module = importlib.import_module("analytics_toolkit.sql.dml.io.read_sql")


@pytest.mark.parametrize("output", ["df", "scalar", "list"])
@pytest.mark.parametrize("backend", ["gp", "trino", "ch"])
def test_public_read_respects_legacy_dataframe_only_provider(monkeypatch, output, backend):
    parent = type(get_backend_adapter(backend))
    calls = []

    class Provider(parent):
        def read_dataframe(self, connection, query, **kwargs):
            calls.append((connection, query))
            return pd.DataFrame({"value": [Decimal("1.00000000001")]})

    adapter = Provider()
    connection = FakeDbapiConnection()
    monkeypatch.setattr(read_module, "get_backend_adapter", lambda _backend: adapter)
    monkeypatch.setattr(read_module, "get_sql_connection", lambda _key: connection)
    result = sql.read(backend, "select value", output_type=output, retry_cnt=1)
    actual = result.iloc[0, 0] if output == "df" else result[0] if output == "list" else result
    assert actual == Decimal("1.00000000001")
    assert calls == [(connection, "select value")]
    assert connection.executed == []


@pytest.mark.parametrize(("output", "names"), [("list", ("a", "b")), ("dict", ("a", "a"))])
def test_bad_output_header_drains_effects_then_reports_shape(output, names):
    events = []

    def source():
        yield ReadColumnResult(names, ([], []), 0)
        events.append("expression evaluated")
        yield ReadColumnResult(names, ([1], [2]), 1)
        events.append("completed")

    with pytest.raises(read_module.InvalidSqlInputError):
        collect_read_columns(source(), output)
    assert events == ["expression evaluated", "completed"]


def test_bad_output_header_does_not_hide_later_backend_error():
    def source():
        yield ReadColumnResult(("a", "b"), ([], []), 0)
        message = "division by zero"
        raise ZeroDivisionError(message)

    with pytest.raises(ZeroDivisionError, match="division by zero"):
        collect_read_columns(source(), "list")


@pytest.mark.parametrize(
    "batch",
    [
        ReadColumnResult(("a",), ([1],), 2),
        ReadColumnResult(("a",), ([],), 1),
        ReadColumnResult(("a",), ([1], [2]), 1),
        ReadColumnResult(("a",), ([],), -1),
    ],
)
def test_inconsistent_stream_geometry_is_rejected(batch):
    with pytest.raises(ValueError, match="inconsistent column lengths"):
        collect_read_columns(iter([batch]), "scalar")
    with pytest.raises(ValueError, match="inconsistent column lengths"):
        format_column_output(batch, "dict")


def test_borrowed_dictionary_vectors_are_not_given_to_the_caller():
    source = [1, 2]
    result = format_column_output(ReadColumnResult(("value",), (source,), 2), "dict")
    result["value"].append(3)
    assert source == [1, 2]


@pytest.mark.parametrize("values", [[Decimal("1.00"), None], [[1, 2], None]])
def test_owned_object_lists_require_no_intermediate_array(monkeypatch, values):
    monkeypatch.setattr(dataframes, "_object_array", lambda _v: pytest.fail("Avoidable array"))
    result = format_column_output(_OwnedReadColumnResult(("v",), (values,), len(values)), "list")
    assert result is values


def test_owned_integer_list_coercion_keeps_all_temporary_arrays_bounded(monkeypatch):
    values = list(range(25_000))
    calls = []
    original = pd.array

    def array(items, *args, **kwargs):
        calls.append(len(items))
        return original(items, *args, **kwargs)

    monkeypatch.setattr(pd, "array", array)
    result = format_column_output(_OwnedReadColumnResult(("v",), (values,), len(values)), "list")
    assert result is values
    assert result == list(range(25_000))
    assert calls == [10_000, 10_000, 5_000]


@pytest.mark.parametrize("column", [np.array([1, 2]), pd.array([1, None], dtype="Int64")])
def test_dataframe_column_vectors_keep_legacy_input_and_name_compatibility(column):
    result = dataframes.dataframe_from_columns([42], [column], row_count=2)
    assert result.columns.tolist() == ["42"]
    assert result.iloc[0, 0] == 1
    assert len(result) == 2


@pytest.mark.parametrize(
    "query", ["TABLE public.events", "(SELECT value FROM events)", "(SELECT 1 UNION SELECT 2)"]
)
def test_public_export_keeps_row_limit_for_table_and_parenthesized_queries(
    monkeypatch, tmp_path, query
):
    submitted = []

    def batches(_connection, statement):
        submitted.append(statement)
        yield ReadColumnResult(("value",), ([1, 2],), 2)

    monkeypatch.setattr(get_backend_adapter("gp"), "iter_read_columns", batches)
    monkeypatch.setattr(read_module, "get_sql_connection", lambda _key: FakeDbapiConnection())
    destination = tmp_path / "limited.csv"
    count = sql.read(
        "gp", query, export_only=True, to_csv=str(destination), row_limit=2, retry_cnt=1
    )
    assert count == 2
    assert destination.read_text() == "value\n1\n2\n"
    assert submitted == [f"SELECT * FROM (\n{query}\n) AS atk_export_result LIMIT 2"]
