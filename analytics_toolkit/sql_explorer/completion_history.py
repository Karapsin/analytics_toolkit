"""Names-only acceptance history, independent of query execution history."""

from __future__ import annotations

import hashlib
import json
from functools import lru_cache
from typing import TYPE_CHECKING, Any, cast

import sqlglot
from sqlglot import exp
from sqlglot.optimizer.normalize_identifiers import normalize_identifiers
from sqlglot.optimizer.scope import traverse_scope

from analytics_toolkit.general.logging import _private_time_print

from . import relation_bindings
from .quiet_sql import quiet_parse_one

if TYPE_CHECKING:
    from collections.abc import Mapping


@_private_time_print()
def defaults(coordinator: Any) -> tuple[str | None, str | None]:
    resolved: tuple[str | None, str | None] | None = getattr(
        coordinator, "_resolved_namespace", None
    )
    if resolved is not None:
        return resolved
    context = getattr(coordinator.discovery, "context", {}) or {}
    if not context:
        try:
            from .completion import get_connection_config  # noqa: PLC0415 -- facade seam.

            config = get_connection_config(coordinator.connection_key)
            context = {key: getattr(config, key, None) for key in ("catalog", "schema", "database")}
        except Exception:  # noqa: BLE001 -- optional metadata has no effect on user SQL.
            context = {}
    schema = (
        context.get("database")
        if coordinator.backend in {"ch", "clickhouse"}
        else context.get("schema")
    )
    return context.get("catalog"), schema or ("public" if coordinator.backend == "gp" else None)


def requires_default_resolution(coordinator: Any) -> bool:
    if getattr(coordinator, "_namespace_invalidated", False):
        return relation_bindings.has_resolver(coordinator)
    if getattr(coordinator, "_resolved_namespace", None) is not None:
        return False
    context = getattr(coordinator.discovery, "context", {}) or {}
    provider = getattr(coordinator.provider, "provider", coordinator.provider)
    return (
        getattr(provider, "resolve_reference", None) is not None
        and not context.get("schema")
        and (coordinator.backend == "gp" or defaults(coordinator)[1] is None)
    )


def resolve_namespace(coordinator: Any, table: str | None = None) -> bool:
    """Resolve an unknown session default only in a worker that needs it."""
    dialect = {"gp": "postgres", "ch": "clickhouse"}.get(coordinator.backend, coordinator.backend)
    if (
        table is not None
        and cast("exp.Table", quiet_parse_one(table, read=dialect, into=exp.Table)).db
    ):
        return True
    if getattr(coordinator, "_resolved_namespace", None) is not None:
        return True
    namespace = defaults(coordinator)
    if not requires_default_resolution(coordinator):
        coordinator._resolved_namespace = namespace  # noqa: SLF001 -- worker-owned context.
        return namespace[1] is not None
    resolved = coordinator.provider.resolve_reference(coordinator.connection_key, "")
    if resolved is None:
        return False
    coordinator._resolved_namespace = resolved  # noqa: SLF001
    coordinator._namespace_invalidated = False  # noqa: SLF001 -- immutable configured context.
    return True


def table_identity(coordinator: Any, table: str) -> tuple[str, str, str]:
    return relation_bindings.identity(coordinator, table)


def _name(value: str, backend: str) -> str:
    dialect = {"gp": "postgres", "ch": "clickhouse"}.get(backend, backend)
    try:
        parsed = quiet_parse_one(value, read=dialect)
        return parsed.name if isinstance(parsed, (exp.Column, exp.Identifier)) else value
    except sqlglot.errors.SqlglotError:
        return value.strip('"`')


@lru_cache(maxsize=32)
def _column_sources(context: str, dialect: str) -> tuple[tuple[str, str | None], ...]:
    root = normalize_identifiers(quiet_parse_one(context, read=dialect), dialect=dialect)
    target = next(
        (
            scope
            for scope in traverse_scope(root)
            if any(column.name == "__explorer_cursor_column__" for column in scope.columns)
        ),
        None,
    )
    if target is None:
        message = "Completion statement has no cursor scope."
        raise ValueError(message)
    sources: list[tuple[str, str | None]] = []
    for alias, (_node, source) in target.selected_sources.items():
        if isinstance(source, exp.Table) and isinstance(source.this, exp.Identifier):
            bare = source.copy()
            bare.set("alias", None)
            sources.append((alias, bare.sql(dialect=dialect)))
        else:
            sources.append((alias, None))
    return tuple(sources)


