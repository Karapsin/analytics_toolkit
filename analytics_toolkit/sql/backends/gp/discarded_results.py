"""Consume plain discarded result statements without eager driver buffers."""

from __future__ import annotations

from typing import Any

from analytics_toolkit.sql.backends.pure_queries import is_pure_result_query
from analytics_toolkit.sql.execution.retry_cleanup import cleanup_preserving_error

from .source_stream import open_source_cursor


def execute_and_discard(connection: Any, cursor: Any, statement: str) -> int | None:
    """Keep command batches and mutations on their established submission path."""
    if not is_pure_result_query(statement, "postgres"):
        cursor.execute(statement)
        return None
    stream = open_source_cursor(connection, statement, exact=False, discard_values=True)
    error: BaseException | None = None
    total = 0
    try:
        while rows := stream.fetchmany(10_000):
            total += len(rows)
    except BaseException as exc:
        error = exc
        raise
    finally:
        cleanup_preserving_error(stream.close, error=error, phase="close_discarded_result")
    return total
