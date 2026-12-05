"""Profile complete dataframe columns before destination mutation."""

from __future__ import annotations

from collections import Counter
from decimal import Decimal
from numbers import Integral, Real
from typing import TYPE_CHECKING, Any

import numpy as np
import pandas as pd

from analytics_toolkit.sql.backends import get_backend_adapter
from analytics_toolkit.sql.backends.conversion_profiles import validate_converted_rows
from analytics_toolkit.sql.backends.native_values import (
    normalize_authoritative_value,
    pending_native_assignment,
)
from analytics_toolkit.sql.core.exact_values import unwrap_enum
from analytics_toolkit.sql.core.type_resolution import (
    ColumnProfile,
    ResolvedColumn,
    decimal_domain,
    integer_domain,
    parse_native_type,
    validate_profile,
)

from .json_values import prepare_json_dataframe

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Mapping


def validate_dataframe_columns(
    df: pd.DataFrame, schema: Mapping[str, str] | None = None
) -> list[str]:
    """Require unique SQL names and a type for every incoming column."""
    names = [str(name) for name in df.columns]
    duplicates = [name for name, count in Counter(names).items() if count > 1]
    if duplicates:
        message = "Incoming column(s) resolve to duplicate SQL names: " + ", ".join(duplicates)
        raise ValueError(message)
    if schema is not None:
        missing = [name for name in names if name not in schema]
        if missing:
            message = "Incoming column(s) have no authoritative SQL type: " + ", ".join(missing)
            raise ValueError(message)
    return names


def normalize_dataframe_columns(df: pd.DataFrame) -> pd.DataFrame:
    """Copy only when SQL names need normalization; preserve caller labels."""
    names = validate_dataframe_columns(df)
    if all(isinstance(name, str) for name in df.columns):
        return df
    normalized = df.copy(deep=False)
    normalized.columns = names
    return normalized


def _schema_value(value: Any, target_type: str, backend: str | None = None) -> Any:
    value = unwrap_enum(value)
    adapter = get_backend_adapter(backend) if backend is not None else None
    if adapter is not None:
        target_type = adapter.canonical_native_type(target_type)
        value = normalize_authoritative_value(value, target_type, backend or "")
    # Caller-requested numeric schemas have historically accepted float inputs.
    # Validate the deliberate conversion rather than changing inferred types.
    if isinstance(value, Real) and not isinstance(value, Integral):
        native = parse_native_type(target_type)
        if decimal_domain(target_type) is not None or (
            adapter is not None
            and adapter.accepts_unparameterized_decimal_floats
            and native.base.name in {"numeric", "decimal"}
        ):
            return Decimal(str(value))
        if integer_domain(target_type) is not None and float(value).is_integer():
            return int(float(value))
    return value


def validate_dataframe_schema(
    df: pd.DataFrame,
    schema: Mapping[str, str],
    backend: str,
    *,
    allow_timestamp_precision_loss: bool = True,
    destination_timezone: str | None = None,
) -> None:
    _validated_dataframe_profiles(
        df,
        schema,
        backend,
        allow_timestamp_precision_loss=allow_timestamp_precision_loss,
        destination_timezone=destination_timezone,
    )


def _validated_dataframe_profiles(
    df: pd.DataFrame,
    schema: Mapping[str, str],
    backend: str,
    *,
    allow_timestamp_precision_loss: bool = True,
    destination_timezone: str | None = None,
) -> dict[str, ColumnProfile]:
    """Return facts about certified outgoing cells without retaining private values."""
    validate_dataframe_columns(df, schema)
    prepared = prepare_json_dataframe(df, schema, backend)
    if prepared is not None:
        df = prepared
    profiles = {}
    for index, name in enumerate(df.columns):
        native_type = schema[str(name)]
        values = df.iloc[:, index]

        def schema_values(
            values: pd.Series = values, native_type: str = native_type
        ) -> Iterable[Any]:
            return (_schema_value(value, native_type, backend) for value in values)

        profiles[str(name)] = _validated_values_profile(
            schema_values,
            native_type,
            backend,
            allow_timestamp_precision_loss=allow_timestamp_precision_loss,
            destination_timezone=destination_timezone,
        )
    return profiles


