"""Reject native statements that cannot fit the frozen server parser budget."""

from __future__ import annotations

from typing import Any

from analytics_toolkit.sql.connection.errors import InvalidSqlInputError
from analytics_toolkit.sql.execution.labels import apply_query_label

_DEFAULT_MAX_QUERY_SIZE = 262144


def require_native_query_size(adapter: Any, query: str, context: dict[str, Any] | None) -> None:
    if adapter.backend != "ch":
        return
    options = context or {}
    configured = options.get("max_query_size", _DEFAULT_MAX_QUERY_SIZE)
    limits = [int(configured)] if int(configured) > 0 else []
    target = options.get("target_max_query_size")
    if target is not None and int(target) > 0:
        limits.append(int(target))
    if limits and len(query.encode("utf-8")) > min(limits):
        message = (
            "Exact native conversion exceeds the selected ClickHouse query-size budget; "
            "use explicit SQL conversion or a sufficient configured max_query_size before writing."
        )
        raise InvalidSqlInputError(message)


def require_native_insert_size(  # noqa: PLR0913 -- actual submitted INSERT includes schema, target and label.
    adapter: Any,
    table: str,
    query: str,
    schema: dict[str, str],
    context: dict[str, Any] | None,
    *,
    query_label: str | None = None,
) -> None:
    if adapter.backend != "ch":
        return
    submitted = apply_query_label(
        adapter.build_insert_from_query_sql(table, query, schema), query_label
    )
    require_native_query_size(adapter, submitted, context)
