"""Make native text and temporal source snapshots independent of storage precision."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from analytics_toolkit.sql.connection.errors import InvalidSqlInputError

from .native_text_dispatch import (
    TEXT_COPY_TARGETS,
    native_text_copy_condition,
    native_text_copy_expression,
)
from .trino.native_temporal_wire import restore_expression, wire_expression
from .type_resolution import parse_native_type


@dataclass(frozen=True)
class NativeTextProjection:
    query: str
    storage_types: dict[str, str]
    encoded_columns: tuple[str, ...]
    validity_columns: dict[str, str]
    wire_columns: tuple[str, ...] = ()


def _validity_flag(reserved: set[str], index: int) -> str:
    name = f"_atk_source_valid_{index}"
    while name.casefold() in reserved:
        name += "_"
    reserved.add(name.casefold())
    return name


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
    reserved = {name.casefold() for name in {*source_types, *target_types}}
    for name, native in source_types.items():
        quoted = adapter.quote_identifier(name)
        selected = f"native_source.{quoted}"
        target = target_types.get(name, native)
        raw = bool((context or {}).get("_native_raw_replay"))
        text = not raw and parse_native_type(target).base.name in TEXT_COPY_TARGETS
        expression = (
            native_text_copy_expression(adapter, selected, native, target, context=context)
            if text
            else wire_expression(selected, native)
        )
        if expression is None:
            if text:
                message = "Exact native text conversion is unavailable for the source codec."
                raise InvalidSqlInputError(message)
            selections.append(f"{selected} AS {quoted}")
            continue
        condition = (
            None if raw else native_text_copy_condition(adapter, selected, native, context=context)
        )
        if condition is not None and condition != "TRUE":
            condition = (
                f"CASE WHEN {selected} IS NULL THEN TRUE "
                f"WHEN ({condition}) THEN TRUE ELSE FALSE END"
            )
            flag = _validity_flag(reserved, len(valid))
            valid[name] = flag
            storage[flag] = "BOOLEAN"
            flags.append(f"({condition}) AS {adapter.quote_identifier(flag)}")
            expression = f"IF({condition}, {expression}, CAST(NULL AS VARCHAR))"
        storage[name] = "VARCHAR"
        (encoded if text else wires).append(name)
        selections.append(f"CAST({expression} AS VARCHAR) AS {quoted}")
    if not encoded and not wires:
        return NativeTextProjection(source_query, storage, (), valid)
    query = "SELECT " + ", ".join([*selections, *flags])
    query += f" FROM ({source_query}) AS native_source"
    return NativeTextProjection(query, storage, tuple(encoded), valid, tuple(wires))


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
