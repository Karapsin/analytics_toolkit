from __future__ import annotations

from typing import TYPE_CHECKING, Any, cast

from analytics_toolkit._sql_statements import split_statements
from analytics_toolkit.general import time_print
from analytics_toolkit.sql.backends import get_backend_adapter
from analytics_toolkit.sql.backends.common_methods import _sql_failure_message, _time_print
from analytics_toolkit.sql.backends.models import ReadColumnResult
from analytics_toolkit.sql.backends.row_limits import apply_row_limit
from analytics_toolkit.sql.connection.config import get_connection_config
from analytics_toolkit.sql.connection.errors import (
    InvalidSqlInputError,
    SqlOperationContext,
    sql_preview,
)
from analytics_toolkit.sql.connection.get_sql_connection import get_sql_connection
from analytics_toolkit.sql.execution.cursor_cleanup import cursor_scope
from analytics_toolkit.sql.execution.labels import apply_query_label
from analytics_toolkit.sql.execution.operation_runner import (
    run_connection_operation,
    timed_public_sql_function,
    tracked_sql_operation,
    validate_retry_options,
)
from analytics_toolkit.sql.execution.plans import SqlOperationMetadata, SqlOperationResult
from analytics_toolkit.sql.execution.query_timing import run_timed_query

from .dataframes import _dataframe_from_owned_column_result, dataframe_from_column_result
from .models import ReadOutputType, ReadSqlOptions
from .read_exports import ExportedRows, export_read
from .read_results import collect_read_columns

if TYPE_CHECKING:
    import pandas as pd

    from analytics_toolkit.sql.connection.protocols import DbApiConnection

_READ_OUTPUT_TYPES = ("df", "scalar", "list", "dict")


def _read_dbapi_query(conn: DbApiConnection, query: str) -> pd.DataFrame:
    return _dataframe_from_owned_column_result(_read_dbapi_columns(conn, query))


def _read_dbapi_columns(conn: DbApiConnection, query: str) -> ReadColumnResult:
    with cursor_scope(conn) as cursor:
        cursor.execute(query)
        column_names = tuple(str(column[0]) for column in cursor.description or [])
        columns: tuple[list[Any], ...] = tuple([] for _ in column_names)
        count = 0
        while rows := cursor.fetchmany(10_000):
            for row in rows:
                for column, value in zip(columns, row):
                    column.append(value)
            count += len(rows)
        return ReadColumnResult(column_names, columns, count)


@timed_public_sql_function
def read_sql(
    db_key: str,
    query: str,
    print_queries: bool = False,
    retry_cnt: int = 5,
    timeout_increment: int | float = 5,
    query_label: str | None = None,
    return_metadata: bool = False,
    output_type: ReadOutputType = "df",
    to_excel: str | None = None,
    to_csv: str | None = None,
    row_limit: int | None = None,
    *,
    export_only: bool = False,
) -> Any | SqlOperationResult:
    return _read_sql_impl(
        db_key=db_key,
        query=query,
        print_queries=print_queries,
        retry_cnt=retry_cnt,
        timeout_increment=timeout_increment,
        query_label=query_label,
        return_metadata=return_metadata,
        output_type=output_type,
        to_excel=to_excel,
        to_csv=to_csv,
        row_limit=row_limit,
        export_only=export_only,
    )


@timed_public_sql_function
def read_sql_with_metadata(
    db_key: str,
    query: str,
    print_queries: bool = False,
    retry_cnt: int = 5,
    timeout_increment: int | float = 5,
    query_label: str | None = None,
    output_type: ReadOutputType = "df",
    to_excel: str | None = None,
    to_csv: str | None = None,
    row_limit: int | None = None,
    *,
    export_only: bool = False,
) -> SqlOperationResult:
    return _read_sql_impl(
        db_key=db_key,
        query=query,
        print_queries=print_queries,
        retry_cnt=retry_cnt,
        timeout_increment=timeout_increment,
        query_label=query_label,
        return_metadata=True,
        output_type=output_type,
        to_excel=to_excel,
        to_csv=to_csv,
        row_limit=row_limit,
        export_only=export_only,
    )


