"""Serialize extraction and publication with the journal-driven metadata worker."""

# ruff: noqa: SLF001 -- this module owns the coordinator worker implementation.
from __future__ import annotations

from contextlib import nullcontext
from dataclasses import replace
from typing import TYPE_CHECKING

import sqlglot

from analytics_toolkit.general.logging import _private_time_print
from analytics_toolkit.sql.execution.cancellation import (
    AsyncSqlCancelled,
    activate_cancellation_scope,
    raise_if_cancelled,
)

from .completion_history import _column_sources, table_identity
from .metadata_listing import MetadataListing, listing_result

if TYPE_CHECKING:
    from .completion import CompletionCoordinator, _CompletionTask


def execute_task(coordinator: CompletionCoordinator, task: _CompletionTask) -> None:
    discovery = coordinator.discovery
    catalog, schema = coordinator._default_namespace()
    request = task.request
    scope_catalog = "" if request.kind == "catalog" else request.catalog or catalog or ""
    scope_schema = request.schema or schema or "" if request.kind in {"table", "column"} else ""
    serialization = (
        discovery.extraction_lock(
            request.kind,
            scope_catalog,
            scope_schema,
        )
        if discovery is not None
        else nullcontext()
    )
    publication = discovery.operation_lock if discovery is not None else nullcontext()
    while not task.cancellation.cancelled and not coordinator._stopping:
        with serialization, activate_cancellation_scope(task.cancellation), _private_time_print():
            with coordinator._lock:
                generation = coordinator._cache_generation
            try:
                with publication:
                    if discovery is not None:
                        discovery._check_identity()
                        discovery._consume_history()
                        revision = discovery.ledger.checkpoint()
                        task.observed_sequence = revision
                    with coordinator._lock:
                        generation = coordinator._cache_generation
                raise_if_cancelled()
                listing, values = _read_result(coordinator, task)
                with publication:
                    if discovery is not None:
                        discovery._check_identity()
                        discovery._consume_history()
                        changed_history = discovery.ledger.checkpoint() != revision
                        scopes = _request_scopes(coordinator, task, scope_catalog, scope_schema)
                        if any(
                            value > revision for value in discovery.ledger.scope_revisions(scopes)
                        ):
                            task.refresh = True
                            continue
                        if changed_history:
                            with coordinator._lock:
                                generation = coordinator._cache_generation
                    with coordinator._lock:
                        if generation != coordinator._cache_generation:
                            task.refresh = True
                            continue
                    _publish_listing(coordinator, task, listing, values, generation)
            except AsyncSqlCancelled:
                return
            except Exception as exc:  # noqa: BLE001 -- metadata is isolated from the editor.
                with coordinator._lock:
                    generation = coordinator._cache_generation
                coordinator._publish_error(task, generation, exc)
                return
            else:
                return


def _request_scopes(
    coordinator: CompletionCoordinator, task: _CompletionTask, catalog: str, schema: str
) -> list[tuple[str, str, str]]:
    request = task.request
    scopes: list[tuple[str, str, str]] = [(request.kind, catalog, schema), ("schema", catalog, "")]
    if request.backend == "trino":
        scopes.append(("catalog", "", ""))
    if request.kind == "column":
        dialect = {"gp": "postgres", "ch": "clickhouse"}.get(request.backend, request.backend)
        try:
            for _alias, source in _column_sources(request.context, dialect):
                if source is not None:
                    c, s, _name = table_identity(coordinator, source)
                    scopes.append(("table", c, s))
                    scopes.append(("schema", c, ""))
        except (ValueError, TypeError, sqlglot.errors.SqlglotError):
            pass
    return scopes


def _cache_or_read(coordinator: CompletionCoordinator, task: _CompletionTask) -> tuple[str, ...]:
    request = task.request
    saved = (
        None
        if task.refresh
        else coordinator.cached(replace(request, prefix="") if request.kind == "table" else request)
    )
    return (
        MetadataListing(saved, extracted=False) if saved is not None else coordinator._run(request)
    )


def _read_result(
    coordinator: CompletionCoordinator, task: _CompletionTask
) -> tuple[MetadataListing, tuple[str, ...]]:
    from .completion import normalize_completion_values  # noqa: PLC0415 -- facade seam.

    raw = _cache_or_read(coordinator, task)
    raise_if_cancelled()
    values = (
        tuple(sorted(set(raw), key=str.casefold))
        if task.request.kind == "column"
        else normalize_completion_values(raw)
    )
    return listing_result(raw), values


def _publish_listing(
    coordinator: CompletionCoordinator,
    task: _CompletionTask,
    listing: MetadataListing,
    values: tuple[str, ...],
    generation: int,
) -> None:
    if not listing.complete:
        if not listing.extracted:
            coordinator._store_result(task.request, values, generation=generation)
        coordinator._publish_partial(task, generation)
    else:
        task.extracted = listing.extracted
        coordinator._publish_result(task, values, generation)


def persist_result(
    coordinator: CompletionCoordinator, task: _CompletionTask, values: tuple[str, ...]
) -> tuple[str, ...]:
    discovery, request = coordinator.discovery, task.request
    if (
        not task.extracted
        or discovery is None
        or request.kind not in {"catalog", "schema", "table"}
    ):
        return values
    catalog, schema = coordinator._default_namespace()
    accepted = discovery.record_listing(
        request.kind,
        request.catalog or catalog,
        request.schema or (schema if request.kind == "table" else None),
        values,
        expected_sequence=task.observed_sequence,
    )
    if accepted is not False:
        return values
    fresh = (
        discovery.cached(
            request.kind,
            request.catalog or catalog,
            request.schema or (schema if request.kind == "table" else None),
        )
        or ()
    )
    coordinator._store_result(request, fresh)
    return fresh
