"""Reproduce known source decoder carriers using metadata-only SQL views."""

from __future__ import annotations

from typing import Any

from analytics_toolkit.sql.connection.errors import InvalidSqlInputError

from .ch.native_text_read_formats import effective_source_carrier


def native_copy_source(
    adapter: Any,
    column: str,
    source_type: str,
    *,
    context: dict[str, Any] | None = None,
    source_sql: str | None = None,
) -> tuple[str, str]:
    """Return an effective native family and its original source SQL expression."""
    source = adapter.quote_identifier(column) if source_sql is None else source_sql
    if adapter.backend == "ch":
        carrier = effective_source_carrier(source, source_type, context or {})
        return (source_type, source) if carrier is None else carrier
    if adapter.backend != "gp" or context is None:
        return source_type, source
    metadata = context.get("gp_types", {}).get(source_type)
    if metadata is None:
        return source_type, source
    if metadata.get("raw_text"):
        return "TEXT", gp_raw_text_expression(source)
    resolved = metadata.get("resolved_type")
    if resolved:
        return resolved, source
    message = (
        f"Native conversion for custom Greenplum source decoder {source_type!r} "
        "cannot be proved from metadata."
    )
    raise InvalidSqlInputError(message)


def gp_raw_text_expression(column_sql: str) -> str:
    """Use the original PostgreSQL type output function, including custom types."""
    return (
        f"CASE WHEN {column_sql} IS NOT DISTINCT FROM NULL THEN NULL "
        f"ELSE pg_catalog.format('%s', {column_sql}) END"
    )
