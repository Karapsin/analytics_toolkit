from __future__ import annotations

import importlib
from decimal import Decimal
from types import SimpleNamespace
from typing import Any

import pandas as pd
import pytest
from analytics_toolkit.sql.backends.models import ReadColumnResult
from analytics_toolkit.sql.dml.io.dataframes import (
    column_result_from_rows,
    dataframe_from_column_result,
)
from trino.client import TrinoRequest

from tests.sql._support.fakes import FakeDbapiConnection
from tests.sql._support.read_columns import column_stream

execute_read_module = importlib.import_module("analytics_toolkit.sql.dml.io.execute_read")
read_sql_module = importlib.import_module("analytics_toolkit.sql.dml.io.read_sql")
sql_module = importlib.import_module("analytics_toolkit.sql")


def _trino_row() -> Any:
    try:
        types = importlib.import_module("trino.types")
    except ModuleNotFoundError as error:
        if error.name != "trino.types":
            raise
        # The supported minimum client exposes the JSON list directly.
        raw = [1, "example"]
        response = SimpleNamespace(
            ok=True,
            status_code=200,
            headers={},
            json=lambda: {
                "id": "offline",
                "stats": {},
                "infoUri": "https://example.test/query",
                "data": [[raw]],
            },
        )
        [(row,)] = TrinoRequest.process(SimpleNamespace(), response).rows
        assert row is raw
        return row
    return types.NamedRowTuple([1, "example"], ["id", "label"], ["bigint", "varchar"])


def _assert_trino_row_fields(row: Any) -> None:
    assert tuple(row) == (1, "example")
    if not isinstance(row, list):
        assert row.id == 1
        assert row.label == "example"


@pytest.mark.parametrize(
    "shape", ["row", "array_row", "ragged", "map", "mixed", "nulls", "array_int"]
)
def test_dataframe_preserves_nested_backend_objects(shape: str) -> None:
    row = _trino_row()
    cases: dict[str, list[Any]] = {
        "row": [row, None],
        "array_row": [[row], [], None],
        "ragged": [[row], [row, row], [], None],
        "map": [{"item": row}, {}, None],
        "mixed": [row, {"item": row}, [row], None],
        "nulls": [[row], None, pd.NA, pd.NaT],
        "array_int": [[1, 2], [], None],
    }
    values = cases[shape]

    dataframe = dataframe_from_column_result(
        column_result_from_rows(("value",), [(value,) for value in values])
    )

    assert dataframe.shape == (len(values), 1)
    assert str(dataframe.dtypes.iloc[0]) == "object"
    for index, value in enumerate(values):
        assert dataframe.iloc[index, 0] is value
    _assert_trino_row_fields(row)


@pytest.mark.parametrize(
    ("operation", "output_type"), [("read", "df"), ("read", "dict"), ("execute_read", "df")]
)
def test_public_reads_preserve_trino_rows_without_retry(
    monkeypatch: pytest.MonkeyPatch, operation: str, output_type: str
) -> None:
    row = _trino_row()
    nested = [row]
    connection = FakeDbapiConnection(
        rows=[(row, nested), (None, [])],
        description=[("record",), ("records",)],
    )
    module = read_sql_module if operation == "read" else execute_read_module
    monkeypatch.setattr(module, "get_sql_connection", lambda _key: connection)

    if operation == "read":
        result = sql_module.read("trino", "select record, records", output_type=output_type)
    else:
        result = sql_module.execute_read("trino", "select record, records")

    if output_type == "df":
        assert result.shape == (2, 2)
        assert result.dtypes.astype(str).tolist() == ["object", "object"]
        assert result.iloc[0, 0] is row
        assert result.iloc[0, 1] is nested
        assert result.iloc[1, 0] is None
        assert result.iloc[1, 1] == []
    else:
        assert list(result) == ["record", "records"]
        assert result["record"][0] is row
        assert result["records"][0] is nested
        assert result["record"][1] is None
        assert result["records"][1] == []
    _assert_trino_row_fields(row)
    assert connection.executed == ["select record, records"]
    assert connection.close_calls == 1


