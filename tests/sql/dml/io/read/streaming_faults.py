"""Failure isolation and value policies for bounded reads and file exports."""

from __future__ import annotations

import csv
import gzip
import importlib
import tarfile
import zipfile
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

import numpy as np
import pandas as pd
import pytest
from analytics_toolkit import sql
from analytics_toolkit.sql.backends.models import ReadColumnResult
from analytics_toolkit.sql.connection.errors import InvalidSqlInputError
from analytics_toolkit.sql.dml.io.read_exports import _excel_value
from analytics_toolkit.sql.dml.io.read_results import collect_read_columns
from analytics_toolkit.sql.execution.cancellation import (
    AsyncSqlCancelled,
    SqlCancellationScope,
    activate_cancellation_scope,
)
from analytics_toolkit.sql.execution.metadata_cancellation import cancellable_metadata_connection
from analytics_toolkit.sql.execution.observation import observe_sql, observed_connection
from openpyxl import load_workbook

from tests.sql._support.fakes import FakeDbapiConnection

read_module = importlib.import_module("analytics_toolkit.sql.dml.io.read_sql")
exports = importlib.import_module("analytics_toolkit.sql.dml.io.read_exports")


@pytest.mark.parametrize(("output", "names"), [("dict", ("n", "n")), ("list", ("a", "b"))])
def test_read_bad_header_drains_execution_without_retaining_payload(output, names):
    closed = []
    consumed = []

    def batches():
        try:
            yield ReadColumnResult(names, tuple([] for _ in names), 0)
            consumed.append(True)
            yield ReadColumnResult(names, tuple([1] for _ in names), 1)
        finally:
            closed.append(True)

    with pytest.raises(InvalidSqlInputError):
        collect_read_columns(batches(), output)
    assert closed == [True]
    assert consumed == [True]


def test_read_changed_metadata_is_rejected_and_stream_closed():
    closed = []

    def batches():
        try:
            yield ReadColumnResult(("a",), ([1],), 1)
            yield ReadColumnResult(("b",), ([2],), 1)
        finally:
            closed.append(True)

    with pytest.raises(ValueError, match="metadata changed"):
        collect_read_columns(batches(), "df")
    assert closed == [True]


def test_empty_transport_result_remains_an_empty_column_result():
    result = collect_read_columns(iter(()), "df")
    assert result.column_names == result.columns == ()
    assert result.row_count == 0


def test_column_stream_observation_spans_iteration_and_metadata_is_cancellable():
    events = []
    scope = SqlCancellationScope()

    class Observer:
        @contextmanager
        def submission(self, statement):
            events.append(("start", statement))
            yield
            events.append(("finish", statement))

    class Client:
        @contextmanager
        def query_column_stream(self, statement):
            assert scope.marker in statement
            events.append(("client", statement))

            def batches():
                assert [event[0] for event in events] == ["start", "client"]
                yield ReadColumnResult(("n",), ([1],), 1)

            yield batches()

    with activate_cancellation_scope(scope), observe_sql(Observer()):
        connection = cancellable_metadata_connection(observed_connection(Client()))
        with connection.query_column_stream("select n") as batches:
            (batch,) = batches
            assert batch.columns == ([1],)
    assert [event[0] for event in events] == ["start", "client", "finish"]


@pytest.mark.parametrize("extension", ["csv", "xlsx"])
def test_file_export_changed_metadata_preserves_existing_file(monkeypatch, tmp_path, extension):
    target = tmp_path / f"report.{extension}"
    target.write_bytes(b"existing")
    closed = []

    def batches(_connection, _query):
        try:
            yield ReadColumnResult(("a",), ([1],), 1)
            yield ReadColumnResult(("b",), ([2],), 1)
        finally:
            closed.append(True)

    monkeypatch.setattr(read_module.get_backend_adapter("trino"), "iter_read_columns", batches)
    monkeypatch.setattr(read_module, "get_sql_connection", lambda _key: FakeDbapiConnection())
    with pytest.raises(ValueError, match="metadata changed"):
        sql.read(
            "trino",
            "select a",
            export_only=True,
            retry_cnt=1,
            **{"to_csv" if extension == "csv" else "to_excel": str(target)},
        )
    assert target.read_bytes() == b"existing"
    assert closed == [True]
    assert set(tmp_path.iterdir()) == {target, tmp_path / ".connections"}


