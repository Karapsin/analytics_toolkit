"""Atomic file-only reads with bounded CSV and write-only Excel writers."""

from __future__ import annotations

import math
import sys
import tempfile
from contextlib import ExitStack
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pandas as pd

from analytics_toolkit.sql.backends import get_backend_adapter
from analytics_toolkit.sql.connection.errors import InvalidSqlInputError
from analytics_toolkit.sql.execution.cancellation import raise_if_cancelled
from analytics_toolkit.sql.execution.query_timing import run_timed_query
from analytics_toolkit.sql.execution.retry_cleanup import cleanup_preserving_error

from .dataframes import dataframe_from_column_result
from .read_results import read_batches_scope

if TYPE_CHECKING:
    from collections.abc import Iterator
    from typing import Literal

    from analytics_toolkit.sql.backends.models import ReadColumnResult

    from .models import ReadSqlOptions

EXCEL_MAX_ROWS = 1_048_576
EXCEL_MAX_COLUMNS = 16_384


@dataclass(frozen=True)
class ExportedRows:
    count: int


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
            prefix=f".{target.name}.", suffix=target.suffix, dir=target.parent, delete=False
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
            temp_path.unlink(missing_ok=True)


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


def _csv_batches(batches: Iterator[ReadColumnResult], handle: Any) -> int:
    count = 0
    header = True
    names: tuple[str, ...] | None = None
    for batch in batches:
        raise_if_cancelled()
        if names is None:
            names = batch.column_names
        elif names != batch.column_names:
            message = "Column metadata changed while exporting SQL results."
            raise ValueError(message)
        dataframe_from_column_result(batch).to_csv(handle, index=False, header=header)
        header = False
        count += batch.row_count
    return count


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
            if names is None:
                names = batch.column_names
                if len(names) > EXCEL_MAX_COLUMNS:
                    message = "Excel export exceeds the worksheet column limit."
                    raise ValueError(message)
                sheet.append(list(names))
            elif names != batch.column_names:
                message = "Column metadata changed while exporting SQL results."
                raise ValueError(message)
            if count + batch.row_count >= EXCEL_MAX_ROWS:
                message = "Excel export exceeds the worksheet row limit (including header)."
                raise ValueError(message)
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
    from pandas.api.types import is_bool, is_float, is_integer, is_scalar  # noqa: PLC0415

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
