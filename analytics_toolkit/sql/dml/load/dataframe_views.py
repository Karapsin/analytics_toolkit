"""Read-only ordered dataframe projections without redundant complete copies."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Iterable

    import pandas as pd


def ordered_column_view(frame: pd.DataFrame, columns: Iterable[Any]) -> pd.DataFrame:
    names = list(columns)
    return frame if names == list(frame.columns) else frame.loc[:, names]