def test_csv_export_compression_follows_destination(monkeypatch, tmp_path):
    connection = FakeDbapiConnection(rows=[(1,), (None,)], description=[("n",)])
    monkeypatch.setattr(read_module, "get_sql_connection", lambda _key: connection)
    target = tmp_path / "report.csv.gz"
    assert sql.read("trino", "select n", to_csv=str(target), export_only=True, retry_cnt=1) == 2
    with gzip.open(target, "rt", newline="") as handle:
        assert list(csv.reader(handle)) == [["n"], ["1"], [""]]


def test_file_only_export_prints_requested_sql_once(monkeypatch, tmp_path, capsys):
    connection = FakeDbapiConnection(rows=[(1,)], description=[("n",)])
    monkeypatch.setattr(read_module, "get_sql_connection", lambda _key: connection)
    assert (
        sql.read(
            "trino",
            "select n",
            to_csv=str(tmp_path / "n.csv"),
            export_only=True,
            print_queries=True,
            retry_cnt=1,
        )
        == 1
    )
    assert "Executing query:\nselect n" in capsys.readouterr().out


@pytest.mark.parametrize("suffix", [".zip", ".tar", ".tar.gz", ".tar.bz2", ".tar.xz"])
def test_csv_archive_export_streams_members_with_correct_name(monkeypatch, tmp_path, suffix):
    connection = FakeDbapiConnection(rows=[(1,), (2,)], description=[("n",)])
    monkeypatch.setattr(read_module, "get_sql_connection", lambda _key: connection)
    target = tmp_path / f"report.csv{suffix}"
    assert sql.read("trino", "select n", to_csv=str(target), export_only=True, retry_cnt=1) == 2
    if suffix == ".zip":
        with zipfile.ZipFile(target) as archive:
            assert archive.namelist() == ["report.csv"]
            assert archive.read("report.csv") == b"n\n1\n2\n"
    else:
        with tarfile.open(target) as archive:
            assert archive.getnames() == ["report.csv"]
            with archive.extractfile("report.csv") as member:
                assert member.read() == b"n\n1\n2\n"
    assert set(tmp_path.iterdir()) == {target, tmp_path / ".connections"}


def test_csv_zip_export_enables_zip64_before_streaming_unknown_size(monkeypatch, tmp_path):
    original = zipfile.ZipFile
    write_flags = []

    class RecordingZipFile(original):
        def open(self, name, mode="r", pwd=None, *, force_zip64=False):
            if mode == "w":
                write_flags.append(force_zip64)
            return super().open(name, mode, pwd=pwd, force_zip64=force_zip64)

    monkeypatch.setattr(zipfile, "ZipFile", RecordingZipFile)
    connection = FakeDbapiConnection(rows=[(1,)], description=[("n",)])
    monkeypatch.setattr(read_module, "get_sql_connection", lambda _key: connection)
    target = tmp_path / "report.csv.zip"
    assert sql.read("trino", "select n", to_csv=str(target), export_only=True, retry_cnt=1) == 1
    assert write_flags == [True]
    with original(target) as archive:
        assert archive.read("report.csv") == b"n\n1\n"


@pytest.mark.parametrize("kind", ["missing_parent", "parent_file", "directory"])
def test_export_invalid_destination_rejects_before_connecting(monkeypatch, tmp_path, kind):
    if kind == "directory":
        destination = tmp_path / "folder.csv"
        destination.mkdir()
    else:
        parent = tmp_path / "parent"
        if kind == "parent_file":
            parent.write_text("parent remains a file")
        destination = parent / "report.csv"
    monkeypatch.setattr(
        read_module,
        "get_sql_connection",
        lambda _key: pytest.fail("Must validate before querying."),
    )
    with pytest.raises(InvalidSqlInputError, match="destination"):
        sql.read("trino", "select n", to_csv=str(destination), export_only=True)
    if kind == "parent_file":
        assert destination.parent.read_text() == "parent remains a file"


