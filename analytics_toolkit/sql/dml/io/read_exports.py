"""Atomic file-only reads with bounded CSV and write-only Excel writers."""

from __future__ import annotations

import csv
import json
import math
import os
import sys
import tempfile
from contextlib import ExitStack
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pandas as pd
from numpy import datetime64, timedelta64
from pandas.api.types import is_bool, is_float, is_integer, is_scalar

from analytics_toolkit.sql.backends import get_backend_adapter
from analytics_toolkit.sql.connection.errors import InvalidSqlInputError
from analytics_toolkit.sql.core.exact_values import is_native_float_nan
from analytics_toolkit.sql.execution.cancellation import raise_if_cancelled
from analytics_toolkit.sql.execution.query_timing import run_timed_query
from analytics_toolkit.sql.execution.retry_cleanup import cleanup_preserving_error

from .read_results import read_batches_scope, validate_read_batch

if TYPE_CHECKING:
    from collections.abc import Iterator
    from typing import Literal

    from analytics_toolkit.sql.backends.models import ReadColumnResult

    from .models import ReadSqlOptions

EXCEL_MAX_ROWS = 1_048_576
EXCEL_MAX_COLUMNS = 16_384
_MAX_FLOAT_AS_INTEGER = int(sys.float_info.max)
_BEYOND_UINT64 = 2**64


@dataclass(frozen=True)
class ExportedRows:
    count: int


class _ExcelWorksheetLimitError(ValueError):
    analytics_toolkit_sql_retry_safe = False


def validate_export_path(value: str, *, excel: bool) -> None:
    if "://" in str(value):
        message = "export_only requires a local file destination."
        raise InvalidSqlInputError(message)
    if excel and Path(value).suffix.casefold() not in {".xlsx", ".xlsm"}:
        message = "export_only Excel output requires .xlsx or .xlsm."
        raise InvalidSqlInputError(message)
    target = Path(value)
    if not target.parent.is_dir():
        message = "export_only destination parent must be an existing directory."
        raise InvalidSqlInputError(message)
    if target.is_dir():
        message = "export_only destination must be a file, not a directory."
        raise InvalidSqlInputError(message)


def validate_export_query(query: str, *, dialect: str) -> None:
    from analytics_toolkit.sql.backends.pure_queries import (  # noqa: PLC0415 -- shared named-cursor eligibility.
        is_pure_result_query,
    )

    if not is_pure_result_query(query, dialect=dialect):
        message = "export_only requires a SELECT/VALUES query without data-changing clauses."
        raise InvalidSqlInputError(message)


def export_read(options: ReadSqlOptions, connection: Any) -> ExportedRows:
    if options.print_queries:
        from .read_sql import _maybe_print_query  # noqa: PLC0415 -- injectable public read seam.

        _maybe_print_query(options.sql, print_queries=True)
    return run_timed_query(
        options.backend,
        lambda: _export_attempt(options, connection),
        action_name="SQL export",
        phase="read",
    )


def _export_attempt(options: ReadSqlOptions, connection: Any) -> ExportedRows:
    target = Path(options.to_csv or options.to_excel or "")
    temp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            prefix=".atk-export-", dir=target.parent, delete=False
        ) as temporary:
            temp_path = Path(temporary.name)
        batches = get_backend_adapter(options.backend).iter_read_columns(connection, options.sql)
        with read_batches_scope(batches):
            count = (
                _csv(batches, temp_path, target)
                if options.to_csv is not None
                else _excel(batches, temp_path)
            )
        raise_if_cancelled()
        temp_path.replace(target)
        temp_path = None
        return ExportedRows(count)
    finally:
        if temp_path is not None:
            cleanup_preserving_error(
                lambda: temp_path.unlink(missing_ok=True),
                error=sys.exc_info()[1],
                phase="remove_export_temporary_file",
            )


def _csv(batches: Iterator[ReadColumnResult], path: Path, target: Path) -> int:
    from pandas.io.common import (  # noqa: PLC0415 -- pandas file format policy.
        get_handle,
        infer_compression,
    )

    compression = infer_compression(str(target), "infer")
    if str(target).endswith((".tar", ".tar.gz", ".tar.bz2", ".tar.xz")):
        compression = "tar"
    if compression == "zip":
        from io import TextIOWrapper  # noqa: PLC0415 -- streamed archive writer.
        from zipfile import ZIP_DEFLATED, ZipFile  # noqa: PLC0415

        with ExitStack() as stack:
            archive = stack.enter_context(ZipFile(path, "w", compression=ZIP_DEFLATED))
            member = stack.enter_context(archive.open(target.stem, "w", force_zip64=True))
            text = stack.enter_context(TextIOWrapper(member, encoding="utf-8", newline=""))
            return _csv_batches(batches, text)
    if compression == "tar":
        return _tar_csv(batches, path, target)
    with get_handle(path, "w", encoding="utf-8", compression=compression) as handles:
        return _csv_batches(batches, handles.handle)


