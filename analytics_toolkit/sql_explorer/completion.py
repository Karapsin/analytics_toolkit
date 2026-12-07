"""SQL keyword and serialized backend-metadata completion."""

from __future__ import annotations

import re
from collections import deque
from contextlib import suppress
from dataclasses import dataclass, field, replace
from threading import Event, Lock, Thread
from time import monotonic
from typing import TYPE_CHECKING, Final, Literal, Protocol, cast
from uuid import uuid4

from analytics_toolkit import sql
from analytics_toolkit.sql.backends.utils import sql_literal
from analytics_toolkit.sql.connection.config import get_connection_config
from analytics_toolkit.sql.execution.backend_options import backend_operation
from analytics_toolkit.sql.execution.cancellation import (
    SqlCancellationScope,
    cancel_scope_queries,
)
from analytics_toolkit.sql.execution.plans import SqlOperationResult
from analytics_toolkit.sql.metadata.column_names import table_column_names

from . import completion_cache, completion_history, relation_bindings
from .background_metadata import BackgroundMetadata, persistent_discovery
from .column_completion import projection_suggestions
from .completion_context import parse_completion_context
from .completion_execution import execute_task
from .completion_pool import CompletionCoordinatorPool, _CoordinatorPoolEntry
from .identifier_completion import column_completion_matches
from .journal_workers import JournalMetadataProvider, cancel_metadata
from .metadata_context import journal_context
from .metadata_listing import (
    IncompleteMetadataError,
    MetadataListing,
    listing_failure,
)
from .metadata_providers import (
    ClickHouseCompletionProvider,
    GreenplumCompletionProvider,
    TrinoCompletionProvider,
    provider_for_backend,
)
from .metadata_usage import column_in_scopes

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Mapping, Sequence

    import pandas as pd

    from .journal import QueryJournal

CompletionKind = Literal["keyword", "table", "catalog", "schema", "column"]


class _StoppedCoordinatorError(RuntimeError):
    """A stopped owner cannot accept another background bootstrap request."""


KEYWORDS: Final[tuple[str, ...]] = (
    "select",
    "from",
    "where",
    "group by",
    "order by",
    "having",
    "join",
    "left join",
    "right join",
    "inner join",
    "limit",
    "insert into",
    "update",
    "delete from",
    "create table",
)
MIN_TABLE_PREFIX_LENGTH: Final[int] = 0
METADATA_CACHE_SECONDS: Final[int] = 60
_COLUMN_KEYWORDS: Final = frozenset(" ".join(KEYWORDS).split()) | {
    "distinct",
    "all",
    "as",
    "and",
    "or",
    "not",
    "null",
    "true",
    "false",
    "case",
    "when",
    "then",
    "else",
    "end",
    "on",
    "over",
    "with",
    "union",
}
_CATALOG_SCHEMA_TABLE_PARTS: Final[int] = 3
_SCHEMA_TABLE_PARTS: Final[int] = 2


class MetadataProvider(Protocol):
    def list_tables(
        self,
        *,
        connection_key: str,
        prefix: str,
        schema: str | None = None,
        catalog: str | None = None,
    ) -> tuple[str, ...]: ...

    def list_catalogs(self, *, connection_key: str) -> tuple[str, ...]: ...

    def list_schemas(
        self,
        *,
        connection_key: str,
        catalog: str | None = None,
    ) -> tuple[str, ...]: ...


@dataclass(frozen=True)
class CompletionRequest:
    connection_key: str
    backend: str
    kind: CompletionKind
    prefix: str
    schema: str | None = None
    catalog: str | None = None
    database: str | None = None
    context: str = ""

    @property
    def scope(
        self,
    ) -> tuple[object, ...]:
        """Cache scope; the typed prefix is intentionally filtered locally."""
        return (
            self.connection_key,
            self.backend,
            self.kind,
            self.catalog,
            self.database,
            self.schema,
            self.context,
        )

    @property
    def metadata_scope(self) -> tuple[object, ...]:
        return self.scope[:-1] if self.kind in {"table", "catalog", "schema"} else self.scope

    @property
    def cache_key(self) -> tuple[object, ...]:
        return (*self.metadata_scope, self.prefix.casefold() if self.kind == "table" else "")

    @property
    def identity(
        self,
    ) -> tuple[object, ...]:
        return (*self.scope, self.prefix.casefold())


