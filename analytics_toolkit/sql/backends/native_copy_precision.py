"""Native equivalents of the explicitly permitted timestamp precision truncation."""

from __future__ import annotations

from typing import Any

from .ch.native_source_carrier import nontext_carrier
from .native_copy_context import (
    NativeChildContexts,
    require_nested_text_encoding,
    selected_copy_context,
)
from .native_copy_families import copy_value
from .native_copy_replay import native_copy_json_replay
from .native_copy_source import native_copy_source
from .native_copy_temporal import timestamp_copy
from .native_copy_types import copy_sql
from .native_nested_copy import native_nested_copy
from .native_text_dispatch import native_text_copy_expression
from .native_tuple_fields import tuple_mapping_source


def native_copy_expression(  # noqa: PLR0913 -- explicit SQL leaves bind recursive native policies.
    adapter: Any,
    column: str,
    source_type: str,
    target_type: str,
    *,
    context: dict[str, Any] | None = None,
    source_sql: str | None = None,
) -> str:
    original = adapter.quote_identifier(column) if source_sql is None else source_sql
    context = selected_copy_context(adapter.backend, original, context)
    encoded = native_copy_json_replay(adapter, original, source_type, target_type, context=context)
    if encoded is None:
        encoded = native_text_copy_expression(
            adapter, original, source_type, target_type, context=context
        )
    if encoded is not None:
        return encoded
    require_nested_text_encoding(adapter, column, source_type, target_type, context)
    children = NativeChildContexts(adapter.backend, original, context)
    nested = native_nested_copy(
        adapter,
        original,
        source_type,
        target_type,
        convert=lambda value, source, target: native_copy_expression(
            adapter, column, source, target, context=children.get(value), source_sql=value
        ),
        prove=lambda _value, _source, _target: "TRUE",
        bind=children.bind,
        mapping_source=adapter.backend == "ch" and tuple_mapping_source(context),
        context=context,
    )
    if nested is not None:
        return nested[0]
    original_type = source_type
    source_type, source = native_copy_source(
        adapter, column, source_type, context=context, source_sql=original
    )
    carrier = None
    if adapter.backend == "ch":
        carrier = nontext_carrier(original, original_type, target_type, context)
        if carrier is not None:
            source_type, source = "String", carrier[0]
    value = copy_value(adapter, column, source_type, target_type, source_sql=source)
    if carrier is not None:
        value = f"if(isNull({original}), NULL, {value if value is not None else source})"
    if value is not None:
        return copy_sql(adapter.backend, value)
    temporal = timestamp_copy(adapter, source, source_type, target_type)
    return copy_sql(adapter.backend, source if temporal is None else temporal)
