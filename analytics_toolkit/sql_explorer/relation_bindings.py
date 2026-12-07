"""Physical relation bindings shared by metadata workers and pure completion ranking."""

from __future__ import annotations

import json
from contextlib import nullcontext
from time import monotonic
from typing import Any, cast

from sqlglot import exp
from sqlglot.optimizer.normalize_identifiers import normalize_identifiers

from analytics_toolkit.sql.execution.cancellation import AsyncSqlCancelled, raise_if_cancelled

from .journal_workers import warn_metadata
from .metadata_listing import IncompleteMetadataError, MetadataListing
from .quiet_sql import quiet_parse_one


def parsed_table(coordinator: Any, table: str) -> exp.Table:
    dialect = {"gp": "postgres", "ch": "clickhouse"}.get(coordinator.backend, coordinator.backend)
    parsed = cast("exp.Table", quiet_parse_one(table, read=dialect, into=exp.Table))
    if not isinstance(parsed.this, exp.Identifier):
        message = "Derived relation is not a physical metadata table."
        raise ValueError(message)  # noqa: TRY004 -- invalid SQL shape, not a Python argument type.
    if (
        not parsed.name
        or (parsed.args.get("db") is not None and not parsed.db)
        or (parsed.args.get("catalog") is not None and not parsed.catalog)
    ):
        message = "Physical metadata identifiers must not be empty."
        raise ValueError(message)
    return normalize_identifiers(parsed, dialect=dialect)


def has_resolver(coordinator: Any) -> bool:
    provider = getattr(coordinator.provider, "provider", coordinator.provider)
    return callable(getattr(provider, "resolve_reference", None))


def identity(coordinator: Any, table: str) -> tuple[str, str, str]:
    """Use explicit names or certified bindings; this function never queries metadata."""
    from .completion_history import defaults  # noqa: PLC0415 -- helper cycle.

    parsed = parsed_table(coordinator, table)
    catalog, schema = defaults(coordinator)
    if parsed.db:
        return parsed.catalog or catalog or "", parsed.db, parsed.name
    binding: tuple[str, str, str] | None = coordinator._table_bindings.get(parsed.name)  # noqa: SLF001
    if binding is not None:
        return binding
    if has_resolver(coordinator):
        message = "Unqualified relation has no certified physical binding."
        raise ValueError(message)
    # Minimal fake providers deliberately have no resolver or actual search path.
    return parsed.catalog or catalog or "", schema or "", parsed.name


def bind(coordinator: Any, table: str, generation: int) -> tuple[tuple[str, str, str], str]:
    """Resolve in the worker before accessing any column snapshot."""
    from .completion_history import resolve_namespace  # noqa: PLC0415 -- helper cycle.

    parsed = parsed_table(coordinator, table)
    if parsed.db:
        return identity(coordinator, table), table
    with coordinator._lock:  # noqa: SLF001 -- worker-owned coordinator state.
        bound = coordinator._table_bindings.get(parsed.name)  # noqa: SLF001
    real_resolver = has_resolver(coordinator)
    if bound is None:
        if real_resolver:
            namespace = coordinator.provider.resolve_reference(
                coordinator.connection_key, parsed.name
            )
            if namespace is None:
                message = "Physical metadata relation is unavailable."
                raise IncompleteMetadataError(message)
            bound = (namespace[0], namespace[1], parsed.name)
        else:
            if not resolve_namespace(coordinator, table):
                message = "Current metadata namespace is unavailable."
                raise IncompleteMetadataError(message)
            bound = identity(coordinator, table)
        raise_if_cancelled()
        with coordinator._lock:  # noqa: SLF001
            if generation == coordinator._cache_generation:  # noqa: SLF001
                coordinator._table_bindings[parsed.name] = bound  # noqa: SLF001
    if not real_resolver:
        return bound, table
    physical = exp.Table(this=exp.to_identifier(bound[2], quoted=True))
    if bound[1]:
        physical.set("db", exp.to_identifier(bound[1], quoted=True))
    if bound[0]:
        physical.set("catalog", exp.to_identifier(bound[0], quoted=True))
    dialect = {"gp": "postgres", "ch": "clickhouse"}.get(coordinator.backend, coordinator.backend)
    return bound, physical.sql(dialect=dialect)


def _cached_columns(coordinator: Any, key: str) -> tuple[str, ...] | None:
    store = getattr(coordinator.discovery, "store", None)
    with coordinator._lock:  # noqa: SLF001
        cached: tuple[str, ...] | None = coordinator._physical_columns.get(key)  # noqa: SLF001
    if cached is None and store is not None:
        try:
            cached = store.column_names(key)
            if store.columns_stale(key):
                coordinator._stale_columns.add(key)  # noqa: SLF001
        except Exception as exc:  # noqa: BLE001 -- optional local cache.
            coordinator._stale_columns.add(key)  # noqa: SLF001 -- unknown refresh state is stale.
            if coordinator.journal:
                coordinator.journal.warn(exc)
    return cached


