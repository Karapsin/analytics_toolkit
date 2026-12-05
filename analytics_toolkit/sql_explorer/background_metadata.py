"""Independent background discovery with persistent namespace snapshots."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from dataclasses import fields
from datetime import datetime
from threading import Event, Lock, Thread
from time import time
from typing import TYPE_CHECKING, Any

from analytics_toolkit.general.logging import _private_time_print
from analytics_toolkit.sql.connection.config import get_connection_config
from analytics_toolkit.sql.execution.cancellation import (
    AsyncSqlCancelled,
    SqlCancellationScope,
    activate_cancellation_scope,
    cancel_scope_queries,
    raise_if_cancelled,
)

from .journal_workers import cancel_metadata
from .metadata_coverage import removed_by_parent, scope_keys
from .metadata_ledger import MetadataLedger, ScanTicket
from .metadata_listing import IncompleteMetadataError, listing_failure, listing_result
from .metadata_store import MetadataStore, SnapshotKey, Snapshots
from .metadata_usage import event_usage

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from .completion import MetadataProvider
    from .journal import QueryJournal

HISTORY_PAGE_SIZE = 100


class BackgroundMetadata:
    def __init__(  # noqa: PLR0913 -- connection, provider and persistence dependencies.
        self,
        connection_key: str,
        backend: str,
        provider: MetadataProvider,
        store: MetadataStore | None,
        *,
        default_catalog: str | None = None,
        journal: QueryJournal | None = None,
        on_error: Callable[[Exception], None],
        context: dict[str, Any] | None = None,
        on_complete: Callable[[], None] | None = None,
        identity_provider: Callable[[], str] | None = None,
    ) -> None:
        self.connection_key = connection_key
        self.journal = journal
        self.backend = backend
        self.provider = provider
        self.store = store
        self.default_catalog = default_catalog
        self.on_error = on_error
        self.on_complete = on_complete
        self.identity_provider = identity_provider
        self.on_snapshot: Callable[[], None] | None = None
        self.context = context or {"catalog": default_catalog}
        self.on_ddl: Callable[[dict[SnapshotKey, str]], None] | None = None
        self.on_objects: Callable[[list[Any]], None] | None = None
        self._lock = Lock()
        self._persistence_lock = Lock()
        self._wake = Event()
        self._stopping = False
        self._generation = 0
        self._scope = SqlCancellationScope()
        self._cancellations: list[Thread] = []
        self._snapshots: Snapshots = {}
        self.incomplete: set[SnapshotKey] = set()
        self._certified_absence: set[SnapshotKey] = set()
        self._unpersisted_incomplete: set[SnapshotKey] = set()
        self._deferred_incomplete: set[tuple[str, str | None, str | None]] = set()
        self._load_persistence()
        self.incomplete = self.ledger.incomplete()
        self._ticket: ScanTicket | None = None
        self._history_sequence = self.ledger.checkpoint()
        self._pending_scopes: set[SnapshotKey] = set()
        self._seeded = False
        self._startup_gated = False
        if self.journal is not None:
            # Old query history is evidence, not a request to rescan its objects.
            try:
                history = self.journal.store(self.connection_key)
                self._history_sequence = history.latest_completion_sequence()
            except (OSError, sqlite3.Error, ValueError) as exc:
                self.journal.warn(exc)
        self._heartbeat_stop = Event()
        self._heartbeat = Thread(target=self._renew_lease, daemon=True)
        self._thread = Thread(target=self._worker, name="sql-explorer-discovery", daemon=True)

    def _load_persistence(self) -> None:
        if self.store is not None:
            try:
                self._snapshots = self.store.load()
            except Exception as exc:  # noqa: BLE001 -- cache is optional.
                self.on_error(exc)
                self.store = None
        try:
            self.ledger = MetadataLedger(self.store)
        except Exception as exc:  # noqa: BLE001 -- cache is optional.
            self.on_error(exc)
            self.store = None
            self.ledger = MetadataLedger(None)

    def start(self, *, seed_top_level: bool = True) -> None:
        if not seed_top_level:
            # A shared coordinator can own the activation read and all subscribers.
            self._seeded = True
            self._startup_gated = True
        if self.journal:
            self.journal.subscribe(self.connection_key, self._wake.set)
        self._wake.set()
        self._heartbeat.start()
        self._thread.start()

    def finish_startup(self) -> None:
        """Allow journal-driven work after the shared activation request settles."""
        with self._lock:
            self._startup_gated = False
        self._wake.set()

    def cached(
        self, kind: str, catalog: str | None = None, schema: str | None = None
    ) -> tuple[str, ...] | None:
        catalog = (catalog or self.default_catalog or "") if kind != "catalog" else ""
        if kind == "table" and schema is None and self.backend in {"ch", "clickhouse"}:
            schema = self.context.get("database")
            if schema is None:
                return None
        with self._lock:
            if kind == "table" and schema is None:
                schema = self.context.get("schema") or ("public" if self.backend == "gp" else None)
                if schema is None:
                    return None
            return self._snapshots.get((kind, catalog, schema or ""))

    def invalidate(self) -> None:
        """Wake journal-driven discovery without discarding completed snapshots."""
        self._wake.set()

    def note_incomplete(self, kind: str, catalog: str | None, schema: str | None) -> None:
        """Make an interactive failure recoverable by a newly certified background scan."""
        with self._lock:
            keys = self._scope_keys(kind, catalog, schema)
            if keys is None:
                self._deferred_incomplete.add((kind, catalog, schema))
            else:
                self._certified_absence.difference_update(keys)
                self.incomplete.update(keys)
                self._unpersisted_incomplete.update(keys)
            try:
                if keys is not None:
                    self.ledger.request_retry(keys)
                    self._unpersisted_incomplete.difference_update(keys)
            finally:
                # A failed interactive lookup stays failed until another use.
                # It must not start an independent retry/crawl loop.
                pass

    def scope_incomplete(self, kind: str, catalog: str | None, schema: str | None) -> bool:
        with self._lock:
            keys = self._scope_keys(kind, catalog, schema)
            return (
                (kind, catalog, schema) in self._deferred_incomplete
                or keys is None
                or any(
                    key in self.incomplete
                    or (key not in self._snapshots and key not in self._certified_absence)
                    for key in keys
                )
            )

    def _scope_keys(
        self, kind: str, catalog: str | None, schema: str | None
    ) -> tuple[SnapshotKey, ...] | None:
        return scope_keys(
            kind,
            catalog,
            schema,
            backend=self.backend,
            context=self.context,
            snapshots=self._snapshots,
            default_catalog=self.default_catalog,
        )

    def _check_identity(self) -> None:
        if self.identity_provider is not None and self.identity_provider() != self.context.get(
            "identity"
        ):
            message = "Metadata connection configuration changed; refresh the connection."
            raise IncompleteMetadataError(message)

    def _notify_snapshot(self, *, was_incomplete: bool) -> None:
        with self._lock:
            if self._stopping or self._scope.cancelled:
                return
            complete = not self.incomplete
        if self.on_snapshot is not None:
            self.on_snapshot()
        if was_incomplete and complete and self.on_complete is not None:
            self.on_complete()

    def _retry_unpersisted(self) -> None:
        with self._lock:
            keys = tuple(self._unpersisted_incomplete)
            if not keys:
                return
            try:
                self.ledger.request_retry(keys)
            except (OSError, sqlite3.Error, ValueError):
                if self.store is None:
                    raise
                self.store = None
                self.ledger = MetadataLedger(None)
                self.ledger.request_retry(tuple(self.incomplete))
            self._unpersisted_incomplete.difference_update(keys)

    def stop(self) -> None:
        with self._lock:
            self._stopping = True
            self._cancel()
        self._wake.set()
        self._heartbeat_stop.set()
        if self.journal:
            self.journal.unsubscribe(self.connection_key, self._wake.set)
        if self._thread.ident is None:
            self.ledger.close()

    @property
    def is_stopped(self) -> bool:
        return (
            not self._thread.is_alive()
            and not self._heartbeat.is_alive()
            and not any(t.is_alive() for t in self._cancellations)
        )

    def _cancel(self) -> None:
        self._scope.request_cancel()
        thread = Thread(
            target=cancel_metadata,
            args=(
                self._scope,
                self.journal,
                self.connection_key,
                self.backend,
                cancel_scope_queries,
            ),
            daemon=True,
        )
        self._cancellations = [t for t in self._cancellations if t.is_alive()]
        self._cancellations.append(thread)
        thread.start()

    def _save(self, key: SnapshotKey | None = None) -> Exception | None:
        if self.store is not None:
            try:
                if key is None:
                    self.store.save(self._snapshots)
                else:
                    self.store.update(key, self._snapshots[key])
            except Exception as exc:  # noqa: BLE001 -- discovery continues without disk.
                return exc
        return None

    def _publish(
        self, key: SnapshotKey, values: tuple[str, ...], generation: int, *, persist: bool = True
    ) -> None:
        with self._persistence_lock:
            with self._lock:
                if self._stopping or generation != self._generation:
                    return
                self._snapshots[key] = values
                kind, catalog, _schema = key
                if kind == "catalog":
                    self._snapshots = {
                        k: v
                        for k, v in self._snapshots.items()
                        if k[0] == "catalog" or k[1] in values
                    }
                elif kind == "schema":
                    self._snapshots = {
                        k: v
                        for k, v in self._snapshots.items()
                        if k[0] != "table" or k[1] != catalog or k[2] in values
                    }
            error = self._save(key) if persist else None
        if error is not None:
            self.on_error(error)

    def _seed(self) -> None:
        if self._seeded:
            return
        keys: list[SnapshotKey] = (
            [("catalog", "", "")] if self.backend == "trino" else [("schema", "", "")]
        )
        self.ledger.ensure(keys)
        self.ledger.request_retry(keys)
        self._pending_scopes.update(keys)
        self._seeded = True

    @_private_time_print()
    def record_listing(
        self, kind: str, catalog: str | None, schema: str | None, names: tuple[str, ...]
    ) -> None:
        """Persist a complete interactive extraction without scheduling descendants."""
        key = (
            kind,
            "" if kind == "catalog" else catalog or self.default_catalog or "",
            schema or "",
        )
        with self._lock:
            if self._stopping:
                return
            was_incomplete = bool(self.incomplete)
        try:
            self.ledger.observed(key, names, time())
        except (OSError, sqlite3.Error, ValueError) as exc:
            if self.journal is not None:
                self.journal.warn(exc)
            self.on_error(exc)
        with self._lock:
            self._complete_scope(key, names)
        self._publish(key, names, self._generation, persist=False)
        self._notify_snapshot(was_incomplete=was_incomplete)

    def _complete_scope(self, key: SnapshotKey, names: tuple[str, ...]) -> None:
        removed = {
            item
            for item in self.incomplete | self._unpersisted_incomplete
            if removed_by_parent(item, key, names)
        }
        self._certified_absence.discard(key)
        self._certified_absence.update(removed)
        self.incomplete.difference_update(removed | {key})
        self._unpersisted_incomplete.difference_update(removed | {key})

    @_private_time_print()
    def _consume_history(self) -> None:
        try:
            self._read_history()
        except (OSError, sqlite3.Error, ValueError) as exc:
            if self.journal:
                self.journal.warn(exc)

    def _read_history(self) -> None:
        if self.journal is None:
            return
        store = self.journal.store(self.connection_key)
        while not self._stopping:
            events = store.completed_since(self._history_sequence, HISTORY_PAGE_SIZE)
            for event in events:
                with self._lock:
                    snapshots = dict(self._snapshots)
                identity = event["context"].get("metadata", {}).get("identity")
                scopes, objects = (
                    ({}, [])
                    if (
                        event["backend"] != self.backend
                        or (identity and identity != self.context.get("identity"))
                        or event["historical"]
                    )
                    else event_usage(event, snapshots, self.context, self._resolve)
                )
                used_at = datetime.fromisoformat(
                    event["finished_at"].replace("Z", "+00:00")
                ).timestamp()
                self.ledger.consume(
                    event["sequence"],
                    used_at,
                    scopes,
                    objects,
                    historical=bool(event["historical"]),
                )
                self._history_sequence = event["sequence"]
                self._pending_scopes.update(scopes)
                if objects and self.on_objects is not None:
                    self.on_objects(objects)
                if self.on_ddl and any(reason == "ddl" for reason in scopes.values()):
                    invalidations = dict(scopes)
                    for kind, catalog, schema, _name in objects:
                        if kind in {"schema", "database"}:
                            invalidations[("table", catalog, schema)] = "ddl"
                    self.on_ddl(invalidations)
            if len(events) < HISTORY_PAGE_SIZE:
                return

    def _resolve(self, name: str, context: dict[str, Any]) -> tuple[str, str] | None:
        resolver = getattr(self.provider, "resolve_reference", None)
        try:
            result: tuple[str, str] | None = (
                resolver(
                    self.connection_key,
                    name,
                    search_path=context.get("search_path"),
                    candidates=context.get("candidates"),
                )
                if resolver
                else None
            )
        except AsyncSqlCancelled:
            raise
        except Exception as exc:  # noqa: BLE001 -- unresolved names must not block discovery.
            self.on_error(exc)
            return None
        else:
            return result

    def _renew_lease(self) -> None:
        while not self._heartbeat_stop.wait(30):
            ticket = self._ticket
            if ticket:
                try:
                    self.ledger.renew(ticket, time())
                except Exception as exc:  # noqa: BLE001 -- optional storage.
                    self.on_error(exc)

    def _discover(self, generation: int) -> bool:
        with self._lock:
            if self._startup_gated:
                return False
        self._check_identity()
        self._retry_unpersisted()
        if self.store is not None:
            with self._lock:
                self._snapshots = self.store.load()
                was_incomplete = bool(self.incomplete)
                self.incomplete = self.ledger.incomplete() | self._unpersisted_incomplete
            self._notify_snapshot(was_incomplete=was_incomplete)
        for kind, catalog, schema in tuple(self._deferred_incomplete):
            if self._scope_keys(kind, catalog, schema) is not None:
                self._deferred_incomplete.discard((kind, catalog, schema))
                self.note_incomplete(kind, catalog, schema)
        self._consume_history()
        self._seed()
        ticket = self.ledger.claim(time(), keys=tuple(self._pending_scopes))
        if ticket is None:
            return False
        self._ticket = ticket
        self._pending_scopes.discard(ticket.key)
        try:
            result = self._read_listing(ticket)
            raise_if_cancelled()
            self._consume_history()
            self._finish_listing(ticket, result, generation)
        except AsyncSqlCancelled:
            self.ledger.failed(ticket, time(), cancelled=True)
            raise
        except Exception as exc:
            if self._scope.cancelled:
                self.ledger.failed(ticket, time(), cancelled=True)
                message = "Metadata discovery cancelled"
                raise AsyncSqlCancelled(message) from exc
            self.ledger.failed(ticket, time())
            with self._lock:
                self.incomplete.add(ticket.key)
            self.on_error(listing_failure(exc))
        finally:
            self._ticket = None
        return True

    def _read_listing(self, ticket: ScanTicket) -> tuple[str, ...]:
        kind, catalog, schema = ticket.key
        if kind == "catalog":
            return self.provider.list_catalogs(connection_key=self.connection_key)
        if kind == "schema":
            return self.provider.list_schemas(
                connection_key=self.connection_key, catalog=catalog or None
            )
        return self.provider.list_tables(
            connection_key=self.connection_key,
            catalog=catalog or None,
            schema=schema,
            prefix="",
        )

    def _finish_listing(self, ticket: ScanTicket, result: tuple[str, ...], generation: int) -> None:
        from .completion import normalize_completion_values  # noqa: PLC0415 -- provider protocol.

        listing = listing_result(result)
        self._check_identity()
        if not listing.complete:
            self.incomplete.add(ticket.key)
            message = "Metadata is incomplete; retaining the last complete names."
            raise IncompleteMetadataError(message)
        names = normalize_completion_values(listing)
        with self._lock:
            current = (
                not self._stopping and not self._scope.cancelled and generation == self._generation
            )
            finished = current and self.ledger.finish(ticket, names, time())
            was_incomplete = bool(self.incomplete)
            if finished:
                self._complete_scope(ticket.key, names)
        if not current:
            self.ledger.failed(ticket, time(), cancelled=True)
        elif finished:
            self._publish(ticket.key, names, generation, persist=False)
            self._notify_snapshot(was_incomplete=was_incomplete)

    def _worker(self) -> None:
        try:
            self._run_worker()
        finally:
            self._heartbeat_stop.set()
            self._heartbeat.join()
            self.ledger.close()

    def _run_worker(self) -> None:
        delay: float | None = None
        while True:
            self._wake.wait(delay)
            with self._lock:
                if self._stopping:
                    return
                self._wake.clear()
                generation = self._generation
                self._scope = SqlCancellationScope()
            try:
                with activate_cancellation_scope(self._scope), _private_time_print():
                    while not self._stopping and self._discover(generation):
                        pass
                delay = self.ledger.pending_delay(tuple(self._pending_scopes), time())
                if delay is None:
                    self._pending_scopes.clear()
            except AsyncSqlCancelled:
                continue
            except Exception as exc:  # noqa: BLE001 -- report failed catalog discovery.
                if not self._scope.cancelled:
                    self.on_error(exc)
                    if self.store and isinstance(exc, (OSError, sqlite3.Error, ValueError)):
                        self.store = None
                        self.ledger = MetadataLedger(None)


@_private_time_print()
def persistent_discovery(  # noqa: PLR0913 -- provider, cache and journal dependencies.
    directory: Path,
    connection_key: str,
    backend: str,
    provider: MetadataProvider,
    on_error: Callable[[Exception], None],
    *,
    journal: QueryJournal | None = None,
    on_complete: Callable[[], None] | None = None,
) -> BackgroundMetadata:
    """Bind snapshots to resolved configuration without writing credentials."""
    config = get_connection_config(connection_key)
    identity = _configuration_identity(config)
    return BackgroundMetadata(
        connection_key,
        backend,
        provider,
        MetadataStore(directory, "metadata-v2:" + identity),
        default_catalog=getattr(config, "catalog", None),
        on_error=on_error,
        journal=journal,
        on_complete=on_complete,
        identity_provider=lambda: _configuration_identity(get_connection_config(connection_key)),
        context={
            "identity": identity,
            "catalog": getattr(config, "catalog", None),
            "schema": getattr(config, "schema", None),
            "database": getattr(config, "database", None),
        },
    )


def _configuration_identity(config: Any) -> str:
    values = {field.name: getattr(config, field.name) for field in fields(config)}
    return hashlib.sha256(json.dumps(values, sort_keys=True, default=repr).encode()).hexdigest()
