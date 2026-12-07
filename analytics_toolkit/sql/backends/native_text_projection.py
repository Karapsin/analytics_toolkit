"""Make native text and temporal source snapshots independent of storage precision."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from analytics_toolkit.sql.connection.errors import InvalidSqlInputError

from .native_copy_precision import native_copy_expression
from .native_copy_validation import native_copy_condition
from .native_text_dispatch import (
    TEXT_COPY_TARGETS,
    native_text_copy_condition,
    native_text_copy_expression,
)
from .nested_types import nested_descriptor
from .trino.native_temporal_wire import (
    restore_expression,
    wire_expression,
    wire_validation_condition,
)
from .type_resolution import parse_native_type


@dataclass(frozen=True)
class NativeTextProjection:
    query: str
    storage_types: dict[str, str]
    encoded_columns: tuple[str, ...]
    validity_columns: dict[str, str]
    wire_columns: tuple[str, ...] = ()
    converted_types: dict[str, str] = field(default_factory=dict)


def _prepare_children(source: str, target: str) -> bool:
    """Select child conversions that must happen before connector persistence."""
    if parse_native_type(source).base.name == "unknown":
        return True
    kind, sources = nested_descriptor(source)
    target_kind, targets = nested_descriptor(target)
    if not kind or kind != target_kind or len(sources) != len(targets):
        return False
    return any(
        parse_native_type(destination).base.name in TEXT_COPY_TARGETS
        or _prepare_children(native, destination)
        for (_name, native), (_target_name, destination) in zip(sources, targets)
    )


def _validity_flag(reserved: set[str], index: int) -> str:
    name = f"_atk_source_valid_{index}"
    while name.casefold() in reserved:
        name += "_"
    reserved.add(name.casefold())
    return name


def _wire_validity(
    expression: str | None, value: str, logical: str, condition: str | None
) -> str | None:
    if expression is None:
        return condition
    wire_valid = wire_validation_condition(value, logical)
    return (
        f"({condition} AND {wire_valid})" if condition and wire_valid else wire_valid or condition
    )


def preproject_native_text(
    adapter: Any,
    source_query: str,
    source_types: dict[str, str],
    target_types: dict[str, str],
    *,
    context: dict[str, Any] | None = None,
) -> NativeTextProjection:
    """Encode against original Trino types before a connector can narrow them.

    The input SELECT occurs once. Every result remains server-side; only this
    metadata plan is returned to Python. Original source types remain caller-owned.
    """
    if adapter.backend != "trino":
        return NativeTextProjection(source_query, dict(source_types), (), {})
    storage = dict(source_types)
    encoded: list[str] = []
    wires: list[str] = []
    valid: dict[str, str] = {}
    selections: list[str] = []
    flags: list[str] = []
    converted_types: dict[str, str] = {}
    reserved = {name.casefold() for name in {*source_types, *target_types}}
    for name, native in source_types.items():
        quoted = adapter.quote_identifier(name)
        selected = f"native_source.{quoted}"
        target = target_types.get(name, native)
        raw = bool((context or {}).get("_native_raw_replay"))
        text = not raw and parse_native_type(target).base.name in TEXT_COPY_TARGETS
        prepared = not raw and _prepare_children(native, target)
        logical = target if prepared else native
        value = (
            native_copy_expression(
                adapter, name, native, target, context=context, source_sql=selected
            )
            if prepared
            else selected
        )
        expression = (
            native_text_copy_expression(adapter, selected, native, target, context=context)
            if text
            else wire_expression(value, logical)
        )
        condition = (
            None if raw else native_text_copy_condition(adapter, selected, native, context=context)
        )
        if prepared:
            converted_types[name] = target
            conversion = native_copy_condition(
                adapter, name, native, target, context=context, source_sql=selected
            )
            condition = f"({condition} AND {conversion})" if condition else conversion
        condition = _wire_validity(expression, value, logical, condition)
        if expression is None and text:
            message = "Exact native text conversion is unavailable for the source codec."
            raise InvalidSqlInputError(message)
        if condition is not None and condition != "TRUE":
            condition = (
                f"CASE WHEN {selected} IS NULL THEN TRUE "
                f"WHEN ({condition}) THEN TRUE ELSE FALSE END"
            )
            flag = _validity_flag(reserved, len(valid))
            valid[name] = flag
            storage[flag] = "BOOLEAN"
            flags.append(f"({condition}) AS {adapter.quote_identifier(flag)}")
            if expression is not None:
                expression = f"IF({condition}, {expression}, CAST(NULL AS VARCHAR))"
            else:
                value = f"IF({condition}, {value}, CAST(NULL AS {logical}))"
        if expression is not None:
            storage[name] = "VARCHAR"
            (encoded if text else wires).append(name)
            selections.append(f"CAST({expression} AS VARCHAR) AS {quoted}")
        else:
            storage[name] = logical
            selections.append(
                f"CAST({value} AS {logical}) AS {quoted}" if prepared else f"{value} AS {quoted}"
            )
    if not encoded and not wires and not valid and not converted_types:
        return NativeTextProjection(source_query, storage, (), valid)
    query = "SELECT " + ", ".join([*selections, *flags])
    query += f" FROM ({source_query}) AS native_source"
    return NativeTextProjection(
        query, storage, tuple(encoded), valid, tuple(wires), converted_types
    )


def restore_native_wire_query(
    adapter: Any,
    source_query: str,
    source_types: dict[str, str],
    wire_columns: tuple[str, ...],
) -> str:
    """Restore native expressions from an owned VARCHAR snapshot after flag checks."""
    if not wire_columns:
        return source_query
    selected: list[str] = []
    for name, native in source_types.items():
        quoted = adapter.quote_identifier(name)
        value = f"native_wire.{quoted}"
        restored = restore_expression(value, native) if name in wire_columns else value
        if restored is None:
            message = "The native source snapshot has no temporal restoration policy."
            raise InvalidSqlInputError(message)
        selected.append(f"{restored} AS {quoted}")
    projection = ", ".join(selected)
    return f"SELECT {projection} FROM ({source_query}) AS native_wire"  # noqa: S608 -- quoted columns and caller-owned SQL.