def _validated_values_profile(
    values: Callable[[], Iterable[Any]],
    native_type: str,
    backend: str,
    *,
    allow_timestamp_precision_loss: bool,
    destination_timezone: str | None,
) -> ColumnProfile:
    canonical = get_backend_adapter(backend).canonical_native_type(native_type)
    profile = ColumnProfile(
        native_type=canonical,
        source_backend=backend,
        destination_timezone=destination_timezone,
        temporal_type=canonical,
    )
    for value in values():
        profile.add(value)
    resolution = _profile_binding_resolution(
        profile,
        native_type,
        backend,
        destination_timezone=destination_timezone,
        allow_timestamp_precision_loss=allow_timestamp_precision_loss,
    )
    if not resolution.native_assignment_required:
        validate_profile(
            profile,
            native_type,
            backend,
            allow_timestamp_precision_loss=allow_timestamp_precision_loss,
            destination_timezone=destination_timezone,
        )
    return validate_converted_rows(
        ((value,) for value in values()),
        [resolution],
        backend=backend,
        destination_timezone=destination_timezone,
    )[0]


def convert_dataframe_schema(
    df: pd.DataFrame,
    schema: Mapping[str, str],
    backend: str | None = None,
    *,
    destination_timezone: str | None = None,
) -> tuple[pd.DataFrame, list[dict[str, Any]]]:
    validate_dataframe_columns(df, schema)
    columns = {}
    metadata = []
    for index, name in enumerate(df.columns):
        native_type = schema[str(name)]
        resolution = _binding_resolution(
            df.iloc[:, index],
            native_type,
            backend or "",
            destination_timezone=destination_timezone,
        )
        values: np.ndarray[Any, np.dtype[np.object_]] = np.empty(len(df), dtype=object)
        for row, value in enumerate(df.iloc[:, index]):
            values[row] = resolution.convert(_schema_value(value, native_type, backend))
        columns[index] = pd.Series(values, index=df.index, dtype=object, copy=False)
        metadata.append({"column": str(name), **resolution.metadata()})
    result = pd.DataFrame(columns, index=df.index, copy=False)
    result.columns = df.columns
    result.index = df.index
    return result, metadata


def _binding_resolution(
    values: Any,
    native_type: str,
    backend: str,
    *,
    destination_timezone: str | None,
    allow_timestamp_precision_loss: bool = True,
) -> ResolvedColumn:
    profile = ColumnProfile(
        native_type=native_type,
        source_backend=backend,
        destination_timezone=destination_timezone,
        temporal_type=native_type,
    )
    for value in values:
        profile.add(_schema_value(value, native_type, backend))
    return _profile_binding_resolution(
        profile,
        native_type,
        backend,
        destination_timezone=destination_timezone,
        allow_timestamp_precision_loss=allow_timestamp_precision_loss,
    )


def _profile_binding_resolution(
    profile: ColumnProfile,
    native_type: str,
    backend: str,
    *,
    destination_timezone: str | None,
    allow_timestamp_precision_loss: bool = True,
) -> ResolvedColumn:
    pending = pending_native_assignment(
        profile,
        native_type,
        backend,
        allow_timestamp_precision_loss=allow_timestamp_precision_loss,
        destination_timezone=destination_timezone,
    )
    return ResolvedColumn(
        native_type,
        certified_input_count=0 if pending else profile.count,
        target_backend=backend,
        destination_timezone=destination_timezone,
        native_assignment_required=pending,
        native_assignment_precision_loss=allow_timestamp_precision_loss,
        reason="native_assignment_pending" if pending else "native",
    )