@dataclass
class _CsvColumn:
    """Summarize whole-column formatting without retaining any row values."""

    kinds: set[str] = field(default_factory=set)
    timestamp_digits: int = -1
    nullable: bool = False
    nan: bool = False
    integer_min: int = 0
    integer_max: int = 0
    floatable_integer: bool = True
    numeric_kind: str | None = None

    def collect(self, value: Any) -> str | list[str]:
        if is_scalar(value) and pd.isna(value):
            if isinstance(value, Decimal) or is_native_float_nan(value):
                self.kinds.add("object")
            elif is_float(value):
                self.nan = True
            else:
                self.nullable = True
            return ""
        if isinstance(value, datetime64) or (isinstance(value, datetime) and value.tzinfo is None):
            return self._collect_timestamp(value)
        if is_bool(value):
            self.kinds.add("bool")
        elif is_integer(value) and not isinstance(value, timedelta64):
            self.kinds.add("integer")
            integer = int(value)
            self.integer_min = min(self.integer_min, max(integer, -_BEYOND_UINT64))
            self.integer_max = max(self.integer_max, min(integer, _BEYOND_UINT64))
            self.floatable_integer &= abs(integer) <= _MAX_FLOAT_AS_INTEGER
        elif is_float(value):
            self.kinds.add("float")
            raw = str(value)
            widened = str(float(value))
            return raw if raw == widened else [raw, widened]
        elif isinstance(value, (timedelta, timedelta64)):
            self.kinds.add("timedelta")
            raw = str(value)
            try:
                formatted = str(pd.Timedelta(value))
            except (OverflowError, ValueError):
                self.kinds.add("object")
                return raw
            return raw if raw == formatted else [raw, formatted]
        else:
            self.kinds.add("object")
        return str(value)

    def _collect_timestamp(self, value: Any) -> str | list[str]:
        raw = str(value)
        try:
            timestamp = pd.Timestamp(value)
            # pandas' default CSV timestamp inference relies on ns bounds.
            _nanoseconds = timestamp.value
        except (OverflowError, ValueError):
            self.kinds.add("object")
            return raw
        self.kinds.add("timestamp")
        fraction = timestamp.microsecond * 1000 + timestamp.nanosecond
        if fraction:
            digits = 9 if fraction % 1000 else 6 if fraction % 1000000 else 3
        else:
            digits = 0 if (timestamp.hour or timestamp.minute or timestamp.second) else -1
        self.timestamp_digits = max(self.timestamp_digits, digits)
        formatted = str(timestamp)
        return raw if raw == formatted else [raw, formatted]

    def finalize(self) -> None:
        if self.kinds == {"float"} or (
            self.kinds == {"integer", "float"} and self.floatable_integer
        ):
            self.numeric_kind = "f"
        elif "bool" in self.kinds and self.kinds <= {"bool", "integer", "float"}:
            if len(self.kinds) == 1:
                return
            # Pandas' mixed bool/numeric inference is version dependent. Use
            # fixed-size representatives of the observed types and bounds.
            sample: list[Any] = [True]
            if "integer" in self.kinds:
                sample.extend([self.integer_min, self.integer_max])
            if "float" in self.kinds:
                sample.append(0.5)
            if self.nan:
                sample.append(float("nan"))
            if self.nullable:
                sample.append(None)
            self.numeric_kind = pd.array(sample).dtype.kind

    def render(self, cell: str | list[str]) -> str:
        raw = cell if isinstance(cell, str) else cell[0]
        if not raw:
            return raw
        if self.kinds == {"timestamp"}:
            return self._render_timestamp(raw if isinstance(cell, str) else cell[1])
        if self.numeric_kind == "f":
            return (
                str(float({"True": "1", "False": "0"}.get(raw, raw)))
                if isinstance(cell, str)
                else cell[1]
            )
        if self.numeric_kind in {"i", "u"}:
            return {"True": "1", "False": "0"}.get(raw, raw)
        if self.kinds == {"timedelta"} and isinstance(cell, list):
            return cell[1]
        return raw

    def _render_timestamp(self, value: str) -> str:
        if self.timestamp_digits < 0:
            return value[:10]
        seconds, _dot, fraction = value.partition(".")
        if self.timestamp_digits:
            fraction = fraction.ljust(9, "0")[: self.timestamp_digits]
            return f"{seconds}.{fraction}"
        return seconds


def _csv_batches(batches: Iterator[ReadColumnResult], handle: Any) -> int:
    # Future pages determine timestamp precision and numeric representation.
    # Spool formatted strings, not driver objects, then write one row at a time.
    with tempfile.TemporaryFile(mode="w+t", encoding="utf-8", newline="") as spool:
        count, names, columns = _collect_csv_spool(batches, spool)
        if names is not None:
            for column in columns:
                column.finalize()
            writer = csv.writer(handle, lineterminator=os.linesep)
            writer.writerow(names)
            spool.seek(0)
            for line in spool:
                raise_if_cancelled()
                writer.writerow(
                    column.render(cell) for column, cell in zip(columns, json.loads(line))
                )
        return count