def _column_identity(
    coordinator: Any, request: Any, raw: str, name: str
) -> tuple[str, str, str] | None:
    dialect = {"gp": "postgres", "ch": "clickhouse"}.get(request.backend, request.backend)
    try:
        column = quiet_parse_one(raw, read=dialect)
        tables = _column_sources(request.context, dialect)
        qualifier = column.table if isinstance(column, exp.Column) else ""
        if not qualifier:
            expression = normalize_identifiers(
                quiet_parse_one(request.context, read=dialect), dialect=dialect
            )
            marker = next(
                (
                    item
                    for item in expression.find_all(exp.Column)
                    if item.name == "__explorer_cursor_column__"
                ),
                None,
            )
            qualifier = marker.table if marker is not None else ""
        matches = [sql for alias, sql in tables if not qualifier or alias == qualifier]
        if not matches or any(sql is None for sql in matches):
            return None
        physical_matches = [sql for sql in matches if sql is not None]
        if not qualifier and len(physical_matches) > 1:
            owners = [
                sql
                for sql in physical_matches
                if name in coordinator._table_columns.get(sql, ())  # noqa: SLF001 -- worker cache.
            ]
            if len(owners) == 1:
                physical_matches = owners
        if len(physical_matches) == 1:
            return table_identity(coordinator, physical_matches[0])
        catalog, schema = defaults(coordinator)
        return (
            request.catalog or catalog or "",
            request.schema or schema or "",
            json.dumps(sorted(table_identity(coordinator, sql) for sql in physical_matches)),
        )
    except (AttributeError, TypeError, ValueError, sqlglot.errors.SqlglotError):
        return None


def object_key(  # noqa: PLR0913 -- optional candidate provenance accompanies request context.
    coordinator: Any,
    request: Any,
    suggestion: str,
    *,
    namespace: bool,
    candidate_kind: str | None = None,
    candidate_name: str | None = None,
) -> str:
    catalog, schema = defaults(coordinator)
    catalog, schema = request.catalog or catalog or "", request.schema or schema or ""
    kind, table = request.kind, ""
    namespace = (
        candidate_kind in {"catalog", "schema"}
        if candidate_kind
        else namespace or (request.schema is None and suggestion.endswith("."))
    )
    raw = (
        candidate_name
        if candidate_name is not None
        else (suggestion[:-1] if namespace and suggestion.endswith(".") else suggestion)
    )
    name = candidate_name if candidate_name is not None else _name(raw, request.backend)
    if kind in {"keyword", "catalog"}:
        catalog, schema = "", ""
    elif kind == "schema":
        schema = ""
    if kind != "column" and not raw.startswith(('"', "`")):
        name = raw
    if namespace:
        kind = candidate_kind or (
            "catalog" if request.backend == "trino" and request.catalog is None else "schema"
        )
        if kind == "catalog":
            catalog, schema = "", ""
        else:
            schema = ""
    elif candidate_kind == "local_table":
        kind, catalog, schema = "local_table", "", ""
        table = "local:" + hashlib.sha256(request.context.encode()).hexdigest()
    elif kind == "column":
        physical = _column_identity(coordinator, request, raw, name)
        if physical is None:
            kind, catalog, schema = "local_column", "", ""
            table = "local:" + hashlib.sha256(request.context.encode()).hexdigest()
        else:
            catalog, schema, table = physical
    return json.dumps((kind, catalog, schema, table, name), ensure_ascii=False)


