"""Select declared JSON-to-JSON replay leaves in paired native schemas."""

from __future__ import annotations

from typing import Any

from analytics_toolkit.sql.backends.type_resolution import parse_native_type

from .native_text_scope import _pairs, text_source_context
from .storage_types import logical_storage_type


def replay_json_paths(
    source_type: str,
    target_type: str,
    path: tuple[Any, ...] = (),
    context: dict[str, Any] | None = None,
) -> tuple[tuple[Any, ...], ...]:
    """Return source metadata paths; callers select the historical decoded route."""
    source = logical_storage_type(parse_native_type(source_type).base.original)
    target = logical_storage_type(parse_native_type(target_type).base.original)
    if parse_native_type(source).base.name == parse_native_type(target).base.name == "json":
        return (path,)
    kind, pairs = _pairs(source, target, context, include_admission=True)
    found: list[tuple[Any, ...]] = []
    for index, left, right in pairs:
        if kind == "array":
            token: tuple[Any, ...] = ("array",)
        elif kind == "map":
            token = ("mapkey" if index == 1 else "mapvalue",)
        else:
            token = ("tuple", index)
        for selected in replay_json_paths(left, right, (*path, *token), context):
            if selected not in found:
                found.append(selected)
    return tuple(found)


def replay_json_columns(
    source_types: dict[str, str],
    target_types: dict[str, str],
    context: dict[str, Any] | None = None,
) -> set[str]:
    """Select only columns with paired JSON replay leaves, without reading rows."""
    return {
        name
        for name, source in source_types.items()
        if name in target_types
        and replay_json_paths(
            source, target_types[name], (name,), text_source_context(name, context)
        )
    }
