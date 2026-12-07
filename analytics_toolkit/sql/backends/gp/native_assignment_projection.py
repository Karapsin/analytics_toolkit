"""Apply decoded policies to known siblings while certifying opaque assignments in SQL."""

from __future__ import annotations

from typing import Any

from analytics_toolkit.sql.backends.native_copy_precision import native_copy_expression
from analytics_toolkit.sql.backends.native_values import requires_native_assignment


def native_assignment_query(
    adapter: Any,
    table: str,
    source_types: dict[str, str],
    target_types: dict[str, str],
    *,
    context: dict[str, Any] | None = None,
) -> str:
    projections = []
    for name, target in target_types.items():
        quoted = adapter.quote_identifier(name)
        value = (
            quoted
            if requires_native_assignment(target, adapter.backend)
            else native_copy_expression(adapter, name, source_types[name], target, context=context)
        )
        projections.append(f"{value} AS {quoted}")
    return f"SELECT {', '.join(projections)} FROM {table}"  # noqa: S608 -- quoted owned stage and structurally selected conversion expressions.
