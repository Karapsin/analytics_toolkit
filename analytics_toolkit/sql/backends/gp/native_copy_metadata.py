"""Resolve SQL declarations from DBAPI source OIDs without reading source values."""

from __future__ import annotations

from typing import Any

from analytics_toolkit.sql.backends.execution_outcome import close_cursor
from analytics_toolkit.sql.backends.native_copy_source import gp_raw_text_expression
from analytics_toolkit.sql.connection.errors import InvalidSqlInputError

from .native_source_decoders import capture_source_decoders


def source_checkpoint_declarations(
    connection: Any,
    source_types: dict[str, str],
    *,
    context: dict[str, Any] | None = None,
) -> dict[str, str]:
    source_types = {
        name: "TEXT" if _raw_text(source, context) or source == "705" else source
        for name, source in source_types.items()
    }
    declarations = {}
    if any(source.isdecimal() for source in source_types.values()):
        capture_source_decoders(connection, ("TEXT",))
    for source in set(source_types.values()):
        if not source.isdecimal():
            continue
        cursor = connection.cursor()
        try:
            cursor.execute("SELECT pg_catalog.format_type(%s, NULL)", (int(source),))
            row = cursor.fetchone()
        finally:
            close_cursor(cursor, backend="gp")
        if row is None or len(row) != 1 or not isinstance(row[0], str) or row[0] == "-":
            message = (
                "Cannot resolve a native checkpoint SQL declaration from source type metadata."
            )
            raise InvalidSqlInputError(message)
        declarations[source] = row[0]
    return {name: declarations.get(source, source) for name, source in source_types.items()}


def source_checkpoint_query(
    adapter: Any,
    query: str,
    source_types: dict[str, str],
    *,
    context: dict[str, Any] | None = None,
) -> str:
    """Freeze the driver's raw text carrier for types that cannot be stored natively."""
    if not any(_raw_text(source, context) for source in source_types.values()):
        return query

    projections = []
    for name, source in source_types.items():
        column = adapter.quote_identifier(name)
        expression = gp_raw_text_expression(column) if _raw_text(source, context) else column
        projections.append(f"{expression} AS {column}")
    return f"SELECT {', '.join(projections)} FROM ({query}) AS native_source"  # noqa: S608 -- caller SQL plus quoted metadata identifiers.


def _raw_text(source: str, context: dict[str, Any] | None) -> bool:
    return bool(context and context.get("gp_types", {}).get(source, {}).get("raw_text"))
