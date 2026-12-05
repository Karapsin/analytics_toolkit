"""Locate text conversions inside paired native source/destination schemas."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from analytics_toolkit.sql.backends.native_text_dispatch import TEXT_COPY_TARGETS
from analytics_toolkit.sql.backends.native_tuple_fields import (
    tuple_conversion_fields,
    tuple_mapping_source,
)
from analytics_toolkit.sql.backends.nested_types import nested_descriptor
from analytics_toolkit.sql.backends.type_resolution import parse_native_type

from .storage_types import logical_storage_type

if TYPE_CHECKING:
    from collections.abc import Callable


def text_source_context(name: str, context: dict[str, Any] | None) -> dict[str, Any]:
    """Select the physical column's decoder policy before entering containers."""
    options = context or {}
    selected = options.get("source_columns", {}).get(name)
    return options if selected is None else {**options, **selected}


def _pairs(
    source: str,
    target: str,
    context: dict[str, Any] | None,
    *,
    include_admission: bool,
) -> tuple[str, list[tuple[int, str, str]]]:
    source_kind, sources = nested_descriptor(source)
    target_kind, targets = nested_descriptor(target)
    compatible = source_kind == target_kind or {source_kind, target_kind} <= {"tuple", "row"}
    if not source_kind or not compatible or len(sources) != len(targets):
        return "", []
    positional = [
        (index, left, right)
        for index, ((_, left), (_, right)) in enumerate(zip(sources, targets), start=1)
    ]
    if source_kind not in {"tuple", "row"}:
        return source_kind, positional
    selected = tuple_conversion_fields(source, target, mapping_source=tuple_mapping_source(context))
    # Old profiles validate in positional order, then dictionary conversion
    # selects by target name. Admission may therefore need both source views.
    if include_admission:
        selected.extend(item for item in positional if item not in selected)
    return source_kind, selected


def text_conversion_uses(
    source_type: str,
    target_type: str,
    source_matches: Callable[[str], bool],
    context: dict[str, Any] | None = None,
) -> bool:
    """Report relevant descendants, retaining metadata-only schema traversal."""
    source = logical_storage_type(parse_native_type(source_type).base.original)
    target = logical_storage_type(parse_native_type(target_type).base.original)
    if parse_native_type(target).base.name in TEXT_COPY_TARGETS:
        return source_matches(source)
    _kind, pairs = _pairs(source, target, context, include_admission=True)
    return any(
        text_conversion_uses(left, right, source_matches, context) for _index, left, right in pairs
    )


def text_conversion_paths(
    source_type: str,
    target_type: str,
    path: tuple[Any, ...] = (),
    context: dict[str, Any] | None = None,
) -> tuple[tuple[Any, ...], ...]:
    """Keep rich-JSON text policy scoped to values actually converted to text."""
    source = logical_storage_type(parse_native_type(source_type).base.original)
    target = logical_storage_type(parse_native_type(target_type).base.original)
    if parse_native_type(target).base.name in TEXT_COPY_TARGETS:
        return (path,)
    source_kind, pairs = _pairs(source, target, context, include_admission=False)
    paths: list[tuple[Any, ...]] = []
    for index, left, right in pairs:
        token: tuple[Any, ...]
        if source_kind == "array":
            token = ("array",)
        elif source_kind == "map":
            token = ("mapkey" if index == 1 else "mapvalue",)
        else:
            token = ("tuple", index)
        paths.extend(text_conversion_paths(left, right, (*path, *token), context))
    return tuple(paths)
