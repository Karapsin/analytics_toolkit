"""Read-only ordered dataframe projections without redundant complete copies."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from analytics_toolkit.sql.core.prepared_frames import inherit_prepared_payload

if TYPE_CHECKING:
    from collections.abc import Iterable

    import pandas as pd


def ordered_column_view(frame: pd.DataFrame, columns: Iterable[Any]) -> pd.DataFrame:
    names = list(columns)
    if names == list(frame.columns):
        return frame
    # Construct the ordered read-only projection from existing column buffers.
    import pandas as pd  # noqa: PLC0415 -- consumer already owns dataframe values.

    result = pd.DataFrame(
        {index: frame[name] for index, name in enumerate(names)}, index=frame.index, copy=False
    )
    result.columns = frame.columns.take([frame.columns.get_loc(name) for name in names])
    inherit_prepared_payload(frame, result, projection=True)
    return result
