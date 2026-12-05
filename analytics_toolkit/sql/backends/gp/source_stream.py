"""One-shot server-side Greenplum result cursors with separate schema discovery."""

from __future__ import annotations

from threading import Lock
from typing import Any
from uuid import uuid4

from analytics_toolkit.sql.backends.pure_queries import is_pure_result_query
from analytics_toolkit.sql.backends.source_schema import strip_query_semicolon
from analytics_toolkit.sql.execution.cancellation import current_cancellation_scope
from analytics_toolkit.sql.execution.cursor_cleanup import cursor_scope
from analytics_toolkit.sql.execution.retry_cleanup import cleanup_preserving_error


class _DriverCancellation:
    """Keep cancellation registered only while this stream owns the connection."""

    def __init__(self, connection: Any) -> None:
        self._scope = current_cancellation_scope()
        self._cancel = getattr(connection, "cancel", None)
        self._lock = Lock()
        self._active = True
        if self._scope is not None and callable(self._cancel):
            self._scope.register_cancel_callback(self.cancel)

    def check(self) -> None:
        if self._scope is not None:
            self._scope.raise_if_cancelled()

    def cancel(self) -> None:
        # A snapshot already queued in the cancellation executor may outlive
        # unregister. Serialize against close so it cannot cancel later work.
        with self._lock:
            if self._active and callable(self._cancel):
                self._cancel()

    def close(self) -> None:
        with self._lock:
            self._active = False
        if self._scope is not None:
            self._scope.unregister_cancel_callback(self.cancel)


class DescribedSourceCursor:
    """Named cursors expose description only after FETCH; retain the zero-row description."""

    def __init__(
        self,
        cursor: Any,
        description: Any,
        connection: Any,
        *,
        restore_autocommit: bool,
        cancellation: _DriverCancellation,
    ):
        self._cursor = cursor
        self.description = description
        self._connection = connection
        self._restore_autocommit = restore_autocommit
        self._closed = False
        self._cancellation = cancellation

    def __getattr__(self, name: str) -> Any:
        return getattr(self._cursor, name)

    def fetchmany(self, size: int | None = None) -> Any:
        self._cancellation.check()
        rows = self._cursor.fetchmany() if size is None else self._cursor.fetchmany(size)
        self._cancellation.check()
        if not rows and size != 0 and self._restore_autocommit:
            # Ordinary autocommit SELECTs committed their function/session effects
            # once execution completed. A named portal instead needs an explicit
            # commit after the full result is consumed. Do this on the fetch path
            # so commit failures are operation errors, never swallowed cleanup.
            self._closed = True
            self._cancellation.close()
            cleanup_preserving_error(self._cursor.close, error=None, phase="close_source_cursor")
            _restore_autocommit(self._connection, None, commit=True)
        return rows

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._cancellation.close()
        failure: BaseException | None = None
        try:
            self._cursor.close()
        except BaseException as exc:
            failure = exc
            raise
        finally:
            if self._restore_autocommit:
                # This helper opened the read transaction on an idle autocommit
                # connection; no pre-existing transaction belongs to a caller.
                _restore_autocommit(self._connection, failure)


def open_source_cursor(  # noqa: PLR0913 -- common transfer/public-read cursor protocol.
    connection: Any,
    query: str,
    *,
    source_columns: Any = None,
    source_description: Any = None,
    exact: bool = True,
    execute_query: Any = None,
) -> DescribedSourceCursor:
    """Execute the data SELECT once on a named cursor, never an eager cursor."""
    restore_autocommit = _owns_read_transaction(connection)
    cursor: Any = None
    cancellation = _DriverCancellation(connection)
    try:
        cancellation.check()
        if restore_autocommit:
            connection.autocommit = False
        cursor = connection.cursor(name="atk_source_" + uuid4().hex)
        description, known_nonfloat = _describe(
            connection,
            query,
            source_columns,
            source_description or (cursor.description if exact and not source_columns else None),
            exact=exact,
        )
        if exact and not known_nonfloat:
            _require_description(description)
        cancellation.check()
        cursor, description = _execute(
            connection,
            cursor,
            query,
            description,
            source_columns=source_columns,
            exact=exact,
            known_nonfloat=known_nonfloat,
            execute_query=execute_query,
        )
        _require_description(description)
        cancellation.check()
        return DescribedSourceCursor(
            cursor,
            description,
            connection,
            restore_autocommit=restore_autocommit,
            cancellation=cancellation,
        )
    except BaseException as exc:
        cancellation.close()
        if cursor is not None:
            cleanup_preserving_error(cursor.close, error=exc, phase="close_source_cursor")
        if restore_autocommit:
            _restore_autocommit(connection, exc)
        raise


