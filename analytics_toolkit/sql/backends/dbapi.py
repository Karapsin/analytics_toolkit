from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass
from typing import Any

from analytics_toolkit.sql.backends.execution_outcome import (
    close_cursor,  # noqa: F401 -- historical helper import.
)
from analytics_toolkit.sql.execution.cursor_cleanup import cursor_scope
from analytics_toolkit.sql.execution.retry_cleanup import cleanup_preserving_error

from . import common_methods as _common_methods
from .base import BackendAdapter, BackendName, _apply_query_label
from .utils import extract_row_count


@dataclass(frozen=True)
class DbApiBackendAdapter(BackendAdapter):
    backend: BackendName
    commit_commands: bool
    read_columns = _common_methods.read_columns
    _read_columns_impl = _common_methods.read_columns_impl

    def execute_command(self, connection: Any, sql: str) -> Any:
        with cursor_scope(connection) as cursor:
            try:
                cursor.execute(sql)
                if self.commit_commands:
                    connection.commit()
                return cursor
            except Exception as exc:
                if self.commit_commands:
                    cleanup_preserving_error(
                        connection.rollback, error=exc, phase="rollback_cursor"
                    )
                raise

    def execute_commands(self, connection: Any, sqls: list[str]) -> None:
        with cursor_scope(connection) as cursor:
            try:
                for sql in sqls:
                    cursor.execute(sql)
                if self.commit_commands:
                    connection.commit()
            except Exception as exc:
                if self.commit_commands:
                    cleanup_preserving_error(
                        connection.rollback, error=exc, phase="rollback_cursor"
                    )
                raise

    def insert_from_query(
        self,
        connection: Any,
        target_table: str,
        source_sql: str,
        column_types: Mapping[str, str],
        *,
        query_label: str | None = None,
    ) -> int:
        sql = _apply_query_label(
            self.build_insert_from_query_sql(target_table, source_sql, column_types),
            query_label,
        )
        with cursor_scope(connection) as cursor:
            try:
                cursor.execute(sql)
                row_count = extract_row_count(cursor)
                from .gp.native_text_session import (  # noqa: PLC0415 -- optional backend metadata or import cycle.
                    capture_before_commit,
                )

                capture_before_commit(connection)
                if self.commit_commands:
                    connection.commit()
                return row_count
            except Exception as exc:
                if self.commit_commands:
                    cleanup_preserving_error(
                        connection.rollback, error=exc, phase="rollback_cursor"
                    )
                raise

    def iter_source_batches(
        self,
        *,
        connection_key: str,
        connection_ref: dict[str, Any],
        query: str,
        get_batch_size: Callable[[], int],
        retry_cnt: int,
        timeout_increment: int | float,
        disable_query_limit: bool = False,
    ) -> Iterator[Any]:
        del disable_query_limit
        from ..dml.transfer.io.source import _iter_dbapi_batches

        yield from _iter_dbapi_batches(
            connection_key,
            self.backend,
            connection_ref,
            query,
            get_batch_size,
            retry_cnt=retry_cnt,
            timeout_increment=timeout_increment,
        )