def _read_sql_impl(
    db_key: str,
    query: str,
    *,
    print_queries: bool,
    retry_cnt: int,
    timeout_increment: int | float,
    query_label: str | None,
    return_metadata: bool,
    output_type: ReadOutputType,
    to_excel: str | None = None,
    to_csv: str | None = None,
    row_limit: int | None = None,
    export_only: bool = False,
) -> Any | SqlOperationResult:
    options = _build_read_sql_options(
        db_key=db_key,
        query=query,
        print_queries=print_queries,
        retry_cnt=retry_cnt,
        timeout_increment=timeout_increment,
        query_label=query_label,
        return_metadata=return_metadata,
        output_type=output_type,
        to_excel=to_excel,
        to_csv=to_csv,
        row_limit=row_limit,
        export_only=export_only,
    )
    metadata = SqlOperationMetadata(
        statement_count=1,
        query_label=options.query_label,
    )

    def operation(
        connection_ref: dict[str, Any],
        attempt: int,
    ) -> pd.DataFrame | ReadColumnResult | ExportedRows:
        with tracked_sql_operation(
            metadata=metadata,
            operation_name="read_sql",
            alias=options.connection_key,
            backend=options.backend,
            phase="read",
            retry_attempt=attempt,
            query_label=options.query_label,
            preview_sql=options.sql,
        ):
            result = (
                export_read(options, connection_ref["connection"])
                if options.export_only
                else _read_backend(
                    options.backend,
                    connection_ref["connection"],
                    options.sql,
                    print_queries=options.print_queries,
                    output_type=options.output_type,
                )
            )
            row_count = _read_result_row_count(result)
            metadata.read_rows = row_count
            metadata.source_rows = row_count
            return result

    def context(attempt: int) -> SqlOperationContext:
        return SqlOperationContext(
            operation="read_sql",
            alias=options.connection_key,
            backend=options.backend,
            phase="read",
            retry_attempt=attempt,
            sql_preview=sql_preview(options.sql),
        )

    result = run_connection_operation(
        operation_name=f"reading query on {options.connection_key} ({options.backend})",
        connection_key=options.connection_key,
        backend=options.backend,
        retry_cnt=options.retry_cnt,
        timeout_increment=options.timeout_increment,
        open_connection=get_sql_connection,
        operation=operation,
        context_factory=context,
    )
    if isinstance(result, ExportedRows):
        if return_metadata:
            return SqlOperationResult(rows=result.count, metadata=metadata)
        return result.count
    output = _format_read_output(result, options.output_type)
    if options.to_excel is not None:
        cast("pd.DataFrame", output).to_excel(options.to_excel, index=False)
    if options.to_csv is not None:
        cast("pd.DataFrame", output).to_csv(options.to_csv, index=False)
    if return_metadata:
        return SqlOperationResult(
            rows=metadata.read_rows,
            metadata=metadata,
            data=output,
        )
    return output


def _build_read_sql_options(
    *,
    db_key: str,
    query: str,
    print_queries: bool,
    retry_cnt: int,
    timeout_increment: int | float,
    query_label: str | None,
    return_metadata: bool,
    output_type: ReadOutputType,
    to_excel: str | None = None,
    to_csv: str | None = None,
    row_limit: int | None = None,
    export_only: bool = False,
) -> ReadSqlOptions:
    config = get_connection_config(db_key)
    connection_key = config.connection_key
    backend = config.backend
    sql = query.strip()

    if not sql:
        message = "Query string must not be empty."
        raise InvalidSqlInputError(message)
    if output_type not in _READ_OUTPUT_TYPES:
        supported = ", ".join(repr(value) for value in _READ_OUTPUT_TYPES)
        message = f"Unsupported output_type {output_type!r}. Supported values: {supported}."
        raise InvalidSqlInputError(message)
    if to_excel is not None and to_csv is not None:
        message = "to_excel and to_csv cannot be used together."
        raise InvalidSqlInputError(message)
    if to_excel is not None and output_type != "df":
        message = "to_excel is only supported when output_type='df'."
        raise InvalidSqlInputError(message)
    if to_csv is not None and output_type != "df":
        message = "to_csv is only supported when output_type='df'."
        raise InvalidSqlInputError(message)
    _validate_export_destination(export_only=export_only, to_csv=to_csv, to_excel=to_excel)
    validate_retry_options(retry_cnt, timeout_increment)

    statements = split_statements(sql)
    if len(statements) != 1:
        message = "read_sql expects exactly one SQL statement."
        raise InvalidSqlInputError(message)
    if export_only:
        from .read_exports import validate_export_query  # noqa: PLC0415 -- streaming validation.

        validate_export_query(statements[0], dialect=get_backend_adapter(backend).sqlglot_dialect)
    sql, capped = apply_row_limit(
        statements[0], row_limit, dialect=get_backend_adapter(backend).sqlglot_dialect
    )
    if export_only and row_limit is not None and not capped:
        from analytics_toolkit.sql.backends.source_schema import (  # noqa: PLC0415 -- validated pure export query.
            strip_query_semicolon,
        )

        source_sql = strip_query_semicolon(statements[0])
        sql = f"SELECT * FROM (\n{source_sql}\n) AS atk_export_result LIMIT {row_limit}"  # noqa: S608 -- validated result query and positive integer cap.
    sql = apply_query_label(sql, query_label)
    sql = get_backend_adapter(backend).prepare_sql(config, sql)
    return ReadSqlOptions(
        connection_key=connection_key,
        backend=backend,
        sql=sql,
        print_queries=print_queries,
        retry_cnt=retry_cnt,
        timeout_increment=timeout_increment,
        query_label=query_label,
        return_metadata=return_metadata,
        output_type=output_type,
        to_excel=to_excel,
        to_csv=to_csv,
        export_only=export_only,
    )


