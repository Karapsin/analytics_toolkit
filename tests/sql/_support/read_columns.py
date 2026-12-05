"""Names-first column streams for already-owned offline response fixtures."""

from __future__ import annotations

from contextlib import contextmanager
from typing import TYPE_CHECKING, Any

from analytics_toolkit.sql.backends.models import ReadColumnResult

if TYPE_CHECKING:
    from collections.abc import Iterator


@contextmanager
def column_stream(result: Any) -> Iterator[Iterator[ReadColumnResult]]:
    """Model an empty header followed by bounded SDK response blocks."""
    names = tuple(result.column_names)

    def blocks() -> Iterator[ReadColumnResult]:
        yield ReadColumnResult(names, tuple([] for _ in names), 0)
        for start in range(0, result.row_count, 2):
            stop = min(start + 2, result.row_count)
            yield ReadColumnResult(
                names,
                tuple(list(column[start:stop]) for column in result.result_columns),
                stop - start,
            )

    yield blocks()
