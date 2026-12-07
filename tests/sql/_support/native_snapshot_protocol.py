"""Stateful SQL fakes expose aggregate snapshot metadata, never selected rows."""

from __future__ import annotations

import hashlib

from sqlglot import exp, parse_one


def is_snapshot_statement(statement):
    return any(
        token in statement
        for token in ("record_send(ROW(", "checksum(ROW(", "sumWithOverflow(cityHash64(")
    )


def snapshot_values(backend, rows, schema):
    encoded = repr((tuple(schema.items()), sorted(repr(row) for row in rows))).encode()
    digest = hashlib.sha256(encoded).digest()
    if backend == "trino":
        return str(len(rows)), digest[:8].hex() if rows else ""
    return (
        str(len(rows)),
        *(str(int.from_bytes(digest[index : index + 8], "big")) for index in (0, 8)),
    )


def snapshot_catalog_row(statement, tables, identity, *, backend):
    if not is_snapshot_statement(statement):
        return None
    query = parse_one(statement, read="trino" if backend == "trino" else "postgres")
    sources = [table for table in query.find_all(exp.Table) if identity(table) in tables]
    assert len(sources) == 1
    table = tables[identity(sources[0])]
    return snapshot_values(backend, table.rows, table.schema)