@dataclass(frozen=True)
class CompletionContext:
    request: CompletionRequest
    replacement_start: int
    replacement_end: int
    raw_prefix: str
    normalized_prefix: str
    namespace: bool = False
    local_relations: tuple[str, ...] = ()
    rendered_relations: bool = False

    @property
    def table_context(self) -> bool:
        return self.request.kind == "table"


@dataclass(frozen=True)
class CompletionResult:
    request: CompletionRequest
    request_id: int
    suggestions: tuple[str, ...]


@dataclass(frozen=True)
class CompletionCacheEntry:
    kind: CompletionKind
    values: tuple[str, ...]
    created_at: float = field(default_factory=monotonic)


@dataclass(frozen=True)
class _CompletionSubscriber:
    request: CompletionRequest
    owner_id: str | None
    request_id: int
    on_success: Callable[[CompletionResult], None]
    on_error: Callable[[CompletionResult, Exception], None]


@dataclass
class _CompletionTask:
    request: CompletionRequest
    request_id: int
    subscribers: list[_CompletionSubscriber]
    bootstrap: bool = False
    cancellation: SqlCancellationScope = field(default_factory=SqlCancellationScope)
    accepting_subscribers: bool = True
    refresh: bool = False
    extracted: bool = True
    observed_sequence: int | None = None


def normalize_identifier_prefix(prefix: str) -> str:
    return prefix.strip().strip("\"'")


def normalize_completion_values(values: Iterable[object]) -> tuple[str, ...]:
    seen: set[str] = set()
    normalized: list[str] = []
    for value in values:
        candidate = str(value)
        identity = candidate
        if not candidate or identity in seen:
            continue
        seen.add(identity)
        normalized.append(candidate)
    return tuple(sorted(normalized, key=lambda name: (name.casefold(), name)))


def filter_suggestions(values: Sequence[str], prefix: str) -> tuple[str, ...]:
    normalized = prefix.casefold()
    return tuple(value for value in values if value.casefold().startswith(normalized))


def schema_completion_values(values: Sequence[str] | None) -> tuple[str, ...] | None:
    """Hide generated schemas in suggestions while retaining complete metadata."""
    if values is None:
        return None
    return tuple(
        value
        for value in values
        if re.fullmatch(r"[0-9a-f]{16,}__[0-9a-f]{16,}__.+", value, re.IGNORECASE | re.DOTALL)
        is None
    )


def keyword_suggestions(prefix: str) -> tuple[str, ...]:
    return filter_suggestions(KEYWORDS, prefix)


def _metadata_frame(connection_key: str, query: str) -> pd.DataFrame:
    from analytics_toolkit.sql.backends.ch.read_scope import unlimited_read_scope  # noqa: PLC0415

    with unlimited_read_scope():
        result = sql.read(
            connection_key,
            query,
            retry_cnt=1,
            timeout_increment=0,
            query_label=f"sql_explorer metadata={uuid4().hex}",
            return_metadata=True,
        )
    if isinstance(result, SqlOperationResult):
        frame = cast("pd.DataFrame", result.data)
        frame.attrs["sql_explorer_metadata"] = result.metadata
        return frame
    return result


def _first_column_values(frame: pd.DataFrame) -> tuple[str, ...]:
    metadata = frame.attrs.get("sql_explorer_metadata")
    names = () if frame.empty else normalize_completion_values(frame.iloc[:, 0].tolist())
    return MetadataListing(
        names,
        complete=getattr(metadata, "data_complete", None) is not False,
        cluster_status=getattr(metadata, "ch_cluster_status", None) or (),
    )


def _table_condition(prefix: str) -> str:
    return f"lower(table_name) LIKE lower({sql_literal(prefix + '%')})"


