"""Validated replayable HTTP rows without an additional full normalized carrier."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Sequence

    from .validation_rows import PreparedRows


def http_rows(
    columns: Sequence[str],
    source: Sequence[Sequence[Any]],
    column_types: dict[str, str] | None,
) -> PreparedRows:
    from .insert import normalize_typed_row  # noqa: PLC0415 -- adapter initialization.
    from .validation_rows import PreparedRows  # noqa: PLC0415 -- shared row geometry.

    columns = tuple(columns)
    column_types = dict(column_types) if column_types is not None else None
    rows = PreparedRows(
        source,
        lambda row: normalize_typed_row(columns, row, column_types, native_transport=False),
    )
    # The previous eager normalizer rejected any invalid tail before submission.
    # Keep that guarantee with a bounded first pass, then replay for SDK blocks.
    for _ in rows:
        pass
    return rows
