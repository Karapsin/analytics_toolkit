"""Prove database-native conversions without transferring source row payloads."""

from __future__ import annotations

from typing import Any

from analytics_toolkit.sql.backends.type_resolution import declared_domain_fits
from analytics_toolkit.sql.connection.errors import InvalidSqlInputError

from .ch.native_source_carrier import nontext_carrier, string_carrier
from .ch.value_validation import _permits_null
from .native_copy_context import (
    NativeChildContexts,
    require_nested_text_encoding,
    selected_copy_context,
)
from .native_copy_families import copy_condition
from .native_copy_precision import native_copy_expression
from .native_copy_replay import append_native_replay_settings, native_copy_json_replay
from .native_copy_source import native_copy_source
from .native_nested_copy import native_nested_copy
from .native_text_dispatch import native_text_copy_condition, native_text_copy_expression
from .native_tuple_fields import tuple_mapping_source
from .type_resolution import parse_native_type


def validate_native_copy(  # noqa: PLR0913 -- native input, output and aggregate connection boundary.
    adapter: Any,
    connection: Any,
    table: str,
    source_types: dict[str, str],
    target_types: dict[str, str],
    *,
    query_label: str | None = None,
    context: dict[str, Any] | None = None,
) -> None:
    """Prove native assignments preserve the declared conversion policy.

    A positive native assignment acknowledgement alone is insufficient: engines
    can round, truncate or wrap explicit casts. Only aggregate counts leave the
    database. Unsupported native equality/casts fail before live publication.
    """
    for name, target_type in target_types.items():
        source_type = source_types[name]
        equal = native_copy_condition(adapter, name, source_type, target_type, context=context)
        if equal == "TRUE":
            continue
        source = native_copy_expression(adapter, name, source_type, target_type, context=context)
        # CASE treats an unknown comparison as an unproved value, never as a pass.
        query = f"SELECT {source} FROM {table} WHERE CASE WHEN {equal} THEN 0 ELSE 1 END = 1"  # noqa: S608 -- quoted metadata identifiers and validated native types.
        query = append_native_replay_settings(adapter, query, context)
        failures = adapter.count_source_rows(connection, query, query_label=query_label)
        if failures:
            message = f"Native query conversion is not lossless for column {name!r}."
            raise InvalidSqlInputError(message)


def native_copy_condition(  # noqa: PLR0913 -- explicit SQL leaves bind recursive native policies.
    adapter: Any,
    column: str,
    source_type: str,
    target_type: str,
    *,
    context: dict[str, Any] | None = None,
    source_sql: str | None = None,
) -> str:
    """Compile scalar or recursively nested policy proof for one source value."""
    original = adapter.quote_identifier(column) if source_sql is None else source_sql
    context = selected_copy_context(adapter.backend, original, context)
    replay = native_copy_json_replay(adapter, original, source_type, target_type, context=context)
    if replay is not None:
        nullable = _permits_null(target_type)
        valid = f"isValidJSON(toJSONString({replay}))"
        return (
            f"({replay} IS NULL OR {valid})" if nullable else f"({replay} IS NOT NULL AND {valid})"
        )
    effective, view = native_copy_source(
        adapter, column, source_type, context=context, source_sql=original
    )
    decoded_null_view = view
    encoded = native_text_copy_expression(
        adapter, original, source_type, target_type, context=context
    )
    nested = None
    if encoded is None:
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
            prove=lambda value, source, target: native_copy_condition(
                adapter, column, source, target, context=children.get(value), source_sql=value
            ),
            bind=children.bind,
            mapping_source=adapter.backend == "ch" and tuple_mapping_source(context),
        )
    if nested is not None:
        return nested[1]
    carrier = (
        nontext_carrier(original, source_type, target_type, context)
        if adapter.backend == "ch"
        else None
    )
    if (
        encoded is None
        and carrier is None
        and declared_domain_fits(
            effective, target_type, adapter.backend, source_backend=adapter.backend
        )
    ):
        return "TRUE"
    source = native_copy_expression(
        adapter, column, source_type, target_type, context=context, source_sql=original
    )
    if carrier is not None:
        effective, view = "String", carrier[0]
    semantic = copy_condition(adapter, column, effective, target_type, source_sql=view)
    if encoded is not None:
        semantic = _encoded_text_condition(
            adapter.backend, encoded, (source_type, original), target_type, context=context
        )
        text_valid = native_text_copy_condition(adapter, original, source_type, context=context)
        if text_valid is not None:
            semantic = f"({semantic} AND {text_valid})"
    restored = f"CAST(CAST({source} AS {target_type}) AS {effective})"
    proof = semantic if semantic is not None else f"{source} = {restored}"
    if carrier is not None:
        proof = f"({carrier[1]} AND ({proof}))"
    null_view = encoded if encoded is not None else decoded_null_view
    permits_null = adapter.backend != "ch" or _permits_null(target_type)
    return (
        f"(({null_view} IS NULL AND {'TRUE' if permits_null else 'FALSE'}) OR "
        f"({null_view} IS NOT NULL AND ({proof})))"
    )


def _encoded_text_condition(
    backend: str,
    encoded: str,
    source: tuple[str, str],
    target_type: str,
    *,
    context: dict[str, Any] | None,
) -> str:
    target = parse_native_type(target_type).base
    if not target.arguments or not target.arguments[0].isdigit():
        return "TRUE"
    width = f"length({encoded})"
    if backend == "ch":
        width = _ch_text_width(
            encoded,
            source[0],
            fixed=target.name == "fixedstring",
            column_sql=source[1],
            context=context or {},
        )
    return f"{width} <= {int(target.arguments[0])}"


def _ch_text_width(
    encoded: str,
    source_type: str,
    *,
    fixed: bool,
    column_sql: str,
    context: dict[str, Any],
) -> str:
    driver = context.get("driver", "native")
    settings = context.get("client_settings", {})
    encoding = context.get("strings_encoding", settings.get("strings_encoding", "utf-8")).lower()
    carrier = string_carrier(column_sql, source_type, context)
    if carrier is not None:
        text_length = f"length({carrier.text})" if fixed else f"lengthUTF8({carrier.text})"
        # Non-String textual aliases have already base64-encoded binary carriers
        # in the projection. FixedString keeps the actual source bytes instead.
        binary = carrier.binary if fixed else encoded
        return f"if({carrier.is_binary}, length({binary}), {text_length})"
    logical = (
        f"convertCharset({encoded}, 'Windows-1251', 'UTF-8')"
        if driver == "native" and encoding == "cp1251"
        else encoded
    )
    return f"{'length' if fixed else 'lengthUTF8'}({logical})"


def native_copy_query(
    adapter: Any,
    table: str,
    source_types: dict[str, str],
    target_types: dict[str, str],
    *,
    context: dict[str, Any] | None = None,
) -> str:
    projections = [
        native_copy_expression(adapter, name, source_types[name], target_type, context=context)
        + " AS "
        + adapter.quote_identifier(name)
        for name, target_type in target_types.items()
    ]
    query = f"SELECT {', '.join(projections)} FROM {table}"  # noqa: S608 -- validated owned identifiers.
    return append_native_replay_settings(adapter, query, context)
