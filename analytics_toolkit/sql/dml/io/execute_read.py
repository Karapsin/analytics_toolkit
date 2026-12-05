from __future__ import annotations

from functools import partial
from typing import TYPE_CHECKING, Any, Callable, cast

from analytics_toolkit.general import time_print
from analytics_toolkit.sql.backends.models import ReadColumnResult
from analytics_toolkit.sql.backends.row_limits import apply_row_limit

from ...backends import get_backend_adapter
from ...connection.config import get_connection_config
from ...connection.errors import (
    InvalidSqlInputError,
    SqlOperationContext,
    sql_preview,
)
from ...connection.get_sql_connection import get_sql_connection
from ...execution.labels import apply_query_label
from ...execution.operation_runner import (
    run_connection_operation,
    timed_public_sql_function,
    tracked_sql_operation,
    validate_retry_options,
)
from ...execution.plans import SqlOperationMetadata, SqlOperationResult
from ...execution.query_timing import run_timed_query
from .dataframes import _dataframe_from_owned_column_result
from .execute_sql import (
    _iterate_statements_with_progress,
    _maybe_print_query,
    _split_sql_statements,
    _validate_progress,
)
from .models import ExecuteReadOptions
from .query_batch import run_query_batch

if TYPE_CHECKING:
    import pandas as pd


@timed_public_sql_function
def execute_read(
    db_key: str,
    query: str | list[str],
    print_queries: bool = False,
    gp_break_query: bool = False,
    gp_commit_each_statement: bool = False,
    retry_cnt: int = 5,
    timeout_increment: int | float = 5,
    query_label: str | None = None,
    return_metadata: bool = False,
    progress: bool = False,
    concurrency: int = 1,
    soft_concurrency_cap: int | None = None,
    hard_concurrency_cap: int = 5,
    row_limit: int | None = None,
) -> pd.DataFrame | SqlOperationResult | list[pd.DataFrame | SqlOperationResult]:
    def prepare(
        sql: str, _target: str | None, attempts: list[int]
    ) -> Callable[[], pd.DataFrame | SqlOperationResult]:
        options = _build_execute_read_options(
            db_key=db_key,
            query=sql,
            print_queries=print_queries,
            gp_break_query=gp_break_query,
            gp_commit_each_statement=gp_commit_each_statement,
            retry_cnt=retry_cnt,
            timeout_increment=timeout_increment,
            query_label=query_label,
            return_metadata=return_metadata,
            progress=progress,
            row_limit=row_limit,
        )
        return partial(_execute_read_options, options, attempt_numbers=attempts)

    return run_query_batch(
        query=query,
        table_name=None,
        prepare=prepare,
        concurrency=concurrency,
        soft_concurrency_cap=soft_concurrency_cap,
        hard_concurrency_cap=hard_concurrency_cap,
    )


def _execute_read_options(
    options: ExecuteReadOptions, *, attempt_numbers: list[int]
) -> pd.DataFrame | SqlOperationResult:
    metadata = SqlOperationMetadata(
        statement_count=len(options.statements),
        query_label=options.query_label,
    )

    def operation(connection_ref: dict[str, Any], attempt: int) -> pd.DataFrame:
        with tracked_sql_operation(
            metadata=metadata,
            operation_name="execute_read",
            alias=options.connection_key,
            backend=options.backend,
            phase=None,
            retry_attempt=attempt,
            query_label=options.query_label,
            preview_sql="\n".join(options.statements),
        ):
            result = _execute_read_backend(
                options.backend,
                connection_ref["connection"],
                options.statements,
                print_queries=options.print_queries,
                gp_break_query=options.gp_break_query,
                gp_commit_each_statement=options.gp_commit_each_statement,
                progress=options.progress,
            )
            metadata.read_rows = len(result)
            metadata.source_rows = len(result)
            return result

    def context(attempt: int) -> SqlOperationContext:
        return SqlOperationContext(
            operation="execute_read",
            alias=options.connection_key,
            backend=options.backend,
            phase="execute_read",
            retry_attempt=attempt,
            sql_preview=sql_preview(options.statements[-1]),
        )

    def open_connection(key: str) -> Any:
        attempt_numbers.append(len(attempt_numbers) + 1)
        return get_sql_connection(key)

    result = run_connection_operation(
        operation_name=(
            f"executing SQL and reading final query on {options.connection_key} ({options.backend})"
        ),
        connection_key=options.connection_key,
        backend=options.backend,
        retry_cnt=options.retry_cnt,
        timeout_increment=options.timeout_increment,
        open_connection=open_connection,
        operation=operation,
        context_factory=context,
    )
    if options.return_metadata:
        return SqlOperationResult(
            rows=len(result),
            metadata=metadata,
            data=result,
        )
    return result


