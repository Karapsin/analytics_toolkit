"""Metadata-only dispatch for exact native text encoders."""

from __future__ import annotations

from importlib import import_module
from typing import Any, cast

from sqlglot import parse_one

from .ch.native_source_carrier import string_carrier
from .type_resolution import parse_native_type

TEXT_COPY_TARGETS = frozenset(
    {"string", "text", "varchar", "char", "character", "character varying"}
)
_ENCODERS = {
    "gp": "analytics_toolkit.sql.backends.gp.native_text_encoding",
    "trino": "analytics_toolkit.sql.backends.trino.native_text_encoding",
    "ch": "analytics_toolkit.sql.backends.ch.native_text_encoding",
}


def native_text_copy_expression(
    adapter: Any,
    column_sql: str,
    source_type: str,
    target_type: str,
    *,
    context: dict[str, Any] | None = None,
) -> str | None:
    """Return a native encoding only when its backend explicitly supports the type."""
    target = parse_native_type(target_type).base.name
    constrained_string = (
        adapter.backend == "ch"
        and target == "fixedstring"
        and parse_native_type(source_type).base.name in {"string", "fixedstring"}
    )
    if target not in TEXT_COPY_TARGETS and not constrained_string:
        return None
    if _is_preencoded(column_sql, context):
        return column_sql
    module = _ENCODERS.get(adapter.backend)
    if module is None:
        return None
    try:
        encoder = import_module(module)
    except ModuleNotFoundError as error:
        if error.name != module:
            raise
        return None
    options: dict[str, Any] = {}
    if adapter.backend in {"ch", "trino"} and context is not None:
        options["context"] = context
    elif adapter.backend == "gp":
        options.update(_gp_options(source_type, context))
    expression = cast(
        "str | None",
        encoder.native_text_expression(column_sql, source_type, **options),
    )
    if (
        adapter.backend == "ch"
        and expression is not None
        and target not in {"string", "fixedstring"}
    ):
        carrier = string_carrier(column_sql, source_type, context)
        if carrier is not None:
            binary_text = f"concat('base64:', base64Encode({carrier.binary}))"
            expression = f"if({carrier.is_binary}, {binary_text}, {expression})"
    return expression


def native_text_copy_condition(
    adapter: Any,
    column_sql: str,
    source_type: str,
    *,
    context: dict[str, Any] | None = None,
) -> str | None:
    """Return an encoder's optional source-carrier validity proof."""
    if _is_preencoded(column_sql, context):
        return None
    module = _ENCODERS.get(adapter.backend)
    if module is None:
        return None
    encoder = import_module(module)
    condition = getattr(encoder, "validation_condition", None)
    if condition is None:
        return None
    if adapter.backend == "gp":
        return cast(
            "str | None", condition(column_sql, source_type, **_gp_options(source_type, context))
        )
    return cast("str | None", condition(column_sql, source_type))


def _gp_options(source_type: str, context: dict[str, Any] | None) -> dict[str, Any]:
    return {} if context is None else context.get("gp_types", {}).get(source_type, {})


def _is_preencoded(column_sql: str, context: dict[str, Any] | None) -> bool:
    columns = () if context is None else context.get("preencoded_text", ())
    return bool(columns and parse_one(column_sql, read="trino").name in columns)
