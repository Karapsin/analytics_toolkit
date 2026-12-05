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
from .native_nested_copy import native_nested_copy
from .native_text_dispatch import native_text_copy_expression
from .native_tuple_fields import tuple_mapping_source
from .type_resolution import is_timestamp_type, parse_native_type, timestamp_scale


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
        return value
    if not (
        is_timestamp_type(source_type)
        and is_timestamp_type(target_type)
        and parse_native_type(source_type).base.name == parse_native_type(target_type).base.name
    ):
        return source
    scale = timestamp_scale(target_type)
    if scale >= timestamp_scale(source_type):
        return source
    return _TRUNCATORS[adapter.backend](source, source_type, target_type, scale)


def _gp(source: str, source_type: str, _target_type: str, scale: int) -> str:
    pattern = f"([.][0-9]{{{scale}}})[0-9]+" if scale else "[.][0-9]+"
    replacement = "E'\\\\1'" if scale else "''"
    return (
        f"CAST(regexp_replace(CAST({source} AS VARCHAR), '{pattern}', {replacement}) "
        f"AS {source_type})"
    )


def _trino(source: str, source_type: str, _target_type: str, scale: int) -> str:
    pattern = f"([.][0-9]{{{scale}}})[0-9]+" if scale else "[.][0-9]+"
    replacement = "'$1'" if scale else "''"
    aware = parse_native_type(source_type).base.name == "timestamp with time zone"
    clock = f"at_timezone({source}, 'UTC')" if aware else source
    truncated = (
        f"CAST(regexp_replace(CAST({clock} AS VARCHAR), '{pattern}', {replacement}) "
        f"AS {source_type})"
    )
    # Trino VARCHAR includes the zone name without its offset. UTC avoids an
    # ambiguous local fold; restoring the zone retains the value's zone key.
    return f"at_timezone({truncated}, timezone({source}))" if aware else truncated


def _ch(source: str, source_type: str, _target_type: str, scale: int) -> str:
    # CH rescaling uses signed C++ division (towards zero), whereas the public
    # temporal policy floors negative ticks. UTC calendar truncation also avoids
    # reparsing an ambiguous local clock value on a daylight-saving fold.
    pattern = f"([.][0-9]{{{scale}}})[0-9]+" if scale else "[.][0-9]+"
    replacement = "'\\\\1'" if scale else "''"
    base = parse_native_type(source_type).base
    utc_type = source_type.replace(
        base.original, f"DateTime64({timestamp_scale(source_type)}, 'UTC')"
    )
    return (
        f"CAST(replaceRegexpAll(toString({source}, 'UTC'), '{pattern}', {replacement}) "
        f"AS {utc_type})"
    )


_TRUNCATORS = {"gp": _gp, "trino": _trino, "ch": _ch}
