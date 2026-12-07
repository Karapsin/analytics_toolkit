"""Names-first public column streams for HTTP and native ClickHouse clients."""

from __future__ import annotations

import json
import sys
from contextlib import contextmanager
from typing import TYPE_CHECKING, Any, cast

from analytics_toolkit.sql.backends.models import ReadColumnResult
from analytics_toolkit.sql.backends.pure_queries import is_pure_result_query
from analytics_toolkit.sql.backends.read_stream import READ_PAGE_SIZE
from analytics_toolkit.sql.backends.source_schema import strip_query_semicolon
from analytics_toolkit.sql.execution.cancellation import raise_if_cancelled
from analytics_toolkit.sql.execution.retry_cleanup import cleanup_preserving_error

from .read_scope import unlimited_read_requested

if TYPE_CHECKING:
    from collections.abc import Iterator, Sequence

_END = object()


@contextmanager
def http_columns(client: Any, sql: str, **kwargs: Any) -> Iterator[Iterator[ReadColumnResult]]:
    limit = getattr(client, "query_limit", None)
    if unlimited_read_requested() and limit:
        client.query_limit = 0
    try:
        context = client.query_column_block_stream(sql, **kwargs)
    finally:
        if unlimited_read_requested() and limit:
            client.query_limit = limit
    blocks = iter(context.__enter__())
    try:
        names = tuple(str(name) for name in context.source.column_names)
        if not names:
            names = _empty_result_names(client, sql, kwargs)

        def batches() -> Iterator[ReadColumnResult]:
            yield ReadColumnResult(names, tuple([] for _ in names), 0)
            while True:
                raise_if_cancelled()
                columns = next(blocks, _END)
                raise_if_cancelled()
                if columns is _END:
                    return
                batch_columns = cast("Sequence[Sequence[Any]]", columns)
                size = len(batch_columns[0]) if batch_columns else 0
                for start in range(0, size, READ_PAGE_SIZE):
                    raise_if_cancelled()
                    stop = min(start + READ_PAGE_SIZE, size)
                    yield ReadColumnResult(
                        names,
                        tuple(list(column[start:stop]) for column in batch_columns),
                        stop - start,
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
        raise_if_cancelled()
        rows = iter(
            client.execute_iter(
                sql,
                with_column_types=True,
                chunk_size=1,
                **({"settings": dict(settings)} if settings is not None else {}),
            )
        )
        header = next(rows, None)
        raise_if_cancelled()
        if not _is_column_metadata(header):
            message = "Native ClickHouse stream did not return column metadata."
            raise ValueError(message)
        names = tuple(str(name) for name, _type in cast("Sequence[tuple[str, str]]", header))

        def batches() -> Iterator[ReadColumnResult]:
            nonlocal exhausted
            yield ReadColumnResult(names, tuple([] for _ in names), 0)
            columns: tuple[list[Any], ...] = tuple([] for _ in names)
            count = 0
            while True:
                raise_if_cancelled()
                row = next(rows, _END)
                raise_if_cancelled()
                if row is _END:
                    break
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


def requires_eager_read(_adapter: Any, query: str) -> bool:
    return not is_pure_result_query(query, "clickhouse")


def _empty_result_names(client: Any, sql: str, options: dict[str, Any]) -> tuple[str, ...]:
    query = "SELECT * FROM (\n" + strip_query_semicolon(sql) + "\n) AS atk_empty_result LIMIT 0"  # noqa: S608 -- validated result query with zero-row wrapper.
    settings = options.get("settings")
    payload = client.raw_query(query, fmt="JSON", **({"settings": settings} if settings else {}))
    names = tuple(str(column["name"]) for column in json.loads(payload)["meta"])
    if not names:
        message = "ClickHouse empty result did not return column metadata."
        raise ValueError(message)
    return names
