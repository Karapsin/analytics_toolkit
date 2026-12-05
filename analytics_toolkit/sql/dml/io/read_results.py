"""Collect only the retained output, without an intermediate full row matrix."""

from __future__ import annotations

import sys
from contextlib import contextmanager
from typing import TYPE_CHECKING, Any

from analytics_toolkit.sql.backends.models import ReadColumnResult
from analytics_toolkit.sql.connection.errors import InvalidSqlInputError
from analytics_toolkit.sql.execution.retry_cleanup import cleanup_preserving_error

if TYPE_CHECKING:
    from collections.abc import Iterator


class _OwnedReadColumnResult(ReadColumnResult):
    """Lists built by this collector may be consumed by the private output formatter."""


_OUTPUT_PAGE_SIZE = 10_000


@contextmanager
def read_batches_scope(batches: Iterator[ReadColumnResult]) -> Iterator[Iterator[ReadColumnResult]]:
    """Close owned generators, without requiring ordinary iterators to expose close()."""
    try:
        yield batches
    finally:
        close = getattr(batches, "close", None)
        if callable(close):
            cleanup_preserving_error(close, error=sys.exc_info()[1], phase="close_read_batches")


def collect_read_columns(batches: Iterator[ReadColumnResult], output_type: str) -> ReadColumnResult:
    names: tuple[str, ...] | None = None
    columns: tuple[list[Any], ...] = ()
    count = 0
    with read_batches_scope(batches):
        for batch in batches:
            if names is None:
                names = batch.column_names
                if output_type == "list" and len(names) != 1:
                    message = (
                        f"output_type='list' requires exactly one column; received {len(names)}."
                    )
                    raise InvalidSqlInputError(message)
                if output_type == "dict" and len(names) != len(set(names)):
                    duplicates = sorted(name for name in set(names) if names.count(name) > 1)
                    message = (
                        "output_type='dict' requires unique column names; "
                        f"duplicates: {duplicates}."
                    )
                    raise InvalidSqlInputError(message)
                columns = tuple([] for _ in names)
            elif names != batch.column_names:
                message = "Column metadata changed while streaming a SQL result."
                raise ValueError(message)
            # Scalar errors retain the original result shape, but never all its values.
            retained = (
                (max(0, 2 - count) if len(names) == 1 else 0)
                if output_type == "scalar"
                else batch.row_count
            )
            for target, source in zip(columns, batch.columns):
                target.extend(source[:retained])
            count += batch.row_count
    return _OwnedReadColumnResult(names or (), columns, count)


def format_column_output(result: ReadColumnResult, output_type: str) -> Any:
    from .dataframes import (  # noqa: PLC0415 -- shared value convention.
        _modern_array,
        dataframe_from_column_result,
    )

    if output_type == "dict":
        duplicates = sorted(
            name for name in set(result.column_names) if result.column_names.count(name) > 1
        )
        if duplicates:
            message = f"output_type='dict' requires unique column names; duplicates: {duplicates}."
            raise InvalidSqlInputError(message)
        return dict(zip(result.column_names, result.columns))
    shape = (result.row_count, len(result.column_names))
    if output_type == "scalar":
        if shape != (1, 1):
            message = (
                "output_type='scalar' requires exactly one row and one column; "
                f"received shape {shape}."
            )
            raise InvalidSqlInputError(message)
        return _modern_array(result.columns[0])[0]
    if output_type == "list":
        if shape[1] != 1:
            message = f"output_type='list' requires exactly one column; received {shape[1]}."
            raise InvalidSqlInputError(message)
        if isinstance(result, _OwnedReadColumnResult):
            return _owned_list_output(result.columns[0])
        return _modern_array(result.columns[0]).tolist()
    return dataframe_from_column_result(result)


def _owned_list_output(values: list[Any]) -> list[Any]:
    """Reuse the retained output list, never constructing a third full representation."""
    from .dataframes import _modern_array  # noqa: PLC0415 -- shared coercion policy.

    if not values:
        return values
    array = _modern_array(values)
    values.clear()
    for start in range(0, len(array), _OUTPUT_PAGE_SIZE):
        # Iterating pandas arrays differs from tolist() for NumPy/nullable scalars.
        values.extend(array[start : start + _OUTPUT_PAGE_SIZE].tolist())
    return values
