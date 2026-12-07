"""Deterministic names-only workers for headless scenes, with no configuration I/O."""

from __future__ import annotations

from typing import Any

from analytics_toolkit.sql_explorer.completion import CompletionCoordinator


class VisualMetadataProvider:
    def list_catalogs(self, **_kwargs: Any) -> tuple[str, ...]:
        return ("iceberg", "warehouse")

    def list_schemas(self, **_kwargs: Any) -> tuple[str, ...]:
        return ("analytics", "public", "sandbox")

    def list_tables(self, **_kwargs: Any) -> tuple[str, ...]:
        return ("customers", "daily_orders", "orders")


class VisualCompletionCoordinator(CompletionCoordinator):
    def _columns_for_table(self, table: str) -> tuple[str, ...]:
        del table
        return ("order_id", "customer_name", "revenue")


class VisualCompletionPool:
    def __init__(self) -> None:
        self.coordinators: dict[str, CompletionCoordinator] = {}
        self.owners: dict[str, set[str]] = {}
        self.retired: list[CompletionCoordinator] = []

    def acquire(
        self, key: str, backend: str, owner: str, **_callbacks: Any
    ) -> CompletionCoordinator:
        canonical = key.casefold()
        coordinator = self.coordinators.get(canonical)
        if coordinator is None:
            coordinator = VisualCompletionCoordinator(
                key, backend, provider=VisualMetadataProvider()
            )
            coordinator._resolved_namespace = ("iceberg" if backend == "trino" else "", "analytics")  # noqa: SLF001 -- fixed fixture namespace avoids real configuration I/O.
            self.coordinators[canonical] = coordinator
            coordinator.start_bootstrap()
        self.owners.setdefault(canonical, set()).add(owner)
        coordinator.register_owner(owner)
        return coordinator

    def coordinator_for(self, key: str) -> CompletionCoordinator | None:
        return self.coordinators.get(key.casefold())

    def release(self, owner: str, key: str) -> None:
        canonical = key.casefold()
        coordinator = self.coordinators.get(canonical)
        if coordinator is not None:
            coordinator.revoke_owner(owner)
            self.owners[canonical].discard(owner)
            if not self.owners[canonical]:
                coordinator.stop()
                self.retired.append(coordinator)
                self.coordinators.pop(canonical)

    def stop(self) -> None:
        for coordinator in self.coordinators.values():
            coordinator.stop()

    @property
    def is_stopped(self) -> bool:
        return all(
            coordinator.is_stopped for coordinator in (*self.coordinators.values(), *self.retired)
        )
