"""Stream SELECTs whose row output command execution intentionally discards."""

from __future__ import annotations

from typing import Any

from analytics_toolkit.sql.backends.pure_queries import is_pure_result_query
from analytics_toolkit.sql.execution.retry_cleanup import cleanup_preserving_error


def execute_setup(adapter: Any, connection: Any, statement: str) -> None:
    execute_discarded(adapter, connection, statement)


def execute_discarded(adapter: Any, connection: Any, statement: str) -> Any:
    """Retain native mutation acknowledgements; streamed row counts are not writes."""
    if not is_pure_result_query(statement, "clickhouse"):
        return connection.command(statement)
    batches = adapter.iter_read_columns(connection, statement)
    error: BaseException | None = None
    try:
        for _batch in batches:
            pass
    except BaseException as exc:
        error = exc
        raise
    finally:
        close = getattr(batches, "close", None)
        if callable(close):
            cleanup_preserving_error(close, error=error, phase="close_setup_read_stream")
    # Column streams expose result rows, not a write acknowledgement. Do not
    # invent a known zero or reuse a preceding command's progress counters.
    return None
