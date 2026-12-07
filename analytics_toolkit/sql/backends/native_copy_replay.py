"""Admit exact decoded JSON writer replay only on the historical decoded route."""

from __future__ import annotations

from typing import Any

from sqlglot import exp, parse_one

from analytics_toolkit.sql.connection.errors import InvalidSqlInputError

from .native_copy_types import copy_type
from .type_resolution import parse_native_type

_NATIVE_JSON_REPLAY_SETTINGS = (
    ("input_format_json_infer_incomplete_types_as_strings", 1),
    ("schema_inference_make_columns_nullable", 1),
    ("input_format_try_infer_dates", 0),
    ("input_format_try_infer_datetimes", 0),
    ("input_format_json_try_infer_numbers_from_strings", 0),
    ("input_format_try_infer_integers", 1),
    ("json_type_escape_dots_in_keys", 0),
)


def append_native_replay_settings(adapter: Any, query: str, context: dict[str, Any] | None) -> str:
    """Attach parser policy only to an owned NativeV2 normalization statement."""
    if (
        adapter.backend != "ch"
        or not context
        or not context.get("native_decoded_replay")
        or context.get("json_writer_serializer") != "native_v2"
    ):
        return query
    statement = parse_one(query, read="clickhouse")
    names = {name for name, _value in _NATIVE_JSON_REPLAY_SETTINGS}
    existing = statement.args.get("settings") or ()
    settings = [
        item
        for item in existing
        if not isinstance(item, exp.EQ) or item.this.name.casefold() not in names
    ]
    settings.extend(
        exp.EQ(this=exp.column(name), expression=exp.Literal.number(value))
        for name, value in _NATIVE_JSON_REPLAY_SETTINGS
    )
    statement.set("settings", settings)
    return statement.sql(dialect="clickhouse")


def native_copy_json_replay(
    adapter: Any,
    column_sql: str,
    source_type: str,
    target_type: str,
    *,
    context: dict[str, Any] | None = None,
) -> str | None:
    """Return an intentional decoded-to-written JSON conversion, never a raw fallback."""
    if adapter.backend != "ch" or not context or not context.get("native_decoded_replay"):
        return None
    source_type = copy_type("ch", source_type)
    target_type = copy_type("ch", target_type)
    if parse_native_type(target_type).base.name not in {"json", "object"}:
        return None
    from .ch.native_json_replay import (  # noqa: PLC0415 -- optional backend replay policy.
        native_json_replay_expression,
    )

    expression = native_json_replay_expression(
        column_sql, source_type, target_type, context=context
    )
    if expression is None and parse_native_type(source_type).base.name in {"json", "object"}:
        message = "Exact decoded JSON replay is unavailable for the selected source and writer."
        raise InvalidSqlInputError(message)
    return expression