@dataclass
class CompletionCoordinator:
    """One-worker FIFO metadata queue with context-scoped local filtering."""

    connection_key: str
    backend: str
    provider: MetadataProvider | None = None
    journal: QueryJournal | None = None
    discovery: BackgroundMetadata | None = None
    _queue: deque[_CompletionTask] = field(default_factory=deque, init=False)
    _queued_scopes: set[tuple[object, ...]] = field(default_factory=set, init=False)
    _cache: dict[tuple[object, ...], CompletionCacheEntry] = field(
        default_factory=dict,
        init=False,
    )
    _incomplete_scopes: set[tuple[object, ...]] = field(default_factory=set, init=False)
    _incomplete_requests: dict[tuple[object, ...], CompletionRequest] = field(
        default_factory=dict, init=False
    )
    _catalogs: tuple[str, ...] | None = field(default=None, init=False)
    _table_columns: dict[str, tuple[str, ...]] = field(default_factory=dict, init=False)
    _physical_columns: dict[str, tuple[str, ...]] = field(default_factory=dict, init=False)
    _table_bindings: dict[str, tuple[str, str, str]] = field(default_factory=dict, init=False)
    _cache_generation: int = field(default=0, init=False)
    _columns_cached_at: dict[str, float] = field(default_factory=dict, init=False)
    _schemas: dict[str | None, tuple[str, ...]] = field(default_factory=dict, init=False)
    _acceptance_counts: dict[str, int] = field(default_factory=dict, init=False)
    _stale_columns: set[str] = field(default_factory=set, init=False)
    _resolved_namespace: tuple[str | None, str | None] | None = field(default=None, init=False)
    _namespace_invalidated: bool = field(default=False, init=False)
    _owners: set[str] | None = field(default=None, init=False)
    _request_seq: int = field(default=0, init=False)
    _in_flight: tuple[object, ...] | None = field(default=None, init=False)
    _tasks_by_scope: dict[tuple[object, ...], _CompletionTask] = field(
        default_factory=dict,
        init=False,
    )
    _lock: Lock = field(default_factory=Lock, init=False)
    _wake: Event = field(default_factory=Event, init=False)
    _stopping: bool = field(default=False, init=False)
    _thread: Thread = field(init=False)
    _cancellation_threads: list[Thread] = field(default_factory=list, init=False)
    _bootstrap_error: Callable[[CompletionResult, Exception], None] | None = field(
        default=None,
        init=False,
    )

    def __post_init__(self) -> None:
        self.backend = self.backend.casefold()
        self.provider = self.provider or provider_for_backend(self.backend)
        self.bind_discovery()
        self._thread = Thread(target=self._worker, name="sql-explorer-metadata", daemon=True)
        self._thread.start()

    def bind_discovery(self) -> None:
        if self.discovery is not None:
            self.discovery.on_snapshot = self._recover_background
            self.discovery.on_objects = self._refresh_column_objects
            self.discovery.on_removed = self._remove_column_objects

    def _refresh_column_objects(self, objects: Sequence[tuple[str, str, str, str]]) -> None:
        completion_history.refresh_used_columns(self, objects)

    def _remove_column_objects(self, objects: Sequence[tuple[str, str, str, str]]) -> None:
        completion_history.remove_columns(self, objects)

    def _invalidate_column_objects(self, objects: Sequence[tuple[str, str, str, str]]) -> None:
        completion_history.invalidate_column_objects(self, objects)

    def _default_namespace(self) -> tuple[str | None, str | None]:
        return completion_history.defaults(self)

    def rank_suggestions(
        self,
        request: CompletionRequest,
        values: Sequence[str],
        *,
        namespace: bool = False,
        candidate_details: Mapping[str, tuple[str, str]] | None = None,
    ) -> tuple[str, ...]:
        return completion_history.rank(
            self, request, values, namespace=namespace, candidate_details=candidate_details
        )

    def record_completion(
        self,
        request: CompletionRequest,
        suggestion: str,
        *,
        namespace: bool = False,
        candidate_kind: str | None = None,
        candidate_name: str | None = None,
    ) -> None:
        completion_history.accept(
            self,
            request,
            suggestion,
            namespace=namespace,
            candidate_kind=candidate_kind,
            candidate_name=candidate_name,
        )

    def _recover_background(self) -> None:
        discovery = self.discovery
        if discovery is None:
            return
        snapshots = discovery.snapshot_copy() if hasattr(discovery, "snapshot_copy") else {}
        with self._lock:
            completion_cache.prune_locked(self, snapshots)
            recovered = [
                scope
                for scope, request in self._incomplete_requests.items()
                if request.kind != "column"
                and not discovery.scope_incomplete(request.kind, request.catalog, request.schema)
            ]
            for scope in recovered:
                self._incomplete_scopes.discard(scope)
                self._incomplete_requests.pop(scope, None)

    def start_bootstrap(
        self,
        *,
        on_error: Callable[[CompletionResult, Exception], None] | None = None,
        on_success: Callable[[CompletionResult], None] | None = None,
        refresh: bool = False,
    ) -> None:
        """Read only the connection's top-level namespace names."""
        if not refresh and (self._catalogs is not None or self._schemas):
            return
        self._bootstrap_error = on_error
        self.enqueue(
            CompletionRequest(
                self.connection_key,
                self.backend,
                "catalog" if self.backend == "trino" else "schema",
                "",
                context="startup",
            ),
            on_error=on_error,
            on_success=on_success,
            bootstrap=True,
            refresh=refresh,
        )

    def stop(self) -> None:
        if self.discovery is not None:
            self.discovery.stop()
        with self._lock:
            self._stopping = True
            for task in self._tasks_by_scope.values():
                self._cancel_task(task)
            self._queue.clear()
            self._queued_scopes.clear()
            self._tasks_by_scope.clear()
        self._wake.set()

    @property
    def is_stopped(self) -> bool:
        with self._lock:
            threads = tuple(self._cancellation_threads)
        return (
            not self._thread.is_alive()
            and not any(thread.is_alive() for thread in threads)
            and (self.discovery is None or self.discovery.is_stopped)
        )

    def enqueue(  # noqa: PLR0913 -- preserve subscriber/cancellation inputs plus explicit activation refresh.
        self,
        request: CompletionRequest,
        *,
        on_success: Callable[[CompletionResult], None] | None = None,
        on_error: Callable[[CompletionResult, Exception], None] | None = None,
        bootstrap: bool = False,
        owner_id: str | None = None,
        refresh: bool = False,
    ) -> int:
        on_success = on_success or (lambda _result: None)
        on_error = on_error or (lambda _result, _exc: None)
        request_id = self._next_id()
        with self._lock:
            if self._stopping or (
                owner_id is not None and self._owners is not None and owner_id not in self._owners
            ):
                message = completion_cache.inactive_message(self)
                raise _StoppedCoordinatorError(message)
        if request.kind == "keyword":
            on_success(CompletionResult(request, request_id, keyword_suggestions(request.prefix)))
            return request_id

        cached = None if refresh else self.cached(request)
        if cached is not None:
            on_success(CompletionResult(request, request_id, cached))
            return request_id

        scope = request.cache_key
        subscriber = _CompletionSubscriber(request, owner_id, request_id, on_success, on_error)
        with self._lock:
            if self._stopping or (
                owner_id is not None and self._owners is not None and owner_id not in self._owners
            ):
                message = completion_cache.inactive_message(self)
                raise _StoppedCoordinatorError(message)
            cached = None if refresh else completion_cache.cached_locked(self, request)
            existing = (
                None if cached is not None else completion_cache.pending_locked(self, request)
            )
            if existing is not None and not existing.cancellation.cancelled:
                existing.subscribers.append(subscriber)
                return request_id
            if cached is None:
                self._queued_scopes.add(scope)
                task = _CompletionTask(
                    request, request_id, [subscriber], bootstrap, refresh=refresh
                )
                self._queue.append(task)
                self._tasks_by_scope[scope] = task
        if cached is not None:
            on_success(CompletionResult(request, request_id, cached))
            return request_id
        self._wake.set()
        return request_id

    def cached(self, request: CompletionRequest) -> tuple[str, ...] | None:
        if (
            request.kind == "table"
            and request.schema is None
            and completion_history.requires_default_resolution(self)
        ):
            return None
        with self._lock:
            if self._stopping:
                return None
        if self.discovery is not None and request.kind != "column":
            defaults = self._default_namespace()
            values = self.discovery.cached(
                request.kind,
                request.catalog or (defaults[0] if request.kind == "table" else None),
                request.schema or (defaults[1] if request.kind == "table" else None),
            )
            if values is not None:
                return filter_suggestions(values, request.prefix)
        with self._lock:
            return completion_cache.cached_locked(self, request)

    def invalidate_tables(self, *, rediscover: bool = True) -> None:
        """Discard table discovery and column snapshots after user DDL."""
        with self._lock:
            for task in self._tasks_by_scope.values():
                self._cancel_task(task)
            self._cache.clear()
            self._incomplete_scopes.clear()
            self._incomplete_requests.clear()
            self._table_columns.clear()
            self._physical_columns.clear()
            self._table_bindings.clear()
            self._resolved_namespace = None
            self._columns_cached_at.clear()
            self._cache_generation += 1
        if rediscover and self.discovery is not None:
            self.discovery.invalidate()

    def invalidate_scopes(self, scopes: dict[tuple[str, str, str], str]) -> None:
        """Invalidate only namespaces and columns affected by successful DDL."""
        affected = {key for key, reason in scopes.items() if reason == "ddl"}
        with self._lock:
            completion_cache.invalidate_namespace_bindings_locked(self, affected)
            if any(kind in {"catalog", "schema"} for kind, _catalog, _schema in affected):
                self._resolved_namespace = None
                self._namespace_invalidated = True
            self._cache = {
                key: value
                for key, value in self._cache.items()
                if key[2] != "column" and (key[2], key[3] or "", key[5] or "") not in affected
            }
            for table in tuple(self._table_columns):
                if not relation_bindings.parsed_table(self, table).db:
                    continue
                if column_in_scopes(table, self.backend, affected):
                    self._table_columns.pop(table, None)
                    self._columns_cached_at.pop(table, None)
            self._cache_generation += 1

    def register_owner(self, owner_id: str) -> None:
        with self._lock:
            if self._owners is None:
                self._owners = set()
            self._owners.add(owner_id)

    def revoke_owner(self, owner_id: str) -> None:
        with self._lock:
            if self._owners is not None:
                self._owners.discard(owner_id)
        self.remove_owner(owner_id)

    def _columns_for_table(self, table: str) -> tuple[str, ...]:
        return relation_bindings.columns(self, table)

    def known_catalogs(self) -> tuple[str, ...] | None:
        return self._namespace_values("catalog", None)

    def cached_schemas(self, catalog: str | None = None) -> tuple[str, ...] | None:
        return self._namespace_values("schema", catalog)

    def _namespace_values(self, kind: str, catalog: str | None) -> tuple[str, ...] | None:
        if self.discovery is not None:
            values = self.discovery.cached(kind, catalog)
            if values is not None:
                return values
        with self._lock:
            for key, entry in self._cache.items():
                if entry.kind == kind and key[3] == catalog:
                    return entry.values  # noqa: PD011 -- tuple-valued cache entry, not a dataframe.
        return None

    def enqueue_schemas(
        self,
        *,
        catalog: str | None = None,
        on_success: Callable[[CompletionResult], None] | None = None,
        on_error: Callable[[CompletionResult, Exception], None] | None = None,
        owner_id: str | None = None,
    ) -> int:
        return self.enqueue(
            CompletionRequest(
                self.connection_key,
                self.backend,
                "schema",
                "",
                catalog=catalog,
                context="namespace",
            ),
            on_success=on_success,
            on_error=on_error,
            bootstrap=self.backend == "trino",
            owner_id=owner_id,
        )

    def remove_owner(self, owner_id: str) -> None:
        """Remove one tab's queued callbacks without disturbing other subscribers."""
        with self._lock:
            retained: deque[_CompletionTask] = deque()
            for task in self._queue:
                task.subscribers = [
                    subscriber for subscriber in task.subscribers if subscriber.owner_id != owner_id
                ]
                if task.subscribers:
                    retained.append(task)
                else:
                    self._cancel_task(task)
                    self._queued_scopes.discard(task.request.cache_key)
                    self._tasks_by_scope.pop(task.request.cache_key, None)
            self._queue = retained
            in_flight = self._tasks_by_scope.get(self._in_flight or ())
            if in_flight is not None:
                in_flight.subscribers = [
                    subscriber
                    for subscriber in in_flight.subscribers
                    if subscriber.owner_id != owner_id
                ]
                if not in_flight.subscribers:
                    self._cancel_task(in_flight)

    def _cancel_task(self, task: _CompletionTask) -> None:
        if not task.cancellation.cancelled:
            task.cancellation.request_cancel()
            thread = Thread(
                target=cancel_metadata,
                args=(
                    task.cancellation,
                    self.journal,
                    self.connection_key,
                    self.backend,
                    cancel_scope_queries,
                ),
                daemon=True,
            )
            self._cancellation_threads = [
                previous for previous in self._cancellation_threads if previous.is_alive()
            ]
            self._cancellation_threads.append(thread)
            thread.start()

    @property
    def metadata_incomplete(self) -> bool:
        with self._lock:
            partial = bool(self._incomplete_scopes)
        return partial or bool(self.discovery is not None and self.discovery.incomplete)

    def snapshot(self) -> tuple[int, int, bool]:
        with self._lock:
            return len(self._cache), len(self._queue), self._in_flight is not None

    def _next_id(self) -> int:
        with self._lock:
            self._request_seq += 1
            return self._request_seq

    def _worker(self) -> None:
        while True:
            self._wake.wait()
            task = self._take_task()
            if task is None:
                if self._stopping:
                    return
                continue
            try:
                execute_task(self, task)
            finally:
                with self._lock:
                    self._in_flight = None
                    if self._tasks_by_scope.get(task.request.cache_key) is task:
                        self._tasks_by_scope.pop(task.request.cache_key, None)
                    has_more = bool(self._queue)
                if has_more:
                    self._wake.set()

    def _publish_error(self, task: _CompletionTask, generation: int, exc: Exception) -> None:
        if isinstance(exc, IncompleteMetadataError):
            self._publish_partial(task, generation)
            return
        with self._lock:
            if (
                generation != self._cache_generation
                or task.cancellation.cancelled
                or self._stopping
            ):
                return
            completion_cache.remember_incomplete_locked(self, task.request)
            task.accepting_subscribers = False
            subscribers = tuple(task.subscribers)
            self._schedule_recovery(task.request)
        for subscriber in subscribers:
            subscriber.on_error(
                CompletionResult(subscriber.request, subscriber.request_id, ()),
                listing_failure(exc),
            )

    def _publish_partial(self, task: _CompletionTask, generation: int) -> None:
        with self._lock:
            if (
                generation != self._cache_generation
                or task.cancellation.cancelled
                or self._stopping
            ):
                return
            completion_cache.remember_incomplete_locked(self, task.request)
            # Keep certified names for a bounded retry window.
            for key, entry in tuple(self._cache.items()):
                if key[:-1] == task.request.metadata_scope:
                    self._cache[key] = CompletionCacheEntry(entry.kind, entry.values)
            task.accepting_subscribers = False
            subscribers = tuple(task.subscribers)
            self._schedule_recovery(task.request)
        for subscriber in subscribers:
            previous = completion_cache.previous_values(self, subscriber.request)
            if previous is not None:
                subscriber.on_success(
                    CompletionResult(subscriber.request, subscriber.request_id, previous)
                )
            message = "Metadata is incomplete; retaining the last complete names."
            subscriber.on_error(
                CompletionResult(subscriber.request, subscriber.request_id, ()),
                listing_failure(IncompleteMetadataError(message)),
            )

    def _schedule_recovery(self, request: CompletionRequest) -> None:
        if self.discovery is not None and request.kind != "column":
            # The listing failure remains primary; discovery retains pending retry state.
            with suppress(Exception):
                self.discovery.note_incomplete(request.kind, request.catalog, request.schema)

    def _publish_result(
        self, task: _CompletionTask, values: tuple[str, ...], generation: int
    ) -> None:
        with self._lock:
            if (
                generation != self._cache_generation
                or task.cancellation.cancelled
                or self._stopping
            ):
                return
            self._store_result_locked(task.request, values)
            self._incomplete_scopes.discard(task.request.metadata_scope)
            self._incomplete_requests.pop(task.request.metadata_scope, None)
            task.accepting_subscribers = False
            subscribers = tuple(task.subscribers)
        from .completion_execution import persist_result  # noqa: PLC0415 -- publication boundary.

        values = persist_result(self, task, values)
        for subscriber in subscribers:
            subscriber.on_success(
                CompletionResult(subscriber.request, subscriber.request_id, values)
            )

    def _take_task(self) -> _CompletionTask | None:
        with self._lock:
            if self._stopping or not self._queue:
                self._wake.clear()
                return None
            task = self._queue.popleft()
            self._queued_scopes.discard(task.request.cache_key)
            self._in_flight = task.request.cache_key
            if not self._queue:
                self._wake.clear()
            return task

    def _store_result(
        self,
        request: CompletionRequest,
        values: tuple[str, ...],
        *,
        generation: int | None = None,
    ) -> None:
        with self._lock:
            if generation is not None and generation != self._cache_generation:
                return
            self._store_result_locked(request, values)

    def _store_result_locked(self, request: CompletionRequest, values: tuple[str, ...]) -> None:
        cache_request = replace(request, prefix="") if request.kind == "table" else request
        self._cache[cache_request.cache_key] = CompletionCacheEntry(request.kind, values)
        if request.kind == "column":
            # Derived projections are distinct from persistent table metadata.
            projections = [key for key in self._cache if key[2] == "column"]
            for key in projections[:-64]:
                self._cache.pop(key, None)
        if request.kind == "catalog":
            self._catalogs = values
        elif request.kind == "schema":
            self._schemas[request.catalog] = values

    def _run(self, request: CompletionRequest) -> tuple[str, ...]:
        if request.kind == "column":
            return projection_suggestions(request.context, request.backend, self._columns_for_table)
        provider = self.provider
        if provider is None:  # pragma: no cover - initialized in __post_init__.
            message = "Metadata completion provider is unavailable."
            raise RuntimeError(message)
        if request.kind == "catalog":
            return provider.list_catalogs(connection_key=request.connection_key)
        if request.kind == "schema":
            return provider.list_schemas(
                connection_key=request.connection_key,
                catalog=request.catalog,
            )
        if request.kind == "table":
            resolve_default = (
                request.schema is None and completion_history.requires_default_resolution(self)
            )
            if request.schema is None and not completion_history.resolve_namespace(self):
                message = "Current metadata namespace is unavailable."
                raise IncompleteMetadataError(message)
            if resolve_default and self.discovery is not None:
                saved = self.discovery.cached(
                    request.kind,
                    request.catalog or self._default_namespace()[0],
                    request.schema or self._default_namespace()[1],
                )
                if saved is not None:
                    return MetadataListing(saved, extracted=False)
            return provider.list_tables(
                connection_key=request.connection_key,
                prefix="",
                schema=request.schema or self._default_namespace()[1],
                catalog=request.catalog or self._default_namespace()[0],
            )
        return keyword_suggestions(request.prefix)


__all__ = [
    "KEYWORDS",
    "MIN_TABLE_PREFIX_LENGTH",
    "BackgroundMetadata",
    "ClickHouseCompletionProvider",
    "CompletionCacheEntry",
    "CompletionContext",
    "CompletionCoordinator",
    "CompletionCoordinatorPool",
    "CompletionRequest",
    "CompletionResult",
    "GreenplumCompletionProvider",
    "JournalMetadataProvider",
    "MetadataProvider",
    "TrinoCompletionProvider",
    "_CoordinatorPoolEntry",
    "backend_operation",
    "column_completion_matches",
    "filter_suggestions",
    "get_connection_config",
    "journal_context",
    "keyword_suggestions",
    "normalize_completion_values",
    "normalize_identifier_prefix",
    "parse_completion_context",
    "persistent_discovery",
    "provider_for_backend",
    "table_column_names",
]
