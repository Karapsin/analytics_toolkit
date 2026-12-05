"""Public read memory boundaries and atomic file-only exports."""

from __future__ import annotations

import csv
import importlib
from contextlib import contextmanager
from datetime import datetime
from decimal import Decimal

import pandas as pd
import pytest
from analytics_toolkit import sql
from analytics_toolkit.sql.backends.models import ReadColumnResult
from analytics_toolkit.sql.dml.io.read_results import collect_read_columns
from openpyxl import load_workbook

from tests.sql._support.fakes import FakeDbapiConnection

read_module = importlib.import_module("analytics_toolkit.sql.dml.io.read_sql")
stream_module = importlib.import_module("analytics_toolkit.sql.backends.read_stream")


def connect(monkeypatch, rows, columns, *, backend="trino"):
    connection = FakeDbapiConnection(rows=rows, description=[(name,) for name in columns])
    monkeypatch.setattr(read_module, "get_sql_connection", lambda _key: connection)
    monkeypatch.setattr(stream_module, "READ_PAGE_SIZE", 2)
    return connection


def test_scalar_retains_only_two_cells_while_counting_the_full_shape():
    closed = []

    def batches():
        try:
            for _ in range(100):
                yield ReadColumnResult(("n",), ([object()] * 100,), 100)
        finally:
            closed.append(True)

    result = collect_read_columns(batches(), "scalar")
    assert result.row_count == 10_000
    assert len(result.columns[0]) == 2
    assert closed == [True]


@pytest.mark.parametrize("output", ["scalar", "list"])
def test_scalar_and_list_do_not_construct_a_dataframe(monkeypatch, output):
    connect(monkeypatch, [(2**63,), (None,)] if output == "list" else [(2**63,)], ["n"])
    monkeypatch.setattr(
        read_module,
        "dataframe_from_column_result",
        lambda _result: pytest.fail("This output must not construct a DataFrame."),
    )
    result = sql.read("trino", "select n from source", output_type=output, retry_cnt=1)
    if output == "scalar":
        assert result == 2**63
    else:
        assert result[0] == 2**63
        assert result[1] is pd.NA


@pytest.mark.parametrize("extension", ["csv", "xlsx"])
def test_export_only_streams_multiple_pages_and_returns_metadata_count(
    monkeypatch, tmp_path, extension
):
    rows = [(1, "one"), (2, "two"), (3, None)]
    connection = connect(monkeypatch, rows, ["id", "label"])
    destination = tmp_path / f"report.{extension}"
    result = sql.read(
        "trino",
        "select id, label from source",
        retry_cnt=1,
        **{"to_csv" if extension == "csv" else "to_excel": str(destination)},
        export_only=True,
        return_metadata=True,
    )
    assert result.rows == result.metadata.read_rows == result.metadata.source_rows == 3
    assert result.data is None
    assert connection.close_calls == 1
    if extension == "csv":
        with destination.open(newline="") as handle:
            assert list(csv.reader(handle)) == [
                ["id", "label"],
                ["1", "one"],
                ["2", "two"],
                ["3", ""],
            ]
    else:
        workbook = load_workbook(destination, read_only=True)
        try:
            assert list(workbook.active.values) == [
                ("id", "label"),
                (1, "one"),
                (2, "two"),
                (3, None),
            ]
        finally:
            workbook.close()
    assert set(tmp_path.iterdir()) == {destination, tmp_path / ".connections"}


@pytest.mark.parametrize("extension", ["csv", "xlsx"])
def test_export_only_empty_result_preserves_headers(monkeypatch, tmp_path, extension):
    connect(monkeypatch, [], ["id", "label"])
    destination = tmp_path / f"empty.{extension}"
    result = sql.read(
        "trino",
        "select id, label from source",
        retry_cnt=1,
        **{"to_csv" if extension == "csv" else "to_excel": str(destination)},
        export_only=True,
    )
    assert result == 0
    if extension == "csv":
        assert destination.read_text() == "id,label\n"
    else:
        workbook = load_workbook(destination, read_only=True)
        try:
            assert list(workbook.active.values) == [("id", "label")]
        finally:
            workbook.close()


def test_export_retries_without_publishing_partial_file(monkeypatch, tmp_path):
    destination = tmp_path / "result.csv"
    destination.write_text("original\n")
    calls = []
    adapter = read_module.get_backend_adapter("trino")

    def batches(_connection, _query):
        calls.append(True)
        yield ReadColumnResult(("n",), ([1],), 1)
        assert destination.read_text() == "original\n"
        if len(calls) == 1:
            message = "transient stream failure"
            raise RuntimeError(message)
        yield ReadColumnResult(("n",), ([2],), 1)

    monkeypatch.setattr(adapter, "iter_read_columns", batches)
    monkeypatch.setattr(read_module, "get_sql_connection", lambda _key: FakeDbapiConnection())
    count = sql.read(
        "trino",
        "select n",
        to_csv=str(destination),
        export_only=True,
        retry_cnt=2,
        timeout_increment=0,
    )
    assert count == 2
    assert destination.read_text() == "n\n1\n2\n"
    assert len(calls) == 2
    assert set(tmp_path.iterdir()) == {destination, tmp_path / ".connections"}


