"""Memory-only cache reads performed while the coordinator registration lock is held."""

# ruff: noqa: SLF001 -- shared coordinator state, with its caller owning the lock.

from __future__ import annotations

import json
from typing import TYPE_CHECKING

import sqlglot

from . import completion_history
from .identifier_completion import column_completion_matches

if TYPE_CHECKING:
    from .completion import CompletionCoordinator, CompletionRequest, _CompletionTask
    from .metadata_store import Snapshots


def inactive_message(coordinator: CompletionCoordinator) -> str:
    return (
        "Metadata coordinator is stopped; reacquire the connection."
        if coordinator._stopping
        else "Metadata owner released; reacquire the connection."
    )


def invalidate_namespace_bindings_locked(
    coordinator: CompletionCoordinator, scopes: set[tuple[str, str, str]]
) -> None:
    coordinator._table_bindings = {
        name: bound
        for name, bound in coordinator._table_bindings.items()
        if not any(
            (kind == "catalog" and bool(catalog) and bound[0] == catalog)
            or (
                kind == "schema"
                and bool(schema)
                and bound[1] == schema
                and (not catalog or bound[0] == catalog)
            )
            for kind, catalog, schema in scopes
        )
    }


def pending_locked(
    coordinator: CompletionCoordinator, request: CompletionRequest
) -> _CompletionTask | None:
    existing = coordinator._tasks_by_scope.get(request.cache_key)
    if existing is not None and not existing.accepting_subscribers:
        existing = None
    if existing is None and request.kind == "table":
        existing = next(
            (
                task
                for task in coordinator._tasks_by_scope.values()
                if task.request.metadata_scope == request.metadata_scope
                and task.accepting_subscribers
                and not task.cancellation.cancelled
            ),
            None,
        )
    return existing


def remember_incomplete_locked(
    coordinator: CompletionCoordinator, request: CompletionRequest
) -> None:
    coordinator._incomplete_scopes.add(request.metadata_scope)
    coordinator._incomplete_requests[request.metadata_scope] = request
    columns = [
        key
        for key, previous in coordinator._incomplete_requests.items()
        if previous.kind == "column"
    ]
    for key in columns[:-64]:
        coordinator._incomplete_requests.pop(key, None)
        coordinator._incomplete_scopes.discard(key)


def cached_locked(
    coordinator: CompletionCoordinator,
    request: CompletionRequest,
    *,
    allow_stale: bool = False,
) -> tuple[str, ...] | None:
    """Never acquire discovery locks or execute backend operations here."""
    if (
        request.kind == "table"
        and request.schema is None
        and completion_history.requires_default_resolution(coordinator)
    ):
        return None
    entry = coordinator._cache.get(request.cache_key)
    if entry is None and request.kind == "table":
        entry = next(
            (
                value
                for key, value in coordinator._cache.items()
                if key[:-1] == request.metadata_scope
                and request.prefix.casefold().startswith(str(key[-1]))
            ),
            None,
        )
    if entry is None:
        return None
    if request.kind == "column":
        if not allow_stale and _projection_stale_locked(coordinator, request):
            return None
        return tuple(
            value
            for value in entry.values
            if column_completion_matches(value, request.prefix, request.backend)
        )
    return tuple(
        value for value in entry.values if value.casefold().startswith(request.prefix.casefold())
    )


def previous_values(
    coordinator: CompletionCoordinator, request: CompletionRequest
) -> tuple[str, ...] | None:
    if request.kind == "column":
        with coordinator._lock:
            return cached_locked(coordinator, request, allow_stale=True)
    return coordinator.cached(request)


def _projection_stale_locked(
    coordinator: CompletionCoordinator, request: CompletionRequest
) -> bool:
    dialect = {"gp": "postgres", "ch": "clickhouse"}.get(request.backend, request.backend)
    try:
        return any(
            json.dumps(completion_history.table_identity(coordinator, source))
            in coordinator._stale_columns
            for _alias, source in completion_history._column_sources(request.context, dialect)
            if source is not None
        )
    except (ValueError, TypeError, sqlglot.errors.SqlglotError):
        return bool(coordinator._stale_columns)


def prune_locked(coordinator: CompletionCoordinator, snapshots: Snapshots) -> None:
    """Apply authoritative parent removals to every interactive spelling/cache."""
    catalogs = snapshots.get(("catalog", "", ""))

    def retained(catalog: str, schema: str) -> bool:
        schemas = snapshots.get(("schema", catalog, ""))
        return (catalogs is None or catalog in catalogs) and (
            not schema or schemas is None or schema in schemas
        )

    coordinator._cache = {
        key: value
        for key, value in coordinator._cache.items()
        if key[2] == "catalog" or retained(str(key[3] or ""), str(key[5] or ""))
    }
    coordinator._schemas = {
        catalog: values
        for catalog, values in coordinator._schemas.items()
        if catalogs is None or (catalog or "") in catalogs
    }
    for raw, bound in tuple(coordinator._table_bindings.items()):
        if not retained(bound[0], bound[1]):
            coordinator._table_bindings.pop(raw, None)
    for key in tuple(coordinator._physical_columns):
        catalog, schema, _table = json.loads(key)
        if not retained(catalog, schema):
            coordinator._physical_columns.pop(key, None)