@_private_time_print()
def rank(
    coordinator: Any,
    request: Any,
    values: Any,
    *,
    namespace: bool = False,
    candidate_details: Mapping[str, tuple[str, str]] | None = None,
) -> tuple[str, ...]:
    details = candidate_details or {}
    candidates = [
        (
            value,
            object_key(
                coordinator,
                request,
                value,
                namespace=namespace,
                candidate_kind=details[value][0] if value in details else None,
                candidate_name=details[value][1] if value in details else None,
            ),
        )
        for value in values
    ]
    if not candidates:
        return ()
    keys = tuple(dict.fromkeys(key for _value, key in candidates))
    counts = {key: coordinator._acceptance_counts.get(key, 0) for key in keys}  # noqa: SLF001
    store = getattr(coordinator.discovery, "store", None)
    if store is not None:
        try:
            persisted = store.acceptance_counts(keys)
            counts = {key: count + persisted.get(key, 0) for key, count in counts.items()}
        except Exception as exc:  # noqa: BLE001 -- optional local persistence.
            if coordinator.journal:
                coordinator.journal.warn(exc)
    return tuple(
        value
        for value, _key in sorted(
            candidates, key=lambda item: (-counts.get(item[1], 0), item[0].casefold(), item[0])
        )
    )


@_private_time_print()
def accept(  # noqa: PLR0913 -- optional candidate provenance accompanies request context.
    coordinator: Any,
    request: Any,
    suggestion: str,
    *,
    namespace: bool = False,
    candidate_kind: str | None = None,
    candidate_name: str | None = None,
) -> None:
    key = object_key(
        coordinator,
        request,
        suggestion,
        namespace=namespace,
        candidate_kind=candidate_kind,
        candidate_name=candidate_name,
    )
    store = getattr(coordinator.discovery, "store", None)
    if store is not None:
        try:
            store.accept_completion(key)
        except Exception as exc:  # noqa: BLE001 -- optional local persistence.
            if coordinator.journal:
                coordinator.journal.warn(exc)
        else:
            return
    coordinator._acceptance_counts[key] = coordinator._acceptance_counts.get(key, 0) + 1  # noqa: SLF001


def invalidate_column_objects(coordinator: Any, objects: Any) -> None:
    """Refresh only used tables, retaining their last certified persistent names."""
    relation_bindings.invalidate(coordinator, objects)
    affected = {
        (catalog, schema, name) for kind, catalog, schema, name in objects if kind == "table"
    }
    if not affected:
        return
    with coordinator._lock:  # noqa: SLF001 -- coordinator-owned helper.
        coordinator._stale_columns.update(json.dumps(item) for item in affected)  # noqa: SLF001
        coordinator._cache = {  # noqa: SLF001 -- coordinator-owned cache.
            key: value
            for key, value in coordinator._cache.items()  # noqa: SLF001 -- owned helper.
            if key[2] != "column"
        }
        coordinator._cache_generation += 1  # noqa: SLF001
    store = getattr(coordinator.discovery, "store", None)
    if store is not None:
        try:
            store.mark_columns_stale(tuple(json.dumps(item) for item in affected))
        except Exception as exc:  # noqa: BLE001 -- preserve in-memory invalidation.
            if coordinator.journal:
                coordinator.journal.warn(exc)


def refresh_used_columns(coordinator: Any, objects: Any) -> None:
    """Successful user SQL refreshes previously discovered columns for its objects."""
    invalidate_column_objects(coordinator, objects)
    store = getattr(coordinator.discovery, "store", None)
    dialect = {"gp": "postgres", "ch": "clickhouse"}.get(coordinator.backend, coordinator.backend)
    for kind, catalog, schema, name in objects:
        if kind != "table":
            continue
        key = json.dumps((catalog, schema, name))
        known = key in coordinator._physical_columns  # noqa: SLF001 -- certified names.
        if not known and store is not None:
            known = store.column_names(key) is not None
        if not known:
            continue
        table = exp.Table(this=exp.to_identifier(name, quoted=True))
        if schema:
            table.set("db", exp.to_identifier(schema, quoted=True))
        if catalog:
            table.set("catalog", exp.to_identifier(catalog, quoted=True))
        coordinator._columns_for_table(table.sql(dialect=dialect))  # noqa: SLF001 -- worker path.


def remove_columns(coordinator: Any, objects: Any) -> None:
    """Only explicit successful DROP supplies negative proof for physical columns."""
    invalidate_column_objects(coordinator, objects)
    keys = tuple(json.dumps((c, s, n)) for kind, c, s, n in objects if kind == "table")
    with coordinator._lock:  # noqa: SLF001 -- owned helper.
        for key in keys:
            coordinator._physical_columns.pop(key, None)  # noqa: SLF001
    store = getattr(coordinator.discovery, "store", None)
    if store is not None and keys:
        store.forget_columns(keys)
