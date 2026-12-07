"""Validate requested-to-existing schema conversions without a temporary frame."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from analytics_toolkit.sql.backends.native_values import (
    requires_native_assignment,
    scalar_profile_preparer,
)

from .dataframe_views import ordered_column_view
from .json_values import prepare_json_dataframe
from .type_validation import (
    _schema_value,
    _validated_dataframe_profiles,
    _validated_values_profile,
    convert_dataframe_schema,
    validate_dataframe_columns,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Collection, Mapping

    import pandas as pd

    from analytics_toolkit.sql.backends.value_profiles import ColumnProfile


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
    names = [
        str(name)
        for name in frame.columns
        if str(name) not in exclude_columns
        and not requires_native_assignment(final_schema[str(name)], backend)
    ]
    incoming = ordered_column_view(frame, names)
    converted, _ = convert_dataframe_schema(
        incoming, requested_schema, backend, destination_timezone=destination_timezone
    )
    scalar_preparer = scalar_profile_preparer(backend)
    if scalar_preparer is not None:
        return _prepared_profiles(
            converted,
            requested_schema,
            final_schema,
            destination_timezone,
            backend,
            scalar_preparer,
        )
    # Reuse the requested outgoing buffers, then prepare physical destination
    # carriers (notably TIME and nested TIME) before inspecting their families.
    prepared = prepare_json_dataframe(converted, final_schema, backend)
    return _validated_dataframe_profiles(
        prepared if prepared is not None else converted,
        final_schema,
        backend,
        allow_timestamp_precision_loss=False,
        destination_timezone=destination_timezone,
    )


def _prepared_profiles(  # noqa: PLR0913 -- backend policy and both schema authorities travel together.
    frame: pd.DataFrame,
    requested_schema: Mapping[str, str],
    final_schema: Mapping[str, str],
    destination_timezone: str | None,
    backend: str,
    prepare_scalar: Callable[[Any, str], Any],
) -> dict[str, ColumnProfile]:
    profiles = {}
    for name in frame.columns:
        native = final_schema[str(name)]
        values = frame[name]

        def prepared(values: pd.Series = values, native: str = native) -> Any:
            return (
                _schema_value(prepare_scalar(value, native), native, backend) for value in values
            )

        profiles[str(name)] = _validated_values_profile(
            prepared,
            native,
            backend,
            allow_timestamp_precision_loss=False,
            destination_timezone=destination_timezone,
            already_converted=requested_schema[str(name)] == native,
        )
    return profiles
