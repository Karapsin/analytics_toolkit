"""Bounded public-read transport, retaining the driver's ordinary value policy."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from analytics_toolkit.sql.execution.cancellation import raise_if_cancelled
from analytics_toolkit.sql.execution.retry_cleanup import cleanup_preserving_error

if TYPE_CHECKING:
    from collections.abc import Iterator

from .models import ReadColumnResult

READ_PAGE_SIZE = 10_000


def open_read_cursor(adapter: Any, connection: Any, query: str) -> Any:
    del adapter
    cursor = connection.cursor()
    try:
        cursor.execute(query)
    except BaseException as exc:
        cleanup_preserving_error(cursor.close, error=exc, phase="close_read_cursor")
        raise
    return cursor


def iter_read_columns(adapter: Any, connection: Any, query: str) -> Iterator[ReadColumnResult]:
    """Yield an empty header, then bounded column batches, including empty results."""
    cursor = adapter.open_read_cursor(connection, query)
    error: BaseException | None = None
    try:
        names = tuple(str(column[0]) for column in cursor.description or ())
        yield ReadColumnResult(names, tuple([] for _ in names), 0)
        while True:
            raise_if_cancelled()
            rows = cursor.fetchmany(READ_PAGE_SIZE)
            if not rows:
                return
            columns: tuple[list[Any], ...] = tuple([] for _ in names)
            for row in rows:
                for column, value in zip(columns, row):
                    column.append(value)
            yield ReadColumnResult(names, columns, len(rows))
    except BaseException as exc:
        error = exc
        raise
    finally:
        cleanup_preserving_error(cursor.close, error=error, phase="close_read_cursor")
