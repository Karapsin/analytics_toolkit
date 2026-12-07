"""A bounded editor probe whose stalled driver never owns the caller's thread."""

from __future__ import annotations

from contextlib import suppress
from contextvars import copy_context
from threading import Event, Lock, Thread
from time import monotonic
from typing import TYPE_CHECKING, Any

from analytics_toolkit.general.logging import _private_time_print
from analytics_toolkit.sql.execution.backend_options import _independent_operations
from analytics_toolkit.sql.execution.cancellation import (
    SqlCancellationScope,
    activate_cancellation_scope,
    cancel_scope_queries,
    raise_if_cancelled,
)
from analytics_toolkit.sql.execution.retry_cleanup import cleanup_preserving_error

if TYPE_CHECKING:
    from collections.abc import Callable

_CANCEL_POLL_SECONDS = 0.05


class ColumnProbe:
    """Transfer cleanup ownership once when an editor abandons a slow probe."""

    def __init__(
        self,
        scope: SqlCancellationScope,
        connect: Callable[[], Any],
        read: Callable[[Any], tuple[str, ...]],
    ) -> None:
        self.scope = scope
        self.connect = connect
        self.read = read
        self.cancel_queries = cancel_scope_queries
        self.done = Event()
        self.names: tuple[str, ...] | None = None
        self.error: BaseException | None = None
        self._lock = Lock()
        self._connection: Any | None = None
        self._abandoned = False

    @_private_time_print()
    def run(self) -> None:
        try:
            with activate_cancellation_scope(self.scope), _independent_operations(None):
                self.scope.raise_if_cancelled()
                connection = self.connect()
                with self._lock:
                    abandoned = self._abandoned
                    if not abandoned:
                        self._connection = connection
                if abandoned:
                    self._close(connection)
                    return
                self.scope.raise_if_cancelled()
                self.names = self.read(connection)
                self.scope.raise_if_cancelled()
        except BaseException as exc:  # noqa: BLE001 -- forward worker interrupts to the caller.
            self.error = exc
        finally:
            with self._lock:
                connection, self._connection = self._connection, None
            if connection is not None:
                self._close(connection)
            self.done.set()

    @_private_time_print()
    def _close(self, connection: Any) -> None:
        try:
            cleanup_preserving_error(connection.close, error=self.error, phase="close_connection")
        except BaseException as exc:  # noqa: BLE001 -- return cleanup interrupts without stderr.
            if self.error is None:
                self.error = exc

    @_private_time_print()
    def _cancel(self, connection: Any) -> None:
        cancel = getattr(connection, "cancel", None)
        with suppress(Exception):
            if callable(cancel):
                cancel()
            else:
                self.cancel_queries(self.scope)

    def abandon(self) -> None:
        self.scope.request_cancel()
        with self._lock:
            self._abandoned = True
            connection, self._connection = self._connection, None
        # A blocked cancel or close must not prevent the fresh metadata request.
        if connection is not None:
            Thread(target=self._cancel, args=(connection,), daemon=True).start()
            Thread(target=self._close, args=(connection,), daemon=True).start()

    def wait(self, timeout: float) -> tuple[str, ...] | None:
        deadline = monotonic() + timeout
        Thread(target=copy_context().run, args=(self.run,), daemon=True).start()
        try:
            while not self.done.is_set():
                raise_if_cancelled()
                remaining = deadline - monotonic()
                if remaining <= 0:
                    self.abandon()
                    return None
                self.done.wait(min(remaining, _CANCEL_POLL_SECONDS))
            raise_if_cancelled()
        except BaseException:
            if not self.done.is_set():
                self.abandon()
            raise
        if self.error is not None and not isinstance(self.error, Exception):
            raise self.error
        return self.names if self.error is None else None