def test_dataframe_infers_modern_nullable_dtypes_from_raw_columns() -> None:
    large_integer = 2**53 + 1
    result = column_result_from_rows(
        ("id", "flag", "score", "label", "amount"),
        [
            (large_integer, True, 1.0, "one", Decimal("12.3400")),
            (None, None, None, None, None),
        ],
    )

    dataframe = dataframe_from_column_result(result)

    assert dataframe.dtypes.astype(str).tolist() == [
        "Int64",
        "boolean",
        "Float64",
        "string",
        "object",
    ]
    assert int(dataframe.loc[0, "id"]) == large_integer
    assert dataframe.loc[0, "score"] == 1.0
    assert dataframe.loc[0, "amount"] == Decimal("12.3400")
    assert dataframe.iloc[1].isna().all()


def test_dataframe_preserves_unsigned_and_unrepresentable_integers() -> None:
    result = column_result_from_rows(
        ("unsigned", "mixed_range", "too_large"),
        [
            (2**63, -1, 2**64),
            (None, 2**63, None),
        ],
    )

    dataframe = dataframe_from_column_result(result)

    assert dataframe.dtypes.astype(str).tolist() == ["UInt64", "object", "object"]
    assert int(dataframe.loc[0, "unsigned"]) == 2**63
    assert dataframe.loc[1, "mixed_range"] == 2**63
    assert dataframe.loc[0, "too_large"] == 2**64


def test_dataframe_preserves_duplicate_empty_and_columnless_results() -> None:
    duplicate = dataframe_from_column_result(
        column_result_from_rows(("value", "value"), [(1, "one"), (None, None)])
    )
    empty = dataframe_from_column_result(column_result_from_rows(("id",), []))
    columnless = dataframe_from_column_result(ReadColumnResult((), (), 2))

    assert duplicate.columns.tolist() == ["value", "value"]
    assert duplicate.dtypes.astype(str).tolist() == ["Int64", "string"]
    assert duplicate.iloc[0, 0] == 1
    assert duplicate.iloc[0, 1] == "one"
    assert duplicate.iloc[1].isna().all()
    assert empty.shape == (0, 1)
    assert str(empty.dtypes.iloc[0]) == "object"
    assert columnless.shape == (2, 0)


def test_read_dataframe_preserves_nullable_integer_precision(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    large_integer = 2**53 + 1
    connection = FakeDbapiConnection(
        rows=[(large_integer,), (None,)],
        description=[("contact_id",)],
    )
    monkeypatch.setattr(read_sql_module, "get_sql_connection", lambda _key: connection)

    dataframe = sql_module.read("gp", "select contact_id", retry_cnt=1)

    assert str(dataframe.dtypes["contact_id"]) == "Int64"
    assert int(dataframe.loc[0, "contact_id"]) == large_integer
    assert dataframe.loc[1, "contact_id"] is pd.NA


def test_clickhouse_read_dataframe_uses_raw_columns(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    queries: list[tuple[str, bool]] = []

    class Client:
        def query_column_stream(self, sql: str) -> Any:
            return column_stream(self.query(sql, column_oriented=True))

        def query(self, sql: str, *, column_oriented: bool) -> SimpleNamespace:
            queries.append((sql, column_oriented))
            return SimpleNamespace(
                column_names=("contact_id",),
                result_columns=([2**53 + 1, None],),
                row_count=2,
            )

        def close(self) -> None:
            return None

    monkeypatch.setattr(read_sql_module, "get_sql_connection", lambda _key: Client())

    dataframe = sql_module.read("ch", "select contact_id", retry_cnt=1)

    assert str(dataframe.dtypes["contact_id"]) == "Int64"
    assert int(dataframe.loc[0, "contact_id"]) == 2**53 + 1
    assert queries == [("select contact_id", True)]


def test_execute_read_preserves_nullable_integer_precision(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    large_integer = 2**53 + 1
    connection = FakeDbapiConnection(
        rows=[(large_integer,), (None,)],
        description=[("contact_id",)],
    )
    monkeypatch.setattr(execute_read_module, "get_sql_connection", lambda _key: connection)

    dataframe = sql_module.execute_read("trino", "select contact_id", retry_cnt=1)

    assert str(dataframe.dtypes["contact_id"]) == "Int64"
    assert int(dataframe.loc[0, "contact_id"]) == large_integer
    assert dataframe.loc[1, "contact_id"] is pd.NA
