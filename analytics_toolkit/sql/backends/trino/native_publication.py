"""Bind native Iceberg publication retries to the created table's metadata lineage."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from analytics_toolkit.sql.core.identifiers import TableIdentifier
from analytics_toolkit.sql.ddl.creation_resources import CreatedResourceChangedError
from analytics_toolkit.sql.execution.cancellation import raise_if_cancelled
from analytics_toolkit.sql.execution.cursor_cleanup import cursor_scope

_SCHEMA_TABLE_PARTS = 2
_QUALIFIED_PARTS = 3


@dataclass(frozen=True)
class PublicationGeneration:
    metadata_table: str
    initial_file: str


def _metadata_table(connection: Any, table: str) -> str:
    identity = TableIdentifier.parse(table, "trino")
    parts = list(identity.parts)
    if len(parts) == 1:
        schema = getattr(connection, "schema", None) or getattr(connection, "_schema", None)
        if not isinstance(schema, str) or not schema:
            raise ValueError
        parts.insert(0, schema)
    if len(parts) == _SCHEMA_TABLE_PARTS:
        catalog = getattr(connection, "catalog", None) or getattr(connection, "_catalog", None)
        if not isinstance(catalog, str) or not catalog:
            raise ValueError
        parts.insert(0, catalog)
    if len(parts) != _QUALIFIED_PARTS:
        raise ValueError
    parts[-1] += "$metadata_log_entries"
    return TableIdentifier(tuple(parts), (True,) * _QUALIFIED_PARTS).render_quoted("trino")


def capture_publication_generation(connection: Any, table: str) -> PublicationGeneration | None:
    """Unavailable connector proof does not affect an ordinary successful write."""
    raise_if_cancelled()
    try:
        metadata = _metadata_table(connection, table)
        with cursor_scope(connection) as cursor:
            cursor.execute(
                f'SELECT "file" FROM {metadata} ORDER BY "timestamp" DESC, "file" DESC LIMIT 1'  # noqa: S608 -- structurally quoted metadata identifier.
            )
            row = cursor.fetchone()
        if row is None or len(row) != 1 or not isinstance(row[0], str) or not row[0]:
            return None
        return PublicationGeneration(metadata, row[0])
    except Exception:  # noqa: BLE001 -- optional connector capability; retries still fail closed.
        raise_if_cancelled()
        return None


def require_publication_generation(connection: Any, receipt: PublicationGeneration | None) -> None:
    raise_if_cancelled()
    message = (
        "Retaining Trino publication target: "
        "its original Iceberg metadata lineage cannot be verified."
    )
    if receipt is None:
        raise CreatedResourceChangedError(message)
    try:
        with cursor_scope(connection) as cursor:
            cursor.execute(
                f'SELECT "file" FROM {receipt.metadata_table} WHERE "file" = ? LIMIT 1',  # noqa: S608 -- quoted metadata identifier, parameterized file token.
                [receipt.initial_file],
            )
            row = cursor.fetchone()
    except Exception as error:
        raise_if_cancelled()
        raise CreatedResourceChangedError(message) from error
    if row is None or len(row) != 1 or row[0] != receipt.initial_file:
        raise CreatedResourceChangedError(message)