def test_failed_excel_export_preserves_destination_and_removes_spools(monkeypatch, tmp_path):
    exports = importlib.import_module("analytics_toolkit.sql.dml.io.read_exports")
    connect(monkeypatch, [(1,), (2,)], ["n"])
    monkeypatch.setattr(exports, "EXCEL_MAX_ROWS", 2)
    destination = tmp_path / "result.xlsx"
    destination.write_bytes(b"existing workbook")
    with pytest.raises(ValueError, match="row limit"):
        sql.read("trino", "select n", to_excel=str(destination), export_only=True, retry_cnt=1)
    assert destination.read_bytes() == b"existing workbook"
    assert set(tmp_path.iterdir()) == {destination, tmp_path / ".connections"}


@pytest.mark.parametrize(
    "options",
    [
        {"export_only": True},
        {"export_only": 1, "to_csv": "result.csv"},
        {"export_only": True, "to_csv": "s3://bucket/result.csv"},
        {"export_only": True, "to_excel": "result.xls"},
    ],
)
def test_invalid_export_only_options_fail_before_connection(monkeypatch, options):
    monkeypatch.setattr(
        read_module, "get_sql_connection", lambda _key: pytest.fail("Must validate first.")
    )
    with pytest.raises(read_module.InvalidSqlInputError):
        sql.read("trino", "select n", **options)


def test_export_row_limit_reaches_driver(monkeypatch, tmp_path):
    connection = connect(monkeypatch, [(1,)], ["n"])
    count = sql.read(
        "trino",
        "select n from source",
        row_limit=1,
        to_csv=str(tmp_path / "n.csv"),
        export_only=True,
    )
    assert count == 1
    assert "LIMIT 1" in connection.executed[0]


@pytest.mark.parametrize(
    "query",
    [
        "(select n from source)",
        "((select n from source union select n from other_source))",
        "(values (1))",
        "table public.events",
        '(table "Mixed.Schema"."Mixed.Table")',
    ],
)
def test_export_parenthesized_and_table_queries_stream_unchanged(monkeypatch, tmp_path, query):
    connection = connect(monkeypatch, [(1,)], ["n"], backend="gp")
    target = tmp_path / "result.csv"
    assert sql.read("gp", query, to_csv=str(target), export_only=True, retry_cnt=1) == 1
    assert connection.executed == [query]
    assert target.read_text() == "n\n1\n"


@pytest.mark.parametrize(
    "query",
    [
        "delete from source returning n",
        "with changed as (delete from source returning n) select n from changed",
        "select n into created from source",
        "show search_path",
        "(with changed as (delete from source returning n) select n from changed)",
        "(select n into created from source)",
        "table public.events; delete from source",
    ],
)
def test_export_rejects_nonstreamable_statement_before_side_effects(monkeypatch, tmp_path, query):
    monkeypatch.setattr(
        read_module,
        "get_sql_connection",
        lambda _key: pytest.fail("Must reject before connecting."),
    )
    with pytest.raises(
        read_module.InvalidSqlInputError, match=r"export_only requires|exactly one SQL statement"
    ):
        sql.read("gp", query, to_csv=str(tmp_path / "result.csv"), export_only=True)
    assert list(tmp_path.iterdir()) == [tmp_path / ".connections"]


def test_excel_export_uses_existing_value_conventions(monkeypatch, tmp_path):
    connect(
        monkeypatch,
        [(Decimal("1.2300"), datetime(2025, 1, 1, tzinfo=None), [1, 2], float("inf"))],  # noqa: DTZ001 -- Excel requires naive timestamps.
        ["decimal", "when", "nested", "infinity"],
    )
    destination = tmp_path / "typed.xlsx"
    sql.read(
        "trino", "select n from source", to_excel=str(destination), export_only=True, retry_cnt=1
    )
    workbook = load_workbook(destination, read_only=True)
    try:
        assert list(workbook.active.values)[1] == (
            "1.2300",
            datetime(2025, 1, 1, tzinfo=None),  # noqa: DTZ001 -- Excel requires naive timestamps.
            "[1, 2]",
            "inf",
        )
    finally:
        workbook.close()


@pytest.mark.parametrize("empty", [False, True])
def test_clickhouse_column_stream_preserves_empty_header_and_exact_values(
    monkeypatch, tmp_path, empty
):
    class Client:
        @contextmanager
        def query_column_stream(self, _query):
            yield iter(
                [
                    ReadColumnResult(("n",), ([],), 0),
                    *([] if empty else [ReadColumnResult(("n",), ([Decimal("1.2300")],), 1)]),
                ]
            )

        def close(self):
            pass

    monkeypatch.setattr(read_module, "get_sql_connection", lambda _key: Client())
    destination = tmp_path / "ch.csv"
    count = sql.read("ch", "select n", to_csv=str(destination), export_only=True, retry_cnt=1)
    assert count == int(not empty)
    assert destination.read_text() == ("n\n" if empty else "n\n1.2300\n")
