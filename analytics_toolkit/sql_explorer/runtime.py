from __future__ import annotations

from dataclasses import dataclass, field, replace
from time import monotonic, sleep
from typing import TYPE_CHECKING, Literal, cast
from uuid import uuid4

import pandas as pd

from analytics_toolkit import sql
from analytics_toolkit.sql.backends import get_backend_adapter
from analytics_toolkit.sql.backends.pure_queries import is_pure_result_query
from analytics_toolkit.sql.connection.config import get_connections_file_path
from analytics_toolkit.sql.execution.cancellation import (
    AsyncSqlCancelled,
    SqlCancellationScope,
    activate_cancellation_scope,
    cancel_scope_queries,
    current_cancellation_scope,
)

from .create_table import CreateTablePlan
from .errors import SqlExplorerConfigurationError
from .journal import QueryJournal
from .metadata_context import journal_context
from .settings import (
    DEFAULT_RUN_BINDING,
    ExplorerSettings,
    load_local_settings,
    load_settings,
    normalize_run_binding,
    save_settings,
)
from .statements import (
    DISPLAY_ROW_LIMIT,
    FETCH_ROW_LIMIT,
    ExecutionRoute,
    ExplorerExecutionPlan,
    build_execution_plan,
)

if TYPE_CHECKING:
    from pathlib import Path

_CANCEL_LOOKUP_ATTEMPTS = 5
_CANCEL_LOOKUP_DELAY_SECONDS = 0.1
QueryState = Literal[
    "ready",
    "running",
    "cancelling",
    "completed",
    "failed",
    "cancelled",
]


@dataclass(frozen=True)
class DatabaseSelection:
    connection_key: str
    backend: str


@dataclass(frozen=True)
class ExplorerRunResult:
    route: ExecutionRoute
    dataframe: pd.DataFrame | None
    displayed_rows: int
    total_rows: int | None
    truncated: bool
    status: str


@dataclass(frozen=True)
class ExplorerExportState:
    plan: ExplorerExecutionPlan
    dataframe: pd.DataFrame | None
    truncated: bool
    database: DatabaseSelection | None = None


@dataclass(frozen=True)
class ExplorerCancelResult:
    matched_queries: int
    cancelled_queries: int
    status: str


@dataclass(frozen=True)
class ExplorerQueryState:
    label: str
    route: ExecutionRoute
    started_at: float
    finished_at: float | None
    state: QueryState

    @property
    def elapsed_seconds(self) -> float:
        finished_at = monotonic() if self.finished_at is None else self.finished_at
        return max(0.0, finished_at - self.started_at)


@dataclass
class ExplorerCancellationRequest:
    label: str
    scope: SqlCancellationScope
    database: DatabaseSelection
    kind: str
    started_at: float = field(default_factory=monotonic)
    started: bool = False


def format_duration(seconds: float) -> str:
    total = max(0, int(seconds))
    hours, remainder = divmod(total, 3600)
    minutes, secs = divmod(remainder, 60)
    parts: list[str] = []
    if hours:
        parts.append(f"{hours} hour{'s' if hours != 1 else ''}")
    if minutes:
        parts.append(f"{minutes} minute{'s' if minutes != 1 else ''}")
    if secs or not parts:
        parts.append(f"{secs} second{'s' if secs != 1 else ''}")
    return " ".join(parts)


