"""Certify native timestamp storage using server-side width predicates only."""

from __future__ import annotations

from contextlib import suppress
from typing import TYPE_CHECKING, Any

from analytics_toolkit.sql.backends.nested_types import nested_descriptor
from analytics_toolkit.sql.execution.cancellation import raise_if_cancelled

from .timestamp_bounds import timestamp_type
from .timestamp_capabilities import (
    _MICROSECOND_PRECISION,
    _NANOSECOND_PRECISION,
    _NS_MAX,
    _NS_MIN,
    TrinoTimestampCapabilityError,
    _require_timestamp_storage_receipt,
    _validate_iceberg_nanos,
    require_timestamp_capabilities,
    timestamp_capability_options,
)

if TYPE_CHECKING:
    from collections.abc import Mapping

    from analytics_toolkit.sql.backends.value_profiles import ColumnProfile


def native_timestamp_storage_unrestricted(
    connection: Any,
    schema: Mapping[str, str],
    *,
    table: str,
    cache: dict[str, Any],
    properties: Mapping[str, Any] | None = None,
) -> bool:
    """Allow direct copying only when metadata proves unrestricted storage.

    Restricted or unavailable proof requires the ordinary owned checkpoint and
    aggregate validation. No source SQL or source values are read here.
    """
    raise_if_cancelled()
    if not timestamp_capability_options(schema):
        return True
    receipt = None
    # Metadata failures are an absence of proof. Cancellation remains a
    # BaseException; also check the scope after driver cancellation errors.
    with suppress(Exception):
        receipt = _require_timestamp_storage_receipt(
            connection, table, schema, cache, creating=True, properties=properties
        )
    raise_if_cancelled()
    return receipt is not None and receipt.get("timestamp_storage") == "trino-native"


def _require_planned_storage_layout(  # noqa: PLR0913 -- selected declaration, source facts and planned storage authority.
    connection: Any,
    schema: Mapping[str, str],
    table: str,
    cache: dict[str, Any],
    properties: Mapping[str, Any] | None,
    profiles: Mapping[str, ColumnProfile],
) -> None:
    """Reject a known unsupported planned DDL before replacing a live target."""
    try:
        receipt = _require_timestamp_storage_receipt(
            connection, table, schema, cache, creating=True, properties=properties
        )
    except TrinoTimestampCapabilityError as exc:
        raise_if_cancelled()
        # Known non-Iceberg connectors may store values within signed64 nanos;
        # missing connector metadata cannot establish the planned DDL policy.
        if exc.native_ddl_invalid or exc.native_connector is None:
            raise
        return
    except Exception:
        raise_if_cancelled()
        raise
    raise_if_cancelled()
    if receipt["connector"] == "iceberg":
        _validate_iceberg_nanos(schema, profiles)


def require_native_timestamp_storage(  # noqa: PLR0913 -- explicit existing storage authority inputs.
    adapter: Any,
    connection: Any,
    source_query: str,
    schema: Mapping[str, str],
    *,
    table: str,
    cache: dict[str, Any],
    creating: bool,
    properties: Mapping[str, Any] | None = None,
    query_label: str | None = None,
) -> dict[str, Any] | None:
    """Apply existing connector policy before persisting converted timestamps.

    ``source_query`` must select the converted target values from an owned frozen
    checkpoint. Precision truncation and timezone conversion therefore precede
    this check. Only aggregate counts and connector metadata reach Python.
    Width-only profiles below are proof inputs, never observed source extrema.
    """
    profiles = {}
    for name, native in schema.items():
        expression = f"CAST(native_storage.{adapter.quote_identifier(name)} AS {native})"
        profile, conditions = _profile_conditions(expression, native)
        profiles[name] = profile
        for leaf, condition in conditions:
            query = f"SELECT 1 FROM ({source_query}) AS native_storage WHERE {condition}"  # noqa: S608 -- owned frozen query and structurally rendered metadata.
            if adapter.count_source_rows(connection, query, query_label=query_label):
                # The existing capability validator only needs to know whether
                # any value is outside signed64 nanos, not its payload/extrema.
                leaf.minimum_timestamp_ns = leaf.maximum_timestamp_ns = _NS_MAX + 1
    if (
        creating
        and timestamp_capability_options(schema)
        and not timestamp_capability_options(schema, profiles)
    ):
        _require_planned_storage_layout(connection, schema, table, cache, properties, profiles)
    return require_timestamp_capabilities(
        connection, table, schema, profiles, cache, creating=creating, properties=properties
    )


def _boundary(ticks: int, *, aware: bool) -> str:
    from analytics_toolkit.sql.core.exact_values import (  # noqa: PLC0415 -- exact calendar formatting after backend initialization.
        ExactTemporal,
    )

    wall = ExactTemporal(ticks, _NANOSECOND_PRECISION, wall_time=True).isoformat().replace("T", " ")
    return "TIMESTAMP '" + wall + (" UTC" if aware else "") + "'"


def _profile_conditions(
    expression: str, native: str, depth: int = 0
) -> tuple[ColumnProfile, list[tuple[ColumnProfile, str]]]:
    from analytics_toolkit.sql.backends.value_profiles import (  # noqa: PLC0415 -- profile/backend initialization cycle.
        ColumnProfile,
    )

    profile = ColumnProfile(native_type=native, source_backend="trino")
    spec = timestamp_type(native)
    if spec is not None:
        precision, aware = spec
        if precision <= _MICROSECOND_PRECISION:
            return profile, []
        lower, upper = _boundary(_NS_MIN, aware=aware), _boundary(_NS_MAX, aware=aware)
        condition = f"({expression} < {lower} OR {expression} > {upper})"
        return profile, [(profile, condition)]
    kind, fields = nested_descriptor(native)
    conditions: list[tuple[ColumnProfile, str]] = []
    variable = f"_atk_storage_{depth}"
    for index, (_name, child) in enumerate(fields):
        child_expression = f"({expression})[{index + 1}]" if kind == "row" else variable
        child_profile, child_conditions = _profile_conditions(child_expression, child, depth + 1)
        profile.children.append(child_profile)
        for leaf, condition in child_conditions:
            wrapped = condition
            if kind in {"array", "map"}:
                values = expression
                if kind == "map":
                    values = f"{'map_keys' if index == 0 else 'map_values'}({expression})"
                wrapped = f"any_match({values}, {variable} -> {condition})"
            conditions.append((leaf, wrapped))
    return profile, conditions
