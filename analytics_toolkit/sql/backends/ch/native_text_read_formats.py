"""Metadata-only source views for standard ClickHouse HTTP numeric formats."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from sqlglot import exp, parse_one

from analytics_toolkit.sql.backends.type_resolution import parse_native_type

from .native_text_float_repr import python_float_text_expression
from .storage_types import logical_storage_type

if TYPE_CHECKING:
    from .native_text_opaque import OpaqueEncoder

_SMALL_INTEGERS = {f"{prefix}{width}" for prefix in ("int", "uint") for width in (8, 16, 32, 64)}
_BIG_INTEGERS = {"int128", "uint128", "int256", "uint256"}
_FLOATS = {"float32", "float64"}
_INTERVALS = {
    "interval" + unit
    for unit in (
        "year",
        "quarter",
        "month",
        "week",
        "day",
        "hour",
        "minute",
        "second",
        "millisecond",
        "microsecond",
        "nanosecond",
    )
}


def selected_source_context(column_sql: str, context: dict[str, Any]) -> dict[str, Any]:
    """Freeze one physical column's driver policy before compiling its children."""
    if context.get("_selected_source_column"):
        return context
    parsed = parse_one(column_sql, read="clickhouse")
    if not isinstance(parsed, exp.Column):
        return context
    selected = context.get("source_columns", {}).get(parsed.name)
    if selected is None:
        return context
    return {**context, **selected, "_selected_source_column": parsed.name}


def scalar_numeric_format(source_type: str, context: dict[str, Any]) -> str | None:
    """Return the effective numeric representation mode; no rows are inspected."""
    name = parse_native_type(logical_storage_type(source_type)).base.name
    if name in _INTERVALS and context.get("driver", "native") != "http":
        return "interval"
    if context.get("driver", "native") != "http":
        return None
    registered = context.get("registered_formats", {})
    mode = context.get("read_formats", {}).get(name, registered.get(name, "native"))
    if mode == "string" and name in _SMALL_INTEGERS | _BIG_INTEGERS | _FLOATS | _INTERVALS:
        return "string"
    if name in {"date", "date32", "time", "time64"} and mode == "int":
        return "date_int" if name.startswith("date") else "clock_int"
    if name == "uint64" and mode == "signed":
        return "signed"
    return "interval" if name in _INTERVALS else None


def _nullable(source_type: str) -> bool:
    parsed = parse_native_type(logical_storage_type(source_type))
    if parsed.name == "nullable":
        return True
    return parsed.name == "lowcardinality" and _nullable(parsed.arguments[0])


def _interval_value(column_sql: str) -> str:
    # Interval's text formatter can depend on interval_output_format. Its
    # physical Int64 bytes retain the logical count under every server setting.
    return f"reinterpret(reinterpret({column_sql}, 'FixedString(8)'), 'Int64')"


def effective_source_carrier(
    column_sql: str, source_type: str, context: dict[str, Any]
) -> tuple[str, str] | None:
    """Return (semantic native type, SQL) for a standard decoded source view."""
    mode = scalar_numeric_format(source_type, context)
    if mode is None:
        return None
    name = parse_native_type(logical_storage_type(source_type)).base.name
    nullable = _nullable(source_type)
    if mode == "date_int":
        value = (
            f"reinterpret(reinterpret({column_sql}, 'FixedString(4)'), 'Int32')"
            if name == "date32"
            else f"toUInt32({column_sql})"
        )
        return ("Nullable(Int64)" if nullable else "Int64", value)
    if mode == "clock_int":
        width, storage = (4, "Int32") if name == "time" else (8, "Int64")
        value = f"reinterpret(reinterpret({column_sql}, 'FixedString({width})'), '{storage}')"
        return ("Nullable(Int64)" if nullable else "Int64", value)
    if mode in {"signed", "interval"}:
        value = (
            f"reinterpretAsInt64({column_sql})" if mode == "signed" else _interval_value(column_sql)
        )
        return ("Nullable(Int64)" if nullable else "Int64", value)
    if name in _FLOATS:
        rendered = python_float_text_expression(f"toFloat64(assumeNotNull({column_sql}))")
    else:
        scalar = _interval_value(column_sql) if name in _INTERVALS else column_sql
        rendered = f"toString(assumeNotNull({scalar}))"
    if name in _BIG_INTEGERS:
        # BigInt decodes string values before applying its null map. Unlike the
        # ArrayType numeric finalizer, it therefore preserves NULL as None.
        return ("Nullable(String)" if nullable else "String", f"toString({column_sql})")
    return ("String", f"if(isNull({column_sql}), 'None', {rendered})")


def numeric_format_node_expression(
    column_sql: str, source_type: str, *, encoder: OpaqueEncoder
) -> str | None:
    """Encode the already decoded carrier without applying physical codecs twice."""
    view = effective_source_carrier(column_sql, source_type, encoder.context)
    if view is None:
        return None
    semantic, value = view
    tag = "str" if parse_native_type(semantic).base.name == "string" else "int"

    def encode(bound: str) -> str:
        scalar = f"assumeNotNull({bound})"
        rendered = scalar if tag == "str" else f"toString({scalar})"
        encoded = encoder.tag(tag, encoder.quote(rendered))
        if _nullable(semantic):
            return f"if(isNull({bound}), '[\"null\"]', {encoded})"
        return encoded

    # Float's exact decimal rendering is a finite SQL program. Bind it once
    # before the JSON character loop rather than copying it into each access.
    return encoder.bind(value, encode)


def numeric_format_top_expression(
    column_sql: str, source_type: str, *, encoder: OpaqueEncoder
) -> str | None:
    """Render a numeric source carrier's established scalar String assignment."""
    view = effective_source_carrier(column_sql, source_type, encoder.context)
    if view is None:
        return None
    semantic, value = view
    return value if parse_native_type(semantic).base.name == "string" else f"toString({value})"