def open_adapter_source_cursor(adapter: Any, connection: Any, query: str, **kwargs: Any) -> Any:
    del adapter
    return open_source_cursor(connection, query, **kwargs)


def open_read_cursor(adapter: Any, connection: Any, query: str) -> Any:
    del adapter
    if is_pure_result_query(query, "postgres"):
        return open_source_cursor(connection, query, exact=False)
    cursor = connection.cursor()
    try:
        cursor.execute(query)
    except BaseException as exc:
        cleanup_preserving_error(cursor.close, error=exc, phase="close_read_cursor")
        raise
    return cursor


def _describe(
    connection: Any, query: str, source_columns: Any, description: Any, *, exact: bool
) -> tuple[Any, bool]:
    from .source_float_wire import _proven_nonfloat  # noqa: PLC0415

    known_nonfloat = exact and description is None and _proven_nonfloat(source_columns)
    if exact and description is None and not known_nonfloat:
        with cursor_scope(connection) as probe:
            probe.execute(
                "SELECT * FROM (\n"  # noqa: S608 -- unchanged user SELECT; zero-row wrapper.
                + strip_query_semicolon(query)
                + "\n) AS source_schema_probe WHERE 1 = 0"
            )
            description = probe.description
    return description, known_nonfloat


def _execute(  # noqa: PLR0913 -- one-shot execution shares the transfer codec protocol.
    connection: Any,
    cursor: Any,
    query: str,
    description: Any,
    *,
    source_columns: Any,
    exact: bool,
    known_nonfloat: bool,
    execute_query: Any,
) -> tuple[Any, Any]:
    if exact:
        if execute_query is None:
            from analytics_toolkit.sql.backends.source_codecs import (  # noqa: PLC0415
                execute_exact_source_query,
            )

            execute_query = execute_exact_source_query
        cursor = execute_query(
            "gp",
            connection,
            cursor,
            query,
            source_columns=source_columns,
            source_description=None if known_nonfloat else description,
        )
        if known_nonfloat and description is None:
            description = cursor.description
            if description is None:
                cursor.fetchmany(0)
                description = cursor.description
    else:
        cursor.execute(query)
        if description is None:
            description = cursor.description
        if description is None:
            cursor.fetchmany(0)
            description = cursor.description
    return cursor, description


def _require_description(description: Any) -> None:
    if description is None:
        message = "Source streaming requires complete column metadata."
        raise ValueError(message)


def _restore_autocommit(
    connection: Any, error: BaseException | None, *, commit: bool = False
) -> None:
    def restore() -> None:
        connection.autocommit = True

    try:
        if commit:
            try:
                connection.commit()
            except BaseException as exc:
                cleanup_preserving_error(
                    connection.rollback, error=exc, phase="rollback_source_stream"
                )
                raise
        else:
            cleanup_preserving_error(
                connection.rollback, error=error, phase="rollback_source_stream"
            )
    finally:
        cleanup_preserving_error(restore, error=error, phase="restore_source_autocommit")


def _owns_read_transaction(connection: Any) -> bool:
    """An explicit BEGIN remains caller-owned even with autocommit enabled."""
    if not bool(getattr(connection, "autocommit", False)):
        return False
    get_status = getattr(connection, "get_transaction_status", None)
    if callable(get_status):
        status = get_status()
    else:
        status = getattr(getattr(connection, "info", None), "transaction_status", None)
    # libpq PQTRANS_IDLE is zero. Active, failed or unknown transactions must
    # never be rolled back or have their autocommit setting changed here.
    return status is None or status == 0
