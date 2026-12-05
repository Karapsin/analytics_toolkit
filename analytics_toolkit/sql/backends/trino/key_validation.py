"""Owned views of complete schema-typed Trino effective-key identities."""

from __future__ import annotations

from functools import partial
from typing import TYPE_CHECKING, Any

from analytics_toolkit.sql.backends.key_frames import converted_key_column, owned_key_frame

if TYPE_CHECKING:
    from collections.abc import Iterator, Mapping, Sequence

    import pandas as pd


def key_validation_frames(
    df: pd.DataFrame,
    key_columns: Sequence[str] | None,
    schemas: Sequence[Mapping[str, str] | None],
    *,
    destination_timezone: str | None = None,
) -> Iterator[pd.DataFrame]:
    """Compare declared native casts without changing retained input values."""
    if not key_columns:
        return
    seen: set[tuple[tuple[str, str], ...]] = set()
    for schema in schemas:
        types = schema or {}
        columns = tuple(name for name in key_columns if name in types)
        signature = tuple((name, types.get(name, "")) for name in key_columns)
        if not columns or signature in seen:
            continue
        seen.add(signature)
        yield owned_key_frame(
            df,
            key_columns,
            partial(_prepare_key_column, types=types, destination_timezone=destination_timezone),
        )


def _prepare_key_column(
    name: str,
    values: pd.Series,
    *,
    types: Mapping[str, str],
    destination_timezone: str | None,
) -> pd.Series:
    if name not in types:
        return values.copy(deep=True)
    from analytics_toolkit.sql.backends.map_values import (  # noqa: PLC0415 -- recursive destination equality.
        _key_identity,
    )
    from analytics_toolkit.sql.backends.type_resolution import (  # noqa: PLC0415 -- native conversion cycle.
        ResolvedColumn,
    )

    conversion = ResolvedColumn(
        types[name], target_backend="trino", destination_timezone=destination_timezone
    )

    def identity(value: Any) -> Any:
        return _key_identity(
            conversion.convert(value),
            types[name],
            "trino",
            destination_timezone,
            allow_null_components=True,
        )

    return converted_key_column(values, identity)