def _collect_csv_spool(
    batches: Iterator[ReadColumnResult], spool: Any
) -> tuple[int, tuple[str, ...] | None, list[_CsvColumn]]:
    count = 0
    names: tuple[str, ...] | None = None
    columns: list[_CsvColumn] = []
    for batch in batches:
        raise_if_cancelled()
        validate_read_batch(batch)
        if names is None:
            names = batch.column_names
            columns = [_CsvColumn() for _ in names]
        elif names != batch.column_names:
            message = "Column metadata changed while exporting SQL results."
            raise ValueError(message)
        rows = zip(*batch.columns) if columns else (() for _ in range(batch.row_count))
        for row in rows:
            spool.write(json.dumps([column.collect(value) for column, value in zip(columns, row)]))
            spool.write("\n")
        count += batch.row_count
    return count, names, columns


def _tar_csv(batches: Iterator[ReadColumnResult], path: Path, target: Path) -> int:
    from io import TextIOWrapper  # noqa: PLC0415 -- streamed archive spool.
    from tarfile import TarInfo  # noqa: PLC0415
    from tarfile import open as open_tar  # noqa: PLC0415

    modes: dict[str, Literal["w:", "w:gz", "w:bz2", "w:xz"]] = {
        ".gz": "w:gz",
        ".bz2": "w:bz2",
        ".xz": "w:xz",
    }
    mode = modes.get(target.suffix, "w:")
    name = target.name
    if mode != "w:":
        name = target.stem
    name = name[:-4] if name.endswith(".tar") else name
    # Tar headers require the uncompressed size; spool to disk rather than BytesIO.
    with tempfile.TemporaryFile(mode="w+b") as spool:
        text = TextIOWrapper(spool, encoding="utf-8", newline="")
        try:
            count = _csv_batches(batches, text)
            text.flush()
        finally:
            text.detach()
        info = TarInfo(name)
        info.size = spool.tell()
        spool.seek(0)
        with open_tar(path, mode=mode) as archive:
            archive.addfile(info, spool)
        return count


def _excel(batches: Iterator[ReadColumnResult], path: Path) -> int:
    from openpyxl import Workbook  # noqa: PLC0415 -- writer dependency used only for Excel.
    from openpyxl.cell import WriteOnlyCell  # noqa: PLC0415

    workbook = Workbook(write_only=True)
    sheet = workbook.create_sheet("Sheet1")
    count = 0
    names: tuple[str, ...] | None = None
    saved = False
    try:
        for batch in batches:
            raise_if_cancelled()
            validate_read_batch(batch)
            if names is None:
                names = batch.column_names
                if len(names) > EXCEL_MAX_COLUMNS:
                    message = "Excel export exceeds the worksheet column limit."
                    raise _ExcelWorksheetLimitError(message)
                sheet.append(list(names))
            elif names != batch.column_names:
                message = "Column metadata changed while exporting SQL results."
                raise ValueError(message)
            if count + batch.row_count >= EXCEL_MAX_ROWS:
                message = "Excel export exceeds the worksheet row limit (including header)."
                raise _ExcelWorksheetLimitError(message)
            for row in zip(*batch.columns):
                sheet.append(_excel_row(sheet, row, WriteOnlyCell))
            count += batch.row_count
        workbook.save(path)
        saved = True
        return count
    finally:
        error = sys.exc_info()[1]
        if not saved:
            cleanup_preserving_error(sheet.close, error=error, phase="close_excel_sheet")
            writer = getattr(sheet, "_writer", None)
            if writer is not None and Path(writer.out).exists():
                cleanup_preserving_error(writer.cleanup, error=error, phase="remove_excel_spool")
        cleanup_preserving_error(workbook.close, error=error, phase="close_excel_workbook")


def _excel_row(sheet: Any, row: tuple[Any, ...], cell_type: Any) -> list[Any]:
    cells = []
    for raw_value in row:
        value = _excel_value(raw_value)
        cell = cell_type(sheet, value=value)
        if isinstance(value, datetime):
            cell.number_format = "YYYY-MM-DD HH:MM:SS"
        elif isinstance(value, date):
            cell.number_format = "YYYY-MM-DD"
        elif isinstance(raw_value, timedelta):
            cell.number_format = "0"
        cells.append(cell)
    return cells


def _excel_value(value: Any) -> Any:
    if is_scalar(value) and pd.isna(value):
        return ""
    if is_float(value):
        return ("inf" if value > 0 else "-inf") if math.isinf(value) else float(value)
    if is_bool(value) or is_integer(value):
        return bool(value) if is_bool(value) else int(value)
    if getattr(value, "tzinfo", None) is not None:
        message = "Excel does not support datetimes with timezones."
        raise ValueError(message)
    if isinstance(value, (datetime, date)):
        return value
    if isinstance(value, timedelta):
        return value.total_seconds() / 86400
    return value if isinstance(value, str) else str(value)
