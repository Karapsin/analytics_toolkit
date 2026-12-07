"""Detect later mutations to owned SQL checkpoints without reading their rows."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from analytics_toolkit.sql.connection.errors import InvalidSqlInputError
from analytics_toolkit.sql.execution.cursor_cleanup import cursor_scope
from analytics_toolkit.sql.execution.labels import apply_query_label

if TYPE_CHECKING:
    from collections.abc import Sequence

_DECIMAL = re.compile(r"-?[0-9]+\Z")
_CHECKSUM = re.compile(r"[0-9a-fA-F]{16}\Z")
_MAX_COUNT_DIGITS = 20
_GP_TEXT_OID = 25


@dataclass(frozen=True)
class NativeSnapshot:
    count: int
    fingerprint: tuple[str, ...]


def _statement(backend: str, table: str, columns: str) -> str:
    if backend == "ch":
        value = f"tuple({columns})"
        return (
            "SELECT toString(ifNull(count(), 0)), "  # noqa: S608 -- trusted stage/column identifiers.
            f"toString(ifNull(sumWithOverflow(cityHash64({value})), 0)), "
            f"toString(ifNull(sumWithOverflow(sipHash64({value})), 0)) FROM {table}"
        )
    if backend == "trino":
        return (
            f"SELECT CAST(count(*) AS varchar), "  # noqa: S608 -- quoted stage and column identifiers.
            f"coalesce(to_hex(checksum(ROW({columns}))), '') FROM {table}"
        )
    # PostgreSQL's record binary output includes the leaf type OIDs and frames
    # each value, including NULLs. Text rendering would conflate distinct
    # values under some DateStyle, timezone and floating-point settings.
    digest = f"pg_catalog.md5(pg_catalog.encode(pg_catalog.record_send(ROW({columns})), 'hex'))"
    totals = ", ".join(
        "COALESCE(pg_catalog.sum(CAST(CAST(CAST("
        f"'x' || pg_catalog.substr(atk_digest, {offset}, 16) AS bit(64)) AS bigint) "
        "AS numeric)), 0)::text"
        for offset in (1, 17)
    )
    return (
        "SELECT pg_catalog.count(*)::text, "  # noqa: S608 -- trusted stage/column identifiers.
        f"{totals} FROM (SELECT {digest} AS atk_digest FROM {table}) AS atk_snapshot"
    )


def _text(value: Any) -> str:
    if isinstance(value, (bytes, bytearray)):
        return bytes(value).decode("ascii")
    if isinstance(value, str):
        return value
    raise TypeError


def _receipt(backend: str, row: Sequence[Any] | None) -> NativeSnapshot:
    message = "Cannot verify the content of the native checkpoint."
    expected = 2 if backend == "trino" else 3
    if row is None or len(row) != expected:
        raise InvalidSqlInputError(message)
    try:
        raw_count = _text(row[0])
        fingerprint = tuple(_text(value) for value in row[1:])
    except (TypeError, UnicodeError) as exc:
        raise InvalidSqlInputError(message) from exc
    if len(raw_count) > _MAX_COUNT_DIGITS or not raw_count.isascii() or not raw_count.isdecimal():
        raise InvalidSqlInputError(message)
    count = int(raw_count)
    if backend == "trino":
        valid = fingerprint == ("",) if count == 0 else bool(_CHECKSUM.fullmatch(fingerprint[0]))
    else:
        valid = all(_DECIMAL.fullmatch(value) for value in fingerprint)
    if not valid:
        raise InvalidSqlInputError(message)
    return NativeSnapshot(count, fingerprint)


def capture_native_snapshot(
    adapter: Any,
    connection: Any,
    table: str,
    column_names: Sequence[str],
    query_label: str | None = None,
) -> NativeSnapshot:
    """Read one aggregate receipt for the database-owned typed row multiset."""
    backend = adapter.backend
    columns = adapter.column_list_sql(column_names)
    query = apply_query_label(_statement(backend, table, columns), query_label)
    if backend == "ch":
        from .ch.native_metadata import native_metadata_rows  # noqa: PLC0415 -- backend cycle.

        rows = native_metadata_rows(connection, query, text_columns=())
        row = rows[0] if len(rows) == 1 else None
    else:
        with cursor_scope(connection) as cursor:
            if backend == "gp":
                _require_standard_gp_text(connection, cursor)
            cursor.execute(query)
            row = cursor.fetchone()
    return _receipt(backend, row)


def _require_standard_gp_text(connection: Any, cursor: Any) -> None:
    from .gp.native_source_decoders import (  # noqa: PLC0415 -- selected backend decoder.
        source_decoder_is_standard,
    )

    if not source_decoder_is_standard(connection, cursor, _GP_TEXT_OID):
        message = "Cannot verify native checkpoint content with a custom Greenplum TEXT decoder."
        raise InvalidSqlInputError(message)
