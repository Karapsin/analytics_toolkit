"""Validated replayable HTTP rows without an additional full normalized carrier."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Sequence


def http_rows(
    columns: Sequence[str],
    source: Sequence[Sequence[Any]],
    column_types: dict[str, str] | None,
) -> Sequence[Sequence[Any]]:
    from .insert import normalize_typed_row  # noqa: PLC0415 -- adapter initialization.
    from .row_replay import validated_sequence  # noqa: PLC0415 -- shared row geometry.

    columns = tuple(columns)
    column_types = dict(column_types) if column_types is not None else None
    return validated_sequence(
        source,
        lambda row: normalize_typed_row(columns, row, column_types, native_transport=False),
    )
