"""Exact namespace coverage shared by persistent and interactive metadata."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .metadata_store import SnapshotKey, Snapshots


def removed_by_parent(key: SnapshotKey, parent: SnapshotKey, names: tuple[str, ...]) -> bool:
    kind, catalog, _schema = parent
    return (kind == "catalog" and key[0] != "catalog" and key[1] not in names) or (
        kind == "schema" and key[0] == "table" and key[1] == catalog and key[2] not in names
    )


def scope_keys(  # noqa: PLR0913 -- exact scope and its resolved namespace context.
    kind: str,
    catalog: str | None,
    schema: str | None,
    *,
    backend: str,
    context: dict[str, Any],
    snapshots: Snapshots,
    default_catalog: str | None,
) -> tuple[SnapshotKey, ...] | None:
    del snapshots  # Coverage belongs to the requested scope, even for a new name.
    if kind == "catalog":
        return (("catalog", "", ""),)
    catalog = catalog or default_catalog or ""
    parent = ("schema", catalog, "")
    if kind == "schema":
        return (parent,)
    if kind != "table":
        return None
    if schema is None:
        schema = (
            context.get("database") if backend in {"ch", "clickhouse"} else context.get("schema")
        )
        schema = schema or ("public" if backend == "gp" else None)
        if schema is None:
            return None
    return _table_scope_keys(catalog, schema, None)


def _table_scope_keys(
    catalog: str, schema: str | None, schemas: tuple[str, ...] | None
) -> tuple[SnapshotKey, ...] | None:
    del schemas
    if schema is not None:
        return (("table", catalog, schema),)
    return None
