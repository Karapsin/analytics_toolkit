"""Whole-column export formatting survives extreme values and empty streams."""

from __future__ import annotations

import csv
import io
from datetime import date, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace

import numpy as np
import pytest
from analytics_toolkit.sql.backends.models import ReadColumnResult
from analytics_toolkit.sql.backends.native_scalars import NativeFloatNaN
from analytics_toolkit.sql.dml.io import read_exports
from analytics_toolkit.sql.dml.io.dataframes import dataframe_from_column_result
from openpyxl import load_workbook


def write_csv(tmp_path, values):
    path = tmp_path / "values.csv"
    batches = iter(ReadColumnResult(("value",), ([value],), 1) for value in values)
    assert read_exports._csv(batches, path, path) == len(values)
    with path.open(newline="") as stream:
        return list(csv.reader(stream))


@pytest.mark.parametrize(
    "values",
    [
        [Decimal("NaN"), Decimal("1.2300"), None],
        [NativeFloatNaN(float("nan")), 1.25, None],
        [datetime(2500, 1, 1), datetime(2500, 1, 2, 12, 30)],  # noqa: DTZ001 -- naive SQL values.
        [np.timedelta64(2**63 - 1, "W"), None],
        [True, False, None],
        [True, False, 2, 0.5, None, float("nan")],
        [datetime(2026, 1, 1, 12), datetime(2026, 1, 2, 13)],  # noqa: DTZ001 -- naive SQL values.
    ],
)
def test_csv_extremes_and_missing_values_match_whole_result_policy(tmp_path, values):
    frame = dataframe_from_column_result(ReadColumnResult(("value",), (values,), len(values)))
    expected = list(csv.reader(io.StringIO(frame.to_csv(index=False))))
    assert write_csv(tmp_path, values) == expected


@pytest.mark.parametrize("kind", ["i", "u"])
def test_csv_respects_supported_pandas_integral_boolean_promotion(monkeypatch, tmp_path, kind):
    samples = []

    def infer_sample(values):
        samples.append(values)
        return SimpleNamespace(dtype=SimpleNamespace(kind=kind))

    # Older supported pandas versions promote mixed Boolean/integer carriers.
    # Assert that CSV applies that reported policy, without converting full pages.
    monkeypatch.setattr(read_exports.pd, "array", infer_sample)
    assert write_csv(tmp_path, [True, False, 2, None]) == [
        ["value"],
        ["1"],
        ["0"],
        ["2"],
        [""],
    ]
    assert samples == [[True, 0, 2, None]]


def test_empty_result_stream_writes_no_fabricated_header(tmp_path):
    target = tmp_path / "empty.csv"
    assert read_exports._csv(iter(()), target, target) == 0
    assert target.read_bytes() == b""


def test_excel_date_and_duration_keep_value_and_number_format(tmp_path):
    target = tmp_path / "values.xlsx"
    batches = iter(
        [ReadColumnResult(("day", "duration"), ([date(2026, 1, 1)], [timedelta(hours=36)]), 1)]
    )
    assert read_exports._excel(batches, target) == 1
    workbook = load_workbook(target, read_only=True)
    try:
        sheet = workbook.active
        assert sheet["A2"].number_format == "YYYY-MM-DD"
        assert sheet["B2"].value == 1.5
        assert sheet["B2"].number_format == "0"
    finally:
        workbook.close()


def test_excel_save_failure_closes_workbook_after_writer_has_removed_its_spool(
    monkeypatch, tmp_path
):
    import openpyxl  # noqa: PLC0415 -- replace only the optional writer boundary.

    events = []
    failure = OSError("archive write failed")
    removed_spool = tmp_path / "already-removed-spool"
    sheet = SimpleNamespace(
        close=lambda: events.append("sheet closed"),
        _writer=SimpleNamespace(
            out=removed_spool,
            cleanup=lambda: pytest.fail("An already removed spool must not be cleaned again"),
        ),
    )

    def save(_path):
        raise failure

    workbook = SimpleNamespace(
        create_sheet=lambda _name: sheet,
        save=save,
        close=lambda: events.append("workbook closed"),
    )
    monkeypatch.setattr(openpyxl, "Workbook", lambda **_options: workbook)
    with pytest.raises(OSError, match="archive write failed") as caught:
        read_exports._excel(iter(()), tmp_path / "result.xlsx")
    assert caught.value is failure
    assert events == ["sheet closed", "workbook closed"]
