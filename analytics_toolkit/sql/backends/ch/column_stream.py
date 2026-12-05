"""Names-first public column streams for HTTP and native ClickHouse clients."""

from __future__ import annotations

import sys
from contextlib import contextmanager
from typing import TYPE_CHECKING, Any, cast

from analytics_toolkit.sql.backends.models import ReadColumnResult
from analytics_toolkit.sql.backends.read_stream import READ_PAGE_SIZE
from analytics_toolkit.sql.execution.cancellation import raise_if_cancelled
from analytics_toolkit.sql.execution.retry_cleanup import cleanup_preserving_error

if TYPE_CHECKING:
    from collections.abc import Iterator, Sequence


@contextmanager
def http_columns(client: Any, sql: str, **kwargs: Any) -> Iterator[Iterator[ReadColumnResult]]:
    context = client.query_column_block_stream(sql, **kwargs)
    blocks = context.__enter__()
    try:
        names = tuple(str(name) for name in context.source.column_names)

        def batches() -> Iterator[ReadColumnResult]:
            yield ReadColumnResult(names, tuple([] for _ in names), 0)
            for columns in blocks:
                raise_if_cancelled()
                size = len(columns[0]) if columns else 0
                for start in range(0, size, READ_PAGE_SIZE):
                    raise_if_cancelled()
                    stop = min(start + READ_PAGE_SIZE, size)
                    yield ReadColumnResult(
                        names, tuple(list(column[start:stop]) for column in columns), stop - start
                    )

        yield batches()
    finally:
        kind, error, traceback = sys.exc_info()
        cleanup_preserving_error(
            lambda: context.__exit__(kind, error, traceback),
            error=error,
            phase="close_http_read_stream",
        )


@contextmanager
def native_columns(
    client: Any, sql: str, *, settings: Any = None
) -> Iterator[Iterator[ReadColumnResult]]:
    from .native_client import _is_column_metadata  # noqa: PLC0415 -- transport initialization.

    exhausted = False
    try:
        rows = iter(
            client.execute_iter(
                sql,
                with_column_types=True,
                chunk_size=1,
                **({"settings": dict(settings)} if settings is not None else {}),
            )
        )
        header = next(rows, None)
        if not _is_column_metadata(header):
            message = "Native ClickHouse stream did not return column metadata."
            raise ValueError(message)
        names = tuple(str(name) for name, _type in cast("Sequence[tuple[str, str]]", header))

        def batches() -> Iterator[ReadColumnResult]:
            nonlocal exhausted
            yield ReadColumnResult(names, tuple([] for _ in names), 0)
            columns: tuple[list[Any], ...] = tuple([] for _ in names)
            count = 0
            for row in rows:
                raise_if_cancelled()
                if not isinstance(row, (list, tuple)) or len(row) != len(names):
                    message = "Native ClickHouse stream returned an invalid row block."
                    raise TypeError(message)
                for column, value in zip(columns, row):
                    column.append(value)
                count += 1
                if count == READ_PAGE_SIZE:
                    yield ReadColumnResult(names, columns, count)
                    columns = tuple([] for _ in names)
                    count = 0
            if count:
                yield ReadColumnResult(names, columns, count)
            exhausted = True

        yield batches()
    finally:
        if not exhausted:
            cleanup_preserving_error(
                client.disconnect_connection,
                error=sys.exc_info()[1],
                phase="close_native_read_stream",
            )


def iter_read_columns(adapter: Any, connection: Any, query: str) -> Iterator[ReadColumnResult]:
    del adapter
    with connection.query_column_stream(query) as batches:
        yield from batches
