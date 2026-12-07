from __future__ import annotations

from functools import partial
from typing import Any

from analytics_toolkit import general
from analytics_toolkit.sql.backends.execution_outcome import ExecutionOutcome
from analytics_toolkit.sql.backends.utils import extract_row_count_or_none
from analytics_toolkit.sql.dml.io.execute_sql import (
    _iterate_statements_with_progress,
    _maybe_print_query,
    _split_sql_statements,
)
from analytics_toolkit.sql.execution.query_timing import run_timed_query

from .discarded_results import execute_discarded


def execute_sql(
    self: Any,
    connection: Any,
    sql: str,
    options: dict[str, bool],
) -> Any:
    print_queries = options["print_queries"]
    progress = options["progress"]

    statements = _split_sql_statements(sql)
    general.time_print(f"Executing {len(statements)} statement(s)", backend=self.backend)
    statement: str | None = None
    executed: Any = None
    try:
        for statement in _iterate_statements_with_progress(
            statements,
            self.backend,
            progress=progress,
        ):
            _maybe_print_query(statement, print_queries, split_preview=True)
            executed = run_timed_query(
                self.backend,
                partial(execute_discarded, self, connection, statement),
            )
    except Exception:
        failed_query = statement if statement is not None else sql
        general.time_print(f"Failed SQL:\n{failed_query}", backend=self.backend)
        raise
    return ExecutionOutcome(affected_rows=extract_row_count_or_none(executed))
