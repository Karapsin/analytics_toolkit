"""Reproduce known source decoder carriers using metadata-only SQL views."""

from __future__ import annotations

from typing import Any

from analytics_toolkit.sql.connection.errors import InvalidSqlInputError

from .ch.native_text_read_formats import effective_source_carrier
from .native_copy_types import copy_type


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
    source_type = copy_type(adapter.backend, source_type)
    if adapter.backend == "ch":
        carrier = effective_source_carrier(source, source_type, context or {})
        return (source_type, source) if carrier is None else carrier
    if adapter.backend == "trino" and not (context or {}).get("_native_raw_replay"):
        from .type_resolution import parse_native_type  # noqa: PLC0415

        family = parse_native_type(source_type).base.name
        if family in {"real", "double", "double precision"}:
            decoded = f"CAST(CAST({source} AS VARCHAR) AS DOUBLE)" if family == "real" else source
            return source_type, f"CASE WHEN is_nan({source}) THEN NULL ELSE {decoded} END"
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
    # The strict size function detects a null datum without a type equality
    # operator or the field-wise IS NULL semantics of composite values.
    return (
        f"CASE WHEN pg_catalog.pg_column_size({column_sql}) IS NULL THEN NULL "
        f"ELSE pg_catalog.format('%s', {column_sql}) END"
    )