class ExplorerSession:
    def __init__(self, db_key: str, *, settings_path: Path | None = None) -> None:
        self.database = validate_database(db_key)
        self.explorer_state_dir = get_connections_file_path().parent / ".sql_explorer"
        self.journal = QueryJournal(self.explorer_state_dir)
        loaded = (
            load_settings(settings_path)
            if settings_path is not None
            else load_local_settings(self.explorer_state_dir / "settings.json")
        )
        self.settings = loaded.settings
        self.settings_warning = loaded.warning
        self.settings_path = settings_path or self.explorer_state_dir / "settings.json"
        self.active_query_label: str | None = None
        self.active_query: ExplorerQueryState | None = None
        self.last_query: ExplorerQueryState | None = None
        self._cancellation_requested_for: str | None = None
        self._active_database: DatabaseSelection | None = None
        self._export_state: ExplorerExportState | None = None
        self._operation: ExplorerCancellationRequest | None = None

    def fork(self) -> ExplorerSession:
        """Create an idle tab session with the current database and settings."""
        child = object.__new__(ExplorerSession)
        child.__dict__.update(
            settings=self.settings,
            settings_warning=None,
            settings_path=self.settings_path,
            explorer_state_dir=self.explorer_state_dir,
            journal=self.journal,
            database=self.database,
            active_query_label=None,
            active_query=None,
            last_query=None,
            _cancellation_requested_for=None,
            _active_database=None,
            _export_state=None,
            _operation=None,
        )
        return child

    def switch_database(self, db_key: str) -> DatabaseSelection:
        self.database = validate_database(db_key)
        self._export_state = None
        return self.database

    def database_keys(self) -> tuple[str, ...]:
        """List valid configured keys without opening database connections."""
        return tuple(
            result.connection_key
            for result in sql.validate_connections(connect=False)
            if result.valid and result.backend is not None
        )

    def set_run_binding(self, value: str) -> ExplorerSettings:
        binding = (
            DEFAULT_RUN_BINDING
            if value.strip().lower() == "reset"
            else normalize_run_binding(value)
        )
        self.settings = replace(self.settings, run_binding=binding)
        save_settings(self.settings, self.settings_path)
        return self.settings

    def set_confirmation(self, *, enabled: bool) -> ExplorerSettings:
        self.settings = replace(self.settings, confirm_mutations=bool(enabled))
        save_settings(self.settings, self.settings_path)
        return self.settings

    def plan(self, sql_text: str) -> ExplorerExecutionPlan:
        return build_execution_plan(sql_text, self.database.backend)

    def execute(
        self,
        plan: ExplorerExecutionPlan,
        *,
        database: DatabaseSelection | None = None,
    ) -> ExplorerRunResult:
        selected = database or self.database
        with self.journal.action(
            selected.connection_key,
            selected.backend,
            "create_table" if isinstance(plan, CreateTablePlan) else "user",
            user_sql=plan.user_sql,
            source_file=plan.source_file,
            context={
                **(plan.options if isinstance(plan, CreateTablePlan) else {}),
                "metadata": journal_context(selected.connection_key),
            },
        ) as action:
            try:
                return self._execute(plan, database=selected)
            except BaseException:
                if self.last_query is not None and self.last_query.state == "cancelled":
                    # The driver may signal cancellation with its ordinary error type.
                    action.record["cancelled"] = True
                raise

    def _execute(
        self,
        plan: ExplorerExecutionPlan,
        *,
        database: DatabaseSelection | None = None,
    ) -> ExplorerRunResult:
        self._export_state = None
        operation_database = database or self.database
        operation = self._begin_operation("run", plan.route, operation_database)
        query_label = operation.label
        started_at = operation.started_at
        try:
            with activate_cancellation_scope(operation.scope):
                operation.scope.raise_if_cancelled()
                result = self._invoke_operation(plan, operation_database, query_label)
                run_result, export_dataframe = self._build_run_result(plan, result)
        except BaseException as exc:
            final_state: QueryState = (
                "cancelled"
                if isinstance(exc, AsyncSqlCancelled)
                or self._cancellation_requested_for == query_label
                else "failed"
            )
            self.last_query = ExplorerQueryState(
                query_label,
                plan.route,
                started_at,
                monotonic(),
                final_state,
            )
            raise
        else:
            self.last_query = ExplorerQueryState(
                query_label, plan.route, started_at, monotonic(), "completed"
            )
        finally:
            if self.active_query_label == query_label:
                self.active_query_label = None
            if self.active_query and self.active_query.label == query_label:
                self.active_query = None
            if self._cancellation_requested_for == query_label:
                self._cancellation_requested_for = None
            if self.active_query_label is None:
                self._active_database = None
            if self._operation is operation:
                self._operation = None
        if run_result.dataframe is not None:
            self._export_state = ExplorerExportState(
                plan,
                export_dataframe,
                run_result.truncated,
                operation_database,
            )
        return run_result

    @staticmethod
    def _invoke_operation(
        plan: ExplorerExecutionPlan,
        operation_database: DatabaseSelection,
        query_label: str,
    ) -> object:
        common_options = {
            "retry_cnt": 1,
            "timeout_increment": 0,
            "query_label": query_label,
            "return_metadata": True,
        }
        if isinstance(plan, CreateTablePlan):
            return sql.create_table(
                db_key=operation_database.connection_key,
                **plan.options,
                query_label=query_label,
                return_metadata=True,
            )
        if plan.route is ExecutionRoute.READ:
            return sql.read(
                operation_database.connection_key,
                plan.full_execution_sql,
                row_limit=FETCH_ROW_LIMIT,
                **common_options,
            )
        if plan.route is ExecutionRoute.EXECUTE_READ:
            return sql.execute_read(
                operation_database.connection_key,
                plan.full_execution_sql,
                row_limit=FETCH_ROW_LIMIT,
                **common_options,
            )
        return sql.execute(
            operation_database.connection_key,
            plan.execution_sql,
            **common_options,
        )

    def export_state(self) -> ExplorerExportState:
        if self._export_state is None:
            raise _missing_export_result_error()
        return self._export_state

    def export_dataframe(self) -> pd.DataFrame:
        state = self.export_state()
        if state.dataframe is not None:
            return state.dataframe.copy()
        return cast("pd.DataFrame", self._export_result(state))

    def export_to_file(self, path: Path, *, output_format: Literal["csv", "excel"]) -> None:
        """Stream eligible uncached reads; retain cached and command export semantics."""
        state = self.export_state()
        selected = state.database or self.database
        streaming = (
            state.dataframe is None
            and state.plan.route is ExecutionRoute.READ
            and is_pure_result_query(
                state.plan.full_execution_sql,
                get_backend_adapter(selected.backend).sqlglot_dialect,
            )
        )
        if streaming:
            self._export_result(state, file_output=(path, output_format))
            return
        dataframe = self.export_dataframe()
        if output_format == "excel":
            dataframe.to_excel(path, index=False)
        else:
            dataframe.to_csv(path, index=False)

    def _export_result(
        self,
        state: ExplorerExportState,
        *,
        file_output: tuple[Path, Literal["csv", "excel"]] | None = None,
    ) -> pd.DataFrame | None:
        selected = state.database or self.database
        with self.journal.action(
            selected.connection_key,
            selected.backend,
            "export",
            user_sql=state.plan.user_sql,
            source_file=state.plan.source_file,
            context={"metadata": journal_context(selected.connection_key)},
        ) as action:
            try:
                return self._export_dataframe(state=state, file_output=file_output)
            except BaseException:
                if self.last_query is not None and self.last_query.state == "cancelled":
                    action.record["cancelled"] = True
                raise

    def _export_dataframe(
        self,
        *,
        state: ExplorerExportState | None = None,
        file_output: tuple[Path, Literal["csv", "excel"]] | None = None,
    ) -> pd.DataFrame | None:
        state = state or self.export_state()

        plan = state.plan
        operation_database = state.database or self.database
        operation = self._begin_operation("export", plan.route, operation_database)
        query_label = operation.label
        started_at = operation.started_at
        try:
            with activate_cancellation_scope(operation.scope):
                operation.scope.raise_if_cancelled()
                dataframe = self._invoke_export_operation(
                    plan, operation_database, query_label, file_output
                )
        except BaseException as exc:
            final_state: QueryState = (
                "cancelled"
                if isinstance(exc, AsyncSqlCancelled)
                or self._cancellation_requested_for == query_label
                else "failed"
            )
            self.last_query = ExplorerQueryState(
                query_label, plan.route, started_at, monotonic(), final_state
            )
            raise
        else:
            self.last_query = ExplorerQueryState(
                query_label, plan.route, started_at, monotonic(), "completed"
            )
        finally:
            if self.active_query_label == query_label:
                self.active_query_label = None
            if self.active_query and self.active_query.label == query_label:
                self.active_query = None
            if self._cancellation_requested_for == query_label:
                self._cancellation_requested_for = None
            if self.active_query_label is None:
                self._active_database = None
            if self._operation is operation:
                self._operation = None
        return dataframe

    @staticmethod
    def _invoke_export_operation(
        plan: ExplorerExecutionPlan,
        operation_database: DatabaseSelection,
        query_label: str,
        file_output: tuple[Path, Literal["csv", "excel"]] | None,
    ) -> pd.DataFrame | None:
        common_options = {
            "retry_cnt": 1,
            "timeout_increment": 0,
            "query_label": query_label,
            "return_metadata": True,
        }
        if file_output is not None:
            path, output_format = file_output
            sql.read(
                operation_database.connection_key,
                plan.full_execution_sql,
                **common_options,
                export_only=True,
                **{"to_excel" if output_format == "excel" else "to_csv": str(path)},
            )
            return None
        if plan.route is ExecutionRoute.READ:
            result = sql.read(
                operation_database.connection_key, plan.full_execution_sql, **common_options
            )
        else:
            result = sql.execute_read(
                operation_database.connection_key, plan.full_execution_sql, **common_options
            )
        return ExplorerSession._result_dataframe(result)

    @staticmethod
    def _result_dataframe(result: object) -> pd.DataFrame:
        dataframe = getattr(result, "data", result)
        if not isinstance(dataframe, pd.DataFrame):
            message = "Result-producing SQL did not return a dataframe."
            raise TypeError(message)
        return dataframe

    @staticmethod
    def _build_run_result(
        plan: ExplorerExecutionPlan,
        result: object,
    ) -> tuple[ExplorerRunResult, pd.DataFrame | None]:
        if plan.returns_rows:
            dataframe = ExplorerSession._result_dataframe(result)
            raw_rows = len(dataframe)
            truncated = raw_rows > DISPLAY_ROW_LIMIT
            displayed = dataframe.head(DISPLAY_ROW_LIMIT).copy()
            total_rows = None if truncated and plan.server_limited else raw_rows
            if truncated and total_rows is None:
                status = f"Showing the first {DISPLAY_ROW_LIMIT} rows; more rows are available."
            elif truncated:
                status = f"Showing the first {DISPLAY_ROW_LIMIT} of {total_rows:,} rows."
            else:
                status = f"Returned {raw_rows:,} row(s)."
            return (
                ExplorerRunResult(
                    route=plan.route,
                    dataframe=displayed,
                    displayed_rows=len(displayed),
                    total_rows=total_rows,
                    truncated=truncated,
                    status=status,
                ),
                None if truncated and plan.server_limited else dataframe.copy(),
            )

        return (
            ExplorerRunResult(
                route=plan.route,
                dataframe=None,
                displayed_rows=0,
                total_rows=None,
                truncated=False,
                status=(
                    f"Table creation completed: {plan.options['table_name']}."
                    if isinstance(plan, CreateTablePlan)
                    else f"Executed {plan.statement_count} statement(s) successfully."
                ),
            ),
            None,
        )

    def prepare_operation(
        self, kind: str, route: ExecutionRoute, database: DatabaseSelection
    ) -> ExplorerCancellationRequest:
        label = f"sql_explorer {kind}={uuid4().hex}"
        operation = ExplorerCancellationRequest(
            label, SqlCancellationScope(current_cancellation_scope()), database, kind
        )
        self._operation = operation
        self.active_query_label = label
        self.active_query = ExplorerQueryState(label, route, operation.started_at, None, "running")
        self._active_database = database
        self._cancellation_requested_for = None
        return operation

    def _begin_operation(
        self, kind: str, route: ExecutionRoute, database: DatabaseSelection
    ) -> ExplorerCancellationRequest:
        operation = self._operation
        if (
            operation is None
            or operation.started
            or operation.kind != kind
            or operation.database != database
        ):
            operation = self.prepare_operation(kind, route, database)
        operation.started = True
        return operation

    def capture_cancel_request(self) -> ExplorerCancellationRequest | None:
        operation = self._operation
        if operation is not None:
            operation.scope.request_cancel()
            self._cancellation_requested_for = operation.label
            if self.active_query is not None and self.active_query.label == operation.label:
                self.active_query = replace(self.active_query, state="cancelling")
        return operation

    def cancel_active(
        self, request: ExplorerCancellationRequest | None = None
    ) -> ExplorerCancelResult:
        request = request or self.capture_cancel_request()
        if request is not None:
            selected = request.database
            with self.journal.action(selected.connection_key, selected.backend, "cancel"):
                cancel_scope_queries(request.scope)
                result = self._cancel_active(
                    query_label=request.label, database=selected, restore_running=False
                )
                return (
                    result
                    if result.matched_queries
                    else ExplorerCancelResult(
                        0, 0, "Cancellation requested for the explorer operation."
                    )
                )
        selected = self._active_database or self.database
        if self.active_query_label is None:
            return ExplorerCancelResult(0, 0, "No active explorer query was found.")
        with self.journal.action(selected.connection_key, selected.backend, "cancel"):
            return self._cancel_active()

    def _cancel_active(
        self,
        *,
        query_label: str | None = None,
        database: DatabaseSelection | None = None,
        restore_running: bool = True,
    ) -> ExplorerCancelResult:
        query_label = query_label or self.active_query_label
        if self.active_query is not None and self.active_query.label == query_label:
            self.active_query = replace(self.active_query, state="cancelling")

        database = database or self._active_database or self.database
        query_ids: list[int | str] = []
        for attempt in range(_CANCEL_LOOKUP_ATTEMPTS):  # pragma: no branch
            running = sql.show_queries(
                database.connection_key,
                state="active",
                retry_cnt=1,
                timeout_increment=0,
                query_label=f"sql_explorer cancel_lookup={uuid4().hex}",
            )
            if "query" in running and "query_id" in running:
                matches = (
                    running["query"]
                    .fillna("")
                    .astype(str)
                    .str.contains(
                        query_label,
                        regex=False,
                    )
                )
                query_ids = running.loc[matches, "query_id"].tolist()
            if query_ids or attempt == _CANCEL_LOOKUP_ATTEMPTS - 1:
                break
            sleep(_CANCEL_LOOKUP_DELAY_SECONDS)

        if not query_ids:
            self._restore_running_state(query_label, restore_running=restore_running)
            return ExplorerCancelResult(
                0,
                0,
                "The active explorer query finished or was not visible; nothing was cancelled.",
            )

        if self.active_query_label == query_label:
            self._cancellation_requested_for = query_label
        try:
            cancelled = sql.cancel_queries(
                database.connection_key,
                query_ids,
                retry_cnt=1,
                timeout_increment=0,
                query_label=f"sql_explorer cancel={uuid4().hex}",
            )
        except BaseException:
            if self._cancellation_requested_for == query_label:
                self._cancellation_requested_for = None
            self._restore_running_state(query_label, restore_running=restore_running)
            raise
        cancelled_count = sum(
            bool(getattr(row, "cancelled", False) or getattr(row, "terminated", False))
            for row in cancelled.itertuples(index=False)
        )
        return ExplorerCancelResult(
            matched_queries=len(query_ids),
            cancelled_queries=cancelled_count,
            status=(
                f"Cancellation requested for {cancelled_count} of "
                f"{len(query_ids)} matching query(s)."
            ),
        )

    def _restore_running_state(self, query_label: str | None, *, restore_running: bool) -> None:
        if (
            restore_running
            and self.active_query is not None
            and self.active_query.label == query_label
        ):
            self.active_query = replace(self.active_query, state="running")


def _missing_export_result_error() -> SqlExplorerConfigurationError:
    return SqlExplorerConfigurationError("Run a row-producing query before exporting.")


def validate_database(db_key: str) -> DatabaseSelection:
    results = sql.validate_connections([db_key], connect=False)
    if not results:
        message = f"SQL connection {db_key!r} was not found."
        raise SqlExplorerConfigurationError(message)
    result = results[0]
    if not result.valid or result.backend is None:
        details = f": {result.error}" if result.error else ""
        message = f"SQL connection {result.connection_key!r} is invalid{details}"
        raise SqlExplorerConfigurationError(message)
    return DatabaseSelection(result.connection_key, result.backend)


__all__ = [
    "DatabaseSelection",
    "ExplorerCancelResult",
    "ExplorerExportState",
    "ExplorerQueryState",
    "ExplorerRunResult",
    "ExplorerSession",
    "QueryState",
    "format_duration",
    "validate_database",
]
