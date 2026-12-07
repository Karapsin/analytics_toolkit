from __future__ import annotations

from decimal import Decimal
from numbers import Integral
from typing import TYPE_CHECKING, Any

import numpy as np
import pandas as pd

from analytics_toolkit.sql.backends.models import ReadColumnResult

if TYPE_CHECKING:
    from collections.abc import Sequence

_INT64_MIN = -(2**63)
_INT64_MAX = 2**63 - 1
_UINT64_MAX = 2**64 - 1


def column_result_from_rows(
    column_names: Sequence[str],
    rows: Sequence[Sequence[Any]],
) -> ReadColumnResult:
    """Preserve DBAPI scalars in positional, duplicate-name-safe columns."""
    names = tuple(str(name) for name in column_names)
    columns: tuple[list[Any], ...] = tuple([] for _ in names)
    for row in rows:
        for column, value in zip(columns, row):
            column.append(value)
    return ReadColumnResult(
        column_names=names,
        columns=columns,
        row_count=len(rows),
    )


def dataframe_from_column_result(result: ReadColumnResult) -> pd.DataFrame:
    """Build a dataframe without routing nullable integers through float64."""
    if not result.column_names:
        return pd.DataFrame(index=pd.RangeIndex(result.row_count))
    arrays = {index: _modern_array(column) for index, column in enumerate(result.columns)}
    dataframe = pd.DataFrame(arrays, copy=False)
    dataframe.columns = list(result.column_names)
    return dataframe


def _dataframe_from_owned_column_result(result: ReadColumnResult) -> pd.DataFrame:
    """Consume collector-owned lists column by column, releasing raw vectors promptly."""
    if not result.column_names:
        return pd.DataFrame(index=pd.RangeIndex(result.row_count))
    arrays = {}
    for index, column in enumerate(result.columns):
        arrays[index] = _modern_array(column)
        column.clear()
    dataframe = pd.DataFrame(arrays, copy=False)
    dataframe.columns = list(result.column_names)
    return dataframe


def dataframe_from_columns(
    column_names: Sequence[str],
    columns: Sequence[Sequence[Any]],
    *,
    row_count: int,
) -> pd.DataFrame:
    if not column_names:
        return pd.DataFrame(index=pd.RangeIndex(row_count))
    arrays = {index: _modern_array(column) for index, column in enumerate(columns)}
    dataframe = pd.DataFrame(arrays, copy=False)
    dataframe.columns = [str(name) for name in column_names]
    return dataframe


def _modern_array(values: Sequence[Any]) -> Any:
    dtype = _modern_dtype(values)
    if dtype == "object":
        return _object_array(values)
    if dtype is not None:
        return pd.array(values, dtype=dtype)
    try:
        return pd.array(values)
    except (OverflowError, TypeError, ValueError):
        return _object_array(values)


def _modern_dtype(values: Sequence[Any]) -> str | None:
    """Infer exact integral/object policies without constructing a value buffer."""
    from analytics_toolkit.sql.backends.native_scalars import (  # noqa: PLC0415 -- decoded carrier identity is established after registry initialization.
        ExactArray,
        ExactInterval,
        JsonDocument,
    )
    from analytics_toolkit.sql.core.exact_values import (  # noqa: PLC0415 -- avoid registry cycle.
        ExactClock,
        ExactTemporal,
        is_native_float_nan,
    )

    opaque_types = (
        Decimal,
        ExactTemporal,
        ExactClock,
        ExactArray,
        ExactInterval,
        JsonDocument,
        list,
        tuple,
        dict,
        bytes,
        bytearray,
        memoryview,
    )
    if len(values) == 0:
        return "object"
    minimum: int | None = None
    maximum: int | None = None
    integers_only = True
    for value in values:
        if value is None or value is pd.NA or value is pd.NaT:
            continue
        if is_native_float_nan(value) or isinstance(value, opaque_types):
            return "object"
        if isinstance(value, Integral) and not isinstance(value, (bool, np.timedelta64)):
            integer = int(value)
            minimum = integer if minimum is None else min(minimum, integer)
            maximum = integer if maximum is None else max(maximum, integer)
        else:
            integers_only = False
    if integers_only and minimum is not None and maximum is not None:
        dtype = (
            "Int64"
            if minimum >= _INT64_MIN and maximum <= _INT64_MAX
            else "UInt64"
            if minimum >= 0 and maximum <= _UINT64_MAX
            else None
        )
        return dtype if dtype is not None else "object"
    return None


def _object_array(values: Sequence[Any]) -> Any:
    """Keep nested backend values opaque to NumPy's array protocol discovery."""
    objects: np.ndarray[Any, np.dtype[np.object_]] = np.empty(len(values), dtype=object)
    for index, value in enumerate(values):
        objects[index] = value
    return pd.array(objects, dtype=object, copy=False)


__all__ = [
    "column_result_from_rows",
    "dataframe_from_column_result",
    "dataframe_from_columns",
]
