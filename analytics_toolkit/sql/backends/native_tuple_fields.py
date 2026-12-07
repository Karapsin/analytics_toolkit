"""Select tuple conversion fields from actual positional or dictionary carriers."""

from __future__ import annotations

from typing import Any

from sqlglot import exp, parse_one

from analytics_toolkit.sql.connection.errors import InvalidSqlInputError

from .nested_types import nested_descriptor
from .type_resolution import parse_native_type


def tuple_binary_source(source_type: str, context: dict[str, Any] | None) -> bool:
    """HTTP JSON-formatted named tuples are bytes, not positional containers."""
    options = context or {}
    if options.get("driver") != "http" or options.get("tuple_format") != "json":
        return False
    parsed = parse_one(
        parse_native_type(source_type).base.original, read="clickhouse", into=exp.DataType
    )
    return any(isinstance(field, exp.ColumnDef) for field in parsed.expressions)


def tuple_mapping_source(context: dict[str, Any] | None) -> bool:
    """Whether the frozen ClickHouse source decoder returns named tuple dictionaries."""
    options = context or {}
    if "named_tuples_as_map" in options:
        return bool(options["named_tuples_as_map"])
    if options.get("driver", "native") == "http":
        return options.get("tuple_format", "native") not in {"tuple", "json"}
    settings = options.get("client_settings", {})
    return bool(
        settings.get("allow_experimental_object_type") and settings.get("namedtuple_as_json", True)
    )


def tuple_conversion_fields(
    source_type: str, target_type: str, *, mapping_source: bool
) -> list[tuple[int, str, str]]:
    """Return (original 1-based source index, source type, target type) in output order."""
    source_base = parse_native_type(source_type).base.original
    target_base = parse_native_type(target_type).base.original
    source_kind, sources = nested_descriptor(source_base)
    target_kind, targets = nested_descriptor(target_base)
    if source_kind not in {"row", "tuple"} or target_kind not in {"row", "tuple"}:
        message = "Tuple field selection requires native tuple or row declarations."
        raise InvalidSqlInputError(message)
    if len(sources) != len(targets):
        message = "Selected source container width differs from its destination schema."
        raise InvalidSqlInputError(message)
    dialect = "clickhouse" if source_kind == "tuple" else "trino"
    named = any(
        isinstance(field, exp.ColumnDef)
        for field in parse_one(source_base, read=dialect, into=exp.DataType).expressions
    )
    if mapping_source and named:
        indexed = {name: (index, native) for index, (name, native) in enumerate(sources, start=1)}
        if set(indexed) != {name for name, _native in targets}:
            message = "Row fields must match the resolved destination schema."
            raise InvalidSqlInputError(message)
        return [(indexed[name][0], indexed[name][1], native) for name, native in targets]
    return [
        (index, source, target)
        for index, ((_, source), (_, target)) in enumerate(zip(sources, targets), start=1)
    ]
