"""Validate requested-to-existing schema conversions without a temporary frame."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from analytics_toolkit.sql.backends.native_values import requires_native_assignment

from .type_validation import (
    _binding_resolution,
    _schema_value,
    _validated_values_profile,
    validate_dataframe_columns,
)

if TYPE_CHECKING:
    from collections.abc import Collection, Iterator, Mapping

    import pandas as pd

    from analytics_toolkit.sql.backends.value_profiles import ColumnProfile
    from analytics_toolkit.sql.core.type_resolution import ResolvedColumn


def profile_converted_dataframe(  # noqa: PLR0913 -- both schema authorities plus existing validation context are explicit.
    frame: pd.DataFrame,
    requested_schema: Mapping[str, str],
    final_schema: Mapping[str, str],
    backend: str,
    *,
    exclude_columns: Collection[str] = (),
    destination_timezone: str | None = None,
) -> dict[str, ColumnProfile]:
    """Scan all selected values, retaining profile facts rather than converted rows."""
    validate_dataframe_columns(frame, requested_schema)
    validate_dataframe_columns(frame, final_schema)
    profiles = {}
    for index, label in enumerate(frame.columns):
        name = str(label)
        native = final_schema[name]
        if name in exclude_columns or requires_native_assignment(native, backend):
            continue
        requested = requested_schema[name]
        values = frame.iloc[:, index]
        resolution = _binding_resolution(
            values, requested, backend, destination_timezone=destination_timezone
        )

        def converted_values(
            values: pd.Series = values,
            resolution: ResolvedColumn = resolution,
            requested: str = requested,
            native: str = native,
        ) -> Iterator[Any]:
            for value in values:
                converted = resolution.convert(_schema_value(value, requested, backend))
                yield _schema_value(converted, native, backend)

        profiles[name] = _validated_values_profile(
            converted_values,
            native,
            backend,
            allow_timestamp_precision_loss=False,
            destination_timezone=destination_timezone,
        )
    return profiles
