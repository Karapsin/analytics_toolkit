"""Memory-only cache reads performed while the coordinator registration lock is held."""

# ruff: noqa: SLF001 -- shared coordinator state, with its caller owning the lock.

from __future__ import annotations

from typing import TYPE_CHECKING

from . import completion_history
from .identifier_completion import column_completion_matches

if TYPE_CHECKING:
    from .completion import CompletionCoordinator, CompletionRequest, _CompletionTask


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
                and request.prefix.casefold().startswith(task.request.prefix.casefold())
                and not task.cancellation.cancelled
            ),
            None,
        )
    return existing


def cached_locked(
    coordinator: CompletionCoordinator, request: CompletionRequest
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
        return tuple(
            value
            for value in entry.values
            if column_completion_matches(value, request.prefix, request.backend)
        )
    return tuple(
        value for value in entry.values if value.casefold().startswith(request.prefix.casefold())
    )
