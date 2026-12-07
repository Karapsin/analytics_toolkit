"""Collect only the retained output, without an intermediate full row matrix."""

from __future__ import annotations

import sys
from contextlib import contextmanager
from numbers import Integral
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
    shape_error: str | None = None
    with read_batches_scope(batches):
        for batch in batches:
            validate_read_batch(batch)
            if names is None:
                names = batch.column_names
                if output_type == "list" and len(names) != 1:
                    shape_error = (
                        f"output_type='list' requires exactly one column; received {len(names)}."
                    )
                if output_type == "dict" and len(names) != len(set(names)):
                    duplicates = sorted(name for name in set(names) if names.count(name) > 1)
                    shape_error = (
                        "output_type='dict' requires unique column names; "
                        f"duplicates: {duplicates}."
                    )
                columns = tuple([] for _ in names)
            elif names != batch.column_names:
                message = "Column metadata changed while streaming a SQL result."
                raise ValueError(message)
            # Scalar errors retain the original result shape, but never all its values.
            retained = (
                0
                if shape_error is not None
                else (
                    (max(0, 2 - count) if len(names) == 1 else 0)
                    if output_type == "scalar"
                    else batch.row_count
                )
            )
            for target, source in zip(columns, batch.columns):
                target.extend(source[:retained])
            count += batch.row_count
    if shape_error is not None:
        raise InvalidSqlInputError(shape_error)
    return _OwnedReadColumnResult(names or (), columns, count)


def validate_read_batch(batch: ReadColumnResult) -> None:
    if (
        isinstance(batch.row_count, bool)
        or not isinstance(batch.row_count, Integral)
        or batch.row_count < 0
        or len(batch.columns) != len(batch.column_names)
        or any(len(column) != batch.row_count for column in batch.columns)
    ):
        message = "SQL result batch has inconsistent column lengths or row count."
        raise ValueError(message)


def format_column_output(result: ReadColumnResult, output_type: str) -> Any:
    from .dataframes import (  # noqa: PLC0415 -- shared value convention.
        _modern_array,
        dataframe_from_column_result,
    )

    if not isinstance(result, _OwnedReadColumnResult):
        validate_read_batch(result)
    if output_type == "dict":
        duplicates = sorted(
            name for name in set(result.column_names) if result.column_names.count(name) > 1
        )
        if duplicates:
            message = f"output_type='dict' requires unique column names; duplicates: {duplicates}."
            raise InvalidSqlInputError(message)
        columns = (
            result.columns
            if isinstance(result, _OwnedReadColumnResult)
            else tuple(list(column) for column in result.columns)
        )
        return dict(zip(result.column_names, columns))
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
    import pandas as pd  # noqa: PLC0415 -- bounded typed list normalization.

    from .dataframes import _modern_dtype  # noqa: PLC0415 -- shared coercion policy.

    if not values:
        return values
    dtype = _modern_dtype(values)
    if dtype is None:
        dtype = _bounded_list_dtype(values)
    if dtype == "object":
        return values
    for start in range(0, len(values), _OUTPUT_PAGE_SIZE):
        stop = min(start + _OUTPUT_PAGE_SIZE, len(values))
        values[start:stop] = pd.array(values[start:stop], dtype=dtype).tolist()
    return values


def _bounded_list_dtype(values: list[Any]) -> Any:
    from pandas.core.dtypes.cast import (  # noqa: PLC0415 -- pandas dtype promotion without whole-input array.
        find_common_type,
    )

    from analytics_toolkit.sql.core.exact_values import (  # noqa: PLC0415 -- shared missing-value policy.
        is_null,
    )

    from .dataframes import _modern_array  # noqa: PLC0415 -- existing array inference policy.

    dtype: Any = None
    missing: dict[type[Any], Any] = {}
    representatives: dict[type[Any], Any] = {}
    for start in range(0, len(values), _OUTPUT_PAGE_SIZE):
        present = []
        for value in values[start : start + _OUTPUT_PAGE_SIZE]:
            if is_null(value):
                missing.setdefault(type(value), value)
            else:
                present.append(value)
                representatives.setdefault(type(value), value)
        if present:
            page_dtype = _modern_array(present).dtype
            dtype = page_dtype if dtype is None else find_common_type([dtype, page_dtype])
            if dtype == "object":
                return dtype
    if dtype is None:
        return _modern_array(list(missing.values())).dtype
    if dtype.kind not in {"M", "m"}:
        return _modern_array([*representatives.values(), *missing.values()]).dtype
    return dtype