def test_export_cancellation_after_last_batch_does_not_publish(monkeypatch, tmp_path):
    target = tmp_path / "report.csv"
    target.write_text("existing")
    scope = SqlCancellationScope()
    connection = FakeDbapiConnection()

    def batches(_connection, _query):
        yield ReadColumnResult(("n",), ([1],), 1)
        scope.request_cancel()

    monkeypatch.setattr(read_module.get_backend_adapter("trino"), "iter_read_columns", batches)
    monkeypatch.setattr(read_module, "get_sql_connection", lambda _key: connection)
    with activate_cancellation_scope(scope), pytest.raises(AsyncSqlCancelled):
        sql.read("trino", "select n", to_csv=str(target), export_only=True, retry_cnt=1)
    assert target.read_text() == "existing"
    assert connection.close_calls == 1
    assert set(tmp_path.iterdir()) == {target, tmp_path / ".connections"}


def test_excel_column_limit_fails_before_publication(monkeypatch, tmp_path):
    monkeypatch.setattr(exports, "EXCEL_MAX_COLUMNS", 1)
    connection = FakeDbapiConnection(rows=[(1, 2)], description=[("a",), ("b",)])
    monkeypatch.setattr(read_module, "get_sql_connection", lambda _key: connection)
    target = tmp_path / "report.xlsx"
    with pytest.raises(ValueError, match="column limit"):
        sql.read("trino", "select a,b", to_excel=str(target), export_only=True, retry_cnt=1)
    assert not target.exists()
    assert list(tmp_path.iterdir()) == [tmp_path / ".connections"]


def test_excel_serializer_preserves_pandas_scalar_conventions():
    assert _excel_value(None) == _excel_value(pd.NA) == _excel_value(pd.NaT) == ""
    assert _excel_value(float("nan")) == _excel_value(Decimal("NaN")) == ""
    assert _excel_value(float("inf")) == "inf"
    assert _excel_value(float("-inf")) == "-inf"
    assert _excel_value(np.float64(1.25)) == 1.25
    assert _excel_value(np.int64(5)) == 5
    assert _excel_value(np.bool_(True)) is True
    assert _excel_value(date(2026, 1, 1)) == date(2026, 1, 1)
    assert _excel_value(timedelta(days=2)) == 2
    assert _excel_value({"x": 1}) == "{'x': 1}"
    assert _excel_value("label") == "label"
    with pytest.raises(ValueError, match="timezones"):
        _excel_value(datetime(2026, 1, 1, tzinfo=timezone.utc))


def test_excel_export_save_failure_closes_sheet_and_removes_owned_files(monkeypatch, tmp_path):
    from openpyxl import Workbook  # noqa: PLC0415 -- fault injection at file writer boundary.

    original = RuntimeError("save failed")

    def fail_save(self, filename):
        raise original

    monkeypatch.setattr(Workbook, "save", fail_save)
    connection = FakeDbapiConnection(rows=[(date(2026, 1, 1),)], description=[("day",)])
    monkeypatch.setattr(read_module, "get_sql_connection", lambda _key: connection)
    target = tmp_path / "report.xlsx"
    with pytest.raises(RuntimeError) as caught:
        sql.read("trino", "select day", to_excel=str(target), export_only=True, retry_cnt=1)
    assert caught.value is original
    assert not target.exists()
    assert list(tmp_path.iterdir()) == [tmp_path / ".connections"]


def test_excel_export_dates_keep_date_cells_and_empty_trailing_columns(monkeypatch, tmp_path):
    connection = FakeDbapiConnection(
        rows=[(date(2026, 1, 1), timedelta(days=1.5), None)],
        description=[("day",), ("interval",), ("missing",)],
    )
    monkeypatch.setattr(read_module, "get_sql_connection", lambda _key: connection)
    target = tmp_path / "report.xlsx"
    sql.read("trino", "select day,missing", to_excel=str(target), export_only=True, retry_cnt=1)
    workbook = load_workbook(target, read_only=True)
    try:
        assert list(workbook.active.values)[1] == (datetime(2026, 1, 1), 1.5, None)  # noqa: DTZ001 -- Excel stores naive timestamps.
        assert list(workbook.active.rows)[1][1].number_format == "0"
    finally:
        workbook.close()