def _validate_export_destination(
    *, export_only: bool, to_csv: str | None, to_excel: str | None
) -> None:
    if not isinstance(export_only, bool):
        message = "export_only must be a boolean."
        raise InvalidSqlInputError(message)
    if export_only and to_csv is None and to_excel is None:
        message = "export_only=True requires to_csv or to_excel."
        raise InvalidSqlInputError(message)
    if export_only:
        from .read_exports import validate_export_path  # noqa: PLC0415 -- optional writer setup.

        validate_export_path(to_csv or to_excel or "", excel=to_excel is not None)


def _maybe_print_query(query: str, print_queries: bool) -> None:
    if print_queries:
        statements = split_statements(query)
        statement_to_print = statements[0] if statements else query.strip()
        time_print(f"Executing query:\n{statement_to_print}")


def _read_backend(  # noqa: PLR0913
    backend: str,
    connection: Any,
    sql: str,
    *,
    print_queries: bool,
    output_type: ReadOutputType,
    action_name: str = "SQL query",
    phase: str | None = None,
) -> pd.DataFrame | ReadColumnResult:
    from .read_compatibility import (  # noqa: PLC0415 -- adapter compatibility dispatch.
        legacy_read,
        uses_legacy_read,
    )

    adapter = get_backend_adapter(backend)
    if uses_legacy_read(adapter, sql):
        return run_timed_query(
            backend,
            lambda: legacy_read(adapter, connection, sql, output_type, print_queries=print_queries),
            action_name=action_name,
            phase=phase,
        )
    _time_print(
        "Reading DataFrame" if output_type == "df" else "Reading column data", backend=backend
    )
    _maybe_print_query(sql, print_queries)
    try:
        result = run_timed_query(
            backend,
            lambda: collect_read_columns(adapter.iter_read_columns(connection, sql), output_type),
            action_name=action_name,
            phase=phase,
        )
    except Exception:
        _time_print(_sql_failure_message(sql), backend=backend)
        raise
    return _dataframe_from_owned_column_result(result) if output_type == "df" else result


def _read_result_row_count(result: pd.DataFrame | ReadColumnResult | ExportedRows) -> int:
    if isinstance(result, ExportedRows):
        return result.count
    if isinstance(result, ReadColumnResult):
        return result.row_count
    return len(result)


def _format_read_output(
    result: pd.DataFrame | ReadColumnResult,
    output_type: ReadOutputType,
) -> Any:
    if isinstance(result, ReadColumnResult):
        from .read_results import format_column_output  # noqa: PLC0415 -- direct output formatting.

        return format_column_output(result, output_type)

    dataframe = (
        dataframe_from_column_result(result)
        if isinstance(result, ReadColumnResult)
        else cast("pd.DataFrame", result)
    )
    if output_type == "scalar":
        if dataframe.shape != (1, 1):
            message = (
                "output_type='scalar' requires exactly one row and one column; "
                f"received shape {dataframe.shape}."
            )
            raise InvalidSqlInputError(message)
        return dataframe.iloc[0, 0]
    if output_type == "list":
        if dataframe.shape[1] != 1:
            message = (
                f"output_type='list' requires exactly one column; received {dataframe.shape[1]}."
            )
            raise InvalidSqlInputError(message)
        return dataframe.iloc[:, 0].tolist()
    return dataframe
