"""Construct independent key-validation columns without intermediate row lists."""

from __future__ import annotations

from itertools import islice
from typing import TYPE_CHECKING, Any

import numpy as np
import pandas as pd

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence


def converted_key_column(
    source: pd.Series,
    convert: Callable[[Any], Any],
    *,
    copy_unchanged: bool = True,
    object_dtype: bool = False,
) -> pd.Series:
    """Convert each cell once and allocate object storage only after a change."""
    owned: np.ndarray[Any, np.dtype[np.object_]] | None = None
    for position, value in enumerate(source):
        identity = convert(value)
        if owned is None and identity is not value:
            owned = np.empty(len(source), dtype=object)
            for prefix, original in enumerate(islice(source, position)):
                owned[prefix] = original
        if owned is not None:
            owned[position] = identity
    if owned is None:
        if object_dtype:
            return source.astype(object, copy=copy_unchanged)
        return source.copy(deep=True) if copy_unchanged else source
    return pd.Series(owned, index=source.index, name=source.name, dtype=object, copy=False)


def owned_key_frame(
    source: pd.DataFrame,
    names: Sequence[str],
    prepare_column: Callable[[str, pd.Series], pd.Series],
) -> pd.DataFrame:
    """Keep final key buffers independent while avoiding a second frame copy."""
    index = source.index.copy(deep=True)
    columns = {}
    for position, name in enumerate(names):
        column = prepare_column(name, source[name])
        column.index = index
        columns[position] = column
    result = pd.DataFrame(columns, index=index, copy=False)
    result.columns = source.columns.take([source.columns.get_loc(name) for name in names])
    return result