def _read_columns(coordinator: Any, physical: str) -> tuple[str, ...]:
    from . import completion as api  # noqa: PLC0415 -- injectable facade.

    context = (
        coordinator.journal.action(
            coordinator.connection_key,
            coordinator.backend,
            "metadata",
            context={"kind": "column", "table": physical},
        )
        if coordinator.journal
        else nullcontext()
    )
    with context, api.backend_operation() as operation:
        fresh = api.table_column_names(coordinator.connection_key, physical)
        if operation.partial:
            message = "Column metadata is incomplete; retaining the last complete names."
            raise IncompleteMetadataError(message)
    return fresh


def _publish_columns(
    coordinator: Any, table: str, key: str, cached: tuple[str, ...], generation: int
) -> None:
    store = getattr(coordinator.discovery, "store", None)
    raise_if_cancelled()
    if coordinator.discovery is not None:
        coordinator.discovery._check_identity()  # noqa: SLF001 -- frozen publication identity.
    with coordinator._lock:  # noqa: SLF001
        if generation == coordinator._cache_generation:  # noqa: SLF001
            coordinator._table_columns[table] = cached  # noqa: SLF001
            coordinator._physical_columns[key] = cached  # noqa: SLF001
            coordinator._stale_columns.discard(key)  # noqa: SLF001
            coordinator._columns_cached_at[table] = monotonic()  # noqa: SLF001
            if store is not None:
                try:
                    store.save_columns(key, cached)
                except Exception as exc:  # noqa: BLE001 -- optional persistence cannot hide names.
                    if coordinator.journal:
                        warn_metadata(coordinator.journal, exc)


def columns(coordinator: Any, table: str) -> tuple[str, ...]:
    if coordinator.discovery is not None:
        coordinator.discovery._check_identity()  # noqa: SLF001 -- frozen connection identity.
    with coordinator._lock:  # noqa: SLF001
        generation = coordinator._cache_generation  # noqa: SLF001
    bound, physical = bind(coordinator, table, generation)
    with coordinator._lock:  # noqa: SLF001
        if generation != coordinator._cache_generation:  # noqa: SLF001
            message = "Metadata relation changed during binding resolution."
            raise AsyncSqlCancelled(message)
    key = json.dumps(bound)
    cached = _cached_columns(coordinator, key)
    if cached is None or key in coordinator._stale_columns:  # noqa: SLF001
        try:
            fresh = _read_columns(coordinator, physical)
        except AsyncSqlCancelled:
            raise
        except Exception as exc:  # Retain the last certified names during outages.
            if cached is None:
                raise
            if coordinator.journal:
                warn_metadata(coordinator.journal, exc)
            return MetadataListing(cached, complete=False, extracted=False)
        cached = fresh
        _publish_columns(coordinator, table, key, cached, generation)
    with coordinator._lock:  # noqa: SLF001
        if generation == coordinator._cache_generation:  # noqa: SLF001
            coordinator._table_columns[table] = cached  # noqa: SLF001
            coordinator._physical_columns[key] = cached  # noqa: SLF001
    return cached


def invalidate(coordinator: Any, objects: Any) -> None:
    """Remove bindings whose names can have changed or acquired a nearer shadow."""
    names = {name for kind, _catalog, _schema, name in objects if kind == "table"}
    namespaces = {
        (kind, catalog, schema, name)
        for kind, catalog, schema, name in objects
        if kind in {"catalog", "schema", "database"}
    }
    with coordinator._lock:  # noqa: SLF001
        removed = {
            name
            for name, (catalog, schema, _table) in coordinator._table_bindings.items()  # noqa: SLF001
            if name in names
            or any(
                (kind == "catalog" and catalog == namespace_name)
                or (
                    kind != "catalog"
                    and schema == namespace_name
                    and (not namespace_catalog or namespace_catalog == catalog)
                )
                for kind, namespace_catalog, _namespace_schema, namespace_name in namespaces
            )
        }
        for name in removed:
            coordinator._table_bindings.pop(name, None)  # noqa: SLF001
        for table in tuple(coordinator._table_columns):  # noqa: SLF001
            parsed = parsed_table(coordinator, table)
            if not parsed.db and parsed.name in removed:
                coordinator._table_columns.pop(table, None)  # noqa: SLF001
                coordinator._columns_cached_at.pop(table, None)  # noqa: SLF001
        if removed or namespaces:
            coordinator._cache = {  # noqa: SLF001 -- coordinator-owned cache.
                key: value
                for key, value in coordinator._cache.items()  # noqa: SLF001 -- owned helper.
                if key[2] != "column"
            }
            coordinator._cache_generation += 1  # noqa: SLF001
        if namespaces:
            coordinator._resolved_namespace = None  # noqa: SLF001
