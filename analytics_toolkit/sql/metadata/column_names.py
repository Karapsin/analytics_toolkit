"""Bounded table column discovery with a fresh metadata-only fallback."""

from __future__ import annotations

from contextlib import suppress
from threading import Event, Timer

from analytics_toolkit.general.logging import _private_time_print
from analytics_toolkit.sql.backends import get_backend_adapter
from analytics_toolkit.sql.connection.config import get_connection_config
from analytics_toolkit.sql.connection.get_sql_connection import get_sql_connection
from analytics_toolkit.sql.execution.cancellation import (
    AsyncSqlCancelled,
    SqlCancellationScope,
    activate_cancellation_scope,
    cancel_scope_queries,
    current_cancellation_scope,
    raise_if_cancelled,
)
from analytics_toolkit.sql.execution.metadata_cancellation import cancellable_metadata_connection
from analytics_toolkit.sql.execution.retry_cleanup import connection_scope


@_private_time_print()
def table_column_names(db_key: str, table: str) -> tuple[str, ...]:
    """Try a bounded one-row probe, then metadata-only discovery on a fresh client."""
    raise_if_cancelled()
    config = get_connection_config(db_key)
    adapter = get_backend_adapter(config.backend)
    parent = current_cancellation_scope()
    scope = SqlCancellationScope(parent)
    expired = Event()
    probe_scope = activate_cancellation_scope(scope)
    with probe_scope, connection_scope(get_sql_connection(config.connection_key)) as connection:

        @_private_time_print()
        def cancel_probe() -> None:
            expired.set()
            scope.request_cancel()
            cancel = getattr(connection, "cancel", None)
            if callable(cancel):
                with suppress(Exception):
                    cancel()
            else:
                with suppress(Exception):
                    cancel_scope_queries(scope)

        deadline = Timer(5.0, cancel_probe)
        deadline.daemon = True
        deadline.start()
        probe_names: tuple[str, ...] | None = None
        try:
            # Driver/probe errors trigger metadata-only discovery; the
            # cancellation exception is a BaseException and remains visible.
            with suppress(Exception):
                probe_names = adapter.get_table_column_names(
                    cancellable_metadata_connection(connection),
                    table,
                    connection_key=config.connection_key,
                )
                raise_if_cancelled()
        except AsyncSqlCancelled:
            if not expired.is_set():
                raise
        else:
            if probe_names is not None:
                return probe_names
        finally:
            deadline.cancel()
    raise_if_cancelled()
    with connection_scope(get_sql_connection(config.connection_key)) as connection:
        names = tuple(
            adapter.get_table_column_types(
                cancellable_metadata_connection(connection),
                table,
                connection_key=config.connection_key,
            )
        )
        raise_if_cancelled()
        return names
