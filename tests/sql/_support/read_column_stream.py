"""Names-first column batches for operation-boundary read fakes."""

from __future__ import annotations

from typing import TYPE_CHECKING

from analytics_toolkit.sql.backends.models import ReadColumnResult

if TYPE_CHECKING:
    from collections.abc import Iterator

    import pandas as pd


def frame_column_stream(frame: pd.DataFrame) -> Iterator[ReadColumnResult]:
    names = tuple(str(name) for name in frame.columns)
    yield ReadColumnResult(names, tuple([] for _ in names), 0)
    if len(frame):
        yield ReadColumnResult(
            names,
            tuple(frame.iloc[:, index].tolist() for index in range(len(names))),
            len(frame),
        )
