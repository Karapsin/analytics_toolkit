"""Bounded table column discovery with a fresh metadata-only fallback."""

from __future__ import annotations

from analytics_toolkit.general.logging import _private_time_print
from analytics_toolkit.sql.backends import get_backend_adapter
from analytics_toolkit.sql.connection.config import get_connection_config
from analytics_toolkit.sql.connection.get_sql_connection import get_sql_connection
from analytics_toolkit.sql.core.identifiers import TableIdentifier
from analytics_toolkit.sql.execution.backend_options import (
    _independent_operations,
    backend_operation,
)
from analytics_toolkit.sql.execution.cancellation import (
    SqlCancellationScope,
    current_cancellation_scope,
    raise_if_cancelled,
)
from analytics_toolkit.sql.execution.metadata_cancellation import cancellable_metadata_connection
from analytics_toolkit.sql.execution.retry_cleanup import connection_scope

from .column_probe import ColumnProbe

_PROBE_TIMEOUT_SECONDS = 5.0


@_private_time_print()
def table_column_names(db_key: str, table: str) -> tuple[str, ...]:
    """Try a bounded one-row probe, then metadata-only discovery on a fresh client."""
    raise_if_cancelled()
    config = get_connection_config(db_key)
    adapter = get_backend_adapter(config.backend)
    table = TableIdentifier.parse(table, config.backend).render(config.backend)
    parent = current_cancellation_scope()
    scope = SqlCancellationScope(parent)
    scope.register_alias(config.connection_key)
    connect = get_sql_connection

    def read_probe(connection: object) -> tuple[str, ...]:
        # An abandoned driver's late status must not change the fallback result.
        with _independent_operations(None), backend_operation() as operation:
            names: tuple[str, ...] = adapter.get_table_column_names(
                cancellable_metadata_connection(connection),
                table,
                connection_key=config.connection_key,
            )
            if operation.partial:
                message = "Column probe returned incomplete metadata."
                raise ValueError(message)
            return names

    probe = ColumnProbe(
        scope,
        lambda: connect(config.connection_key),
        read_probe,
    )
    probe_names = probe.wait(_PROBE_TIMEOUT_SECONDS)
    if probe_names is not None:
        return probe_names
    raise_if_cancelled()
    fallback = getattr(adapter, "get_table_column_names_metadata", adapter.get_table_column_types)
    with connection_scope(get_sql_connection(config.connection_key)) as connection:
        names = tuple(
            fallback(
                cancellable_metadata_connection(connection),
                table,
                connection_key=config.connection_key,
            )
        )
        raise_if_cancelled()
        return names
