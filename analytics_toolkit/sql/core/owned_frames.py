"""Own validated dataframe cells before destination I/O or retry can observe them."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import numpy as np
import pandas as pd

from .prepared_frames import inherit_prepared_payload, remember_owned_frame

if TYPE_CHECKING:
    from collections.abc import Callable, Collection, Sequence


class FrameSnapshotError(ValueError):
    """An uncertifiable client payload must fail before destination mutation."""

    analytics_toolkit_sql_retry_safe = False


def _freeze_cell(value: Any) -> Any:
    from analytics_toolkit.sql.core.exact_values import (  # noqa: PLC0415 -- exact codec imports this compatibility export.
        decode_value,
        encode_value,
    )

    try:
        return decode_value(encode_value(value))
    except (TypeError, ValueError, OverflowError, RuntimeError):
        message = "Cannot freeze an exact owned dataframe payload before destination mutation."
        raise FrameSnapshotError(message) from None


def freeze_dataframe_values(
    frame: pd.DataFrame, *, opaque_columns: Collection[Any] = ()
) -> pd.DataFrame:
    """Snapshot known cells; opaque native values await their owned assignment stage.

    Resolve inferred schema before calling this helper: the returned dataframe
    deliberately uses positional object columns to preserve its exact scalars.
    Exempted cells retain their original objects without invoking copy protocols.
    """
    result = _freeze_dataframe_values(frame, opaque_columns=opaque_columns)
    inherit_prepared_payload(frame, result)
    return result


def _freeze_dataframe_values(
    frame: pd.DataFrame,
    *,
    opaque_columns: Collection[Any] = (),
    conversions: Sequence[Callable[[Any], Any]] | None = None,
) -> pd.DataFrame:
    if conversions is not None and len(conversions) != len(frame.columns):
        message = "Inferred dataframe columns differ from the certified conversion plan."
        raise ValueError(message)
    opaque = set(opaque_columns)
    index = frame.index.copy(deep=True)
    columns = {}
    for position, name in enumerate(frame.columns):
        values = frame.iloc[:, position]
        copied: np.ndarray[Any, np.dtype[np.object_]] = np.empty(len(frame), dtype=object)
        convert = conversions[position] if conversions is not None else None
        for row, value in enumerate(values):
            converted = convert(value) if convert is not None else value
            copied[row] = converted if name in opaque else _freeze_cell(converted)
        columns[position] = pd.Series(copied, index=index, dtype=object, copy=False)
    result = pd.DataFrame(columns, index=index, copy=False)
    result.columns = frame.columns.copy(deep=True)
    remember_owned_frame(result)
    return result


__all__ = ["FrameSnapshotError", "freeze_dataframe_values"]