def _build_execute_read_options(
    *,
    db_key: str,
    query: str,
    print_queries: bool,
    gp_break_query: bool,
    gp_commit_each_statement: bool,
    retry_cnt: int,
    timeout_increment: int | float,
    query_label: str | None,
    return_metadata: bool,
    progress: bool,
    row_limit: int | None = None,
) -> ExecuteReadOptions:
    config = get_connection_config(db_key)
    connection_key = config.connection_key
    backend = config.backend
    sql = query.strip()

    if not sql:
        raise InvalidSqlInputError("Query string must not be empty.")
    validate_retry_options(retry_cnt, timeout_increment)
    _validate_progress(progress)

    statements = _split_sql_statements(sql)
    if not statements:
        raise InvalidSqlInputError("Query string must not be empty.")
    statements[-1], _ = apply_row_limit(
        statements[-1], row_limit, dialect=get_backend_adapter(backend).sqlglot_dialect
    )
    statements = [apply_query_label(statement, query_label) for statement in statements]
    statements = [
        get_backend_adapter(backend).prepare_sql(config, statement) for statement in statements
    ]
    return ExecuteReadOptions(
        connection_key=connection_key,
        backend=backend,
        statements=statements,
        print_queries=print_queries,
        gp_break_query=gp_break_query,
        gp_commit_each_statement=gp_commit_each_statement,
        retry_cnt=retry_cnt,
        timeout_increment=timeout_increment,
        query_label=query_label,
        return_metadata=return_metadata,
        progress=progress,
    )


def _execute_setup_statements(
    executor: Any,
    statements: list[str],
    *,
    connection_type: str,
    execute_statement: Any,
    print_queries: bool,
    progress: bool,
) -> None:
    for statement in _iterate_statements_with_progress(
        statements,
        connection_type,
        progress=progress,
    ):
        _maybe_print_query(statement, print_queries, split_preview=True)
        run_timed_query(
            connection_type,
            lambda statement=statement: execute_statement(executor, statement),
            phase="setup",
        )


def _read_dbapi_cursor(
    cursor: Any,
    query: str,
    connection_type: str,
    print_queries: bool,
) -> pd.DataFrame:
    time_print("Reading DataFrame", backend=connection_type, phase="read")
    _maybe_print_query(query, print_queries, split_preview=True)

    def read_query() -> pd.DataFrame:
        cursor.execute(query)
        names = tuple(str(column[0]) for column in cursor.description or [])
        columns: tuple[list[Any], ...] = tuple([] for _ in names)
        count = 0
        while rows := cursor.fetchmany(10_000):
            for row in rows:
                for column, value in zip(columns, row):
                    column.append(value)
            count += len(rows)
        return _dataframe_from_owned_column_result(ReadColumnResult(names, columns, count))

    return run_timed_query(connection_type, read_query, phase="read")


def _read_connection_result(
    connection: Any, query: str, connection_type: str, *, print_queries: bool
) -> pd.DataFrame:
    """Read the final statement on the setup connection using bounded transport pages."""
    from .read_sql import _read_backend  # noqa: PLC0415 -- shared public-read codec path.

    return cast(
        "pd.DataFrame",
        _read_backend(
            connection_type,
            connection,
            query,
            print_queries=print_queries,
            output_type="df",
            phase="read",
        ),
    )


def _execute_read_backend(
    backend: str,
    connection: Any,
    statements: list[str],
    *,
    print_queries: bool,
    gp_break_query: bool,
    gp_commit_each_statement: bool,
    progress: bool,
) -> pd.DataFrame:
    return get_backend_adapter(backend).execute_read_sql(
        connection,
        statements,
        print_queries=print_queries,
        gp_break_query=gp_break_query,
        gp_commit_each_statement=gp_commit_each_statement,
        progress=progress,
    )
