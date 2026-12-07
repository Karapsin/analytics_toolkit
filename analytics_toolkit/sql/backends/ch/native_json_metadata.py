"""Metadata-only JSON path/type discovery against an owned immutable checkpoint."""

from __future__ import annotations

from typing import Any, Dict, Tuple

from sqlglot import exp, parse_one

from analytics_toolkit.sql.backends.nested_types import nested_descriptor
from analytics_toolkit.sql.backends.type_resolution import parse_native_type
from analytics_toolkit.sql.connection.errors import InvalidSqlInputError
from analytics_toolkit.sql.execution.labels import apply_query_label

from .native_legacy_json import legacy_object_fields
from .native_metadata import metadata_depth_guard, metadata_path_selected, native_metadata_rows
from .native_text_scope import text_conversion_uses, text_source_context
from .storage_types import logical_storage_type

Path = Tuple[Any, ...]
JsonPaths = Dict[Path, Dict[str, Tuple[str, ...]]]


def shared_json_date_supported() -> bool:
    """Inspect the installed standard HTTP decoder's Date discriminator table."""
    from importlib import import_module  # noqa: PLC0415 -- optional SDK family.

    try:
        module = import_module("clickhouse_connect.datatypes.dynamic")
    except ImportError:
        return False
    date_discriminator = 0x0F
    return date_discriminator in getattr(module, "_BINARY_DECODER_DISCRIMINATORS", ())


def typed_json_paths(native: str) -> dict[str, str]:
    """Return explicit JSON path declarations, which use fixed typed streams."""
    if parse_native_type(native).base.name != "json":
        return {}
    tree = parse_one(parse_native_type(native).base.original, read="clickhouse", into=exp.DataType)
    return {
        field.name: field.kind.sql(dialect="clickhouse")
        for field in tree.expressions
        if isinstance(field, exp.ColumnDef) and field.kind is not None
    }


@metadata_depth_guard
def declared_json_paths(
    source_types: dict[str, str], *, dynamic_types: dict[Path, tuple[str, ...]] | None = None
) -> dict[Path, dict[str, str]]:
    """Retain typed JSON provenance through schema containers without reading rows."""
    result: dict[Path, dict[str, str]] = {}
    pending: list[tuple[str, str, Path]] = [
        (name, native, (name,)) for name, native in source_types.items()
    ]
    while pending:
        expression, native, path = pending.pop()
        logical = logical_storage_type(native)
        if logical != native:
            pending.append((expression, logical, path))
        elif parse_native_type(native).name == "json":
            result[path] = typed_json_paths(native)
        elif parse_native_type(native).name == "dynamic":
            pending.extend(
                (expression, member, (*path, "dynamic", member))
                for member in (dynamic_types or {}).get(path, ())
            )
        else:
            pending.extend(_children(expression, native, path))
    return result


def _literal(value: str) -> str:
    return "'" + value.replace("\\", "\\\\").replace("'", "\\'") + "'"


def _contains_json(native: str) -> bool:
    """Declared JSON descendants require path metadata before text compilation."""
    logical = logical_storage_type(native)
    if logical != native:
        return _contains_json(logical)
    parsed = parse_native_type(native)
    if parsed.name in {"json", "object"}:
        return True
    if parsed.name in {"nullable", "lowcardinality", "variant"}:
        return any(_contains_json(member) for member in parsed.arguments)
    _kind, fields = nested_descriptor(native)
    return any(_contains_json(member) for _name, member in fields)


@metadata_depth_guard
def contains_json(native: str) -> bool:
    """Report declared JSON descendants within the supported compiler stack."""
    return _contains_json(native)


def pending_json_columns(
    adapter: Any,
    source_types: dict[str, str],
    target_types: dict[str, str],
    context: dict[str, Any] | None,
) -> set[str]:
    if adapter.backend != "ch":
        return set()
    return {
        name
        for name, native in source_types.items()
        if text_conversion_uses(
            native, target_types[name], contains_json, text_source_context(name, context)
        )
    }


def _source(table: str, expression: str) -> tuple[str, str]:
    """Lift nested ARRAY JOIN operations into successive native subqueries."""
    tree = parse_one(expression, read="clickhouse")
    source = f"SELECT * FROM {table}"  # noqa: S608 -- owned quoted checkpoint.
    used = {column.name for column in tree.find_all(exp.Column)}
    index = 0
    for node in reversed(list(tree.walk())):
        if not isinstance(node, exp.Explode):
            continue
        alias = f"native_json_item_{index}"
        while alias in used:
            index += 1
            alias = f"native_json_item_{index}"
        used.add(alias)
        index += 1
        selected = node.sql(dialect="clickhouse")
        source = f"SELECT {selected} AS {alias} FROM ({source}) AS native_json_level"  # noqa: S608 -- parsed generated expression.
        replacement = exp.column(alias)
        if tree is node:
            tree = replacement
        else:
            node.replace(replacement)
    return source, tree.sql(dialect="clickhouse")


def json_inventory_sql(table: str, expression: str) -> str:
    source, value = _source(table, expression)
    types = f"JSONAllPathsWithTypes({value})"
    selected = f"arrayJoin(arrayZip(mapKeys({types}), mapValues({types})))"
    values = f"SELECT {selected} AS native_json_entry FROM ({source}) AS native_json_source"  # noqa: S608 -- generated expressions and owned source.
    return (
        "SELECT DISTINCT tupleElement(native_json_entry, 1), "  # noqa: S608 -- generated metadata subquery.
        f"tupleElement(native_json_entry, 2) FROM ({values}) AS native_json_paths"
    )


def _children(expression: str, native: str, path: Path) -> list[tuple[str, str, Path]]:
    parsed = parse_native_type(native)
    if parsed.name in {"nullable", "lowcardinality"}:
        value = f"assumeNotNull({expression})" if parsed.name == "nullable" else expression
        return [(value, parsed.arguments[0], path)]
    if parsed.name == "variant":
        return [
            (
                f"variantElement({expression}, {_literal(member)})",
                member,
                (*path, "variant", member),
            )
            for member in parsed.arguments
        ]
    kind, fields = nested_descriptor(native)
    if kind == "array":
        return [(f"arrayJoin({expression})", fields[0][1], (*path, "array"))]
    if kind == "tuple":
        return [
            (f"tupleElement({expression}, {index})", member, (*path, "tuple", index))
            for index, (_name, member) in enumerate(fields, 1)
        ]
    if kind == "map":
        return [
            (f"arrayJoin({function}({expression}))", member, (*path, token))
            for token, function, member in (
                ("mapkey", "mapKeys", fields[0][1]),
                ("mapvalue", "mapValues", fields[1][1]),
            )
        ]
    return []


@metadata_depth_guard
def collect_json_types(  # noqa: C901, PLR0912, PLR0913 -- metadata graph traversal has JSON and Dynamic discovery nodes.
    adapter: Any,
    connection: Any,
    table: str,
    source_types: dict[str, str],
    *,
    query_label: str | None = None,
    dynamic_types: dict[Path, tuple[str, ...]] | None = None,
    driver: str | None = None,
    paths: tuple[Path, ...] | None = None,
) -> JsonPaths:
    """Return path/type metadata; optionally merge discovered Dynamic declarations."""
    from .native_dynamic_metadata import (  # noqa: PLC0415 -- dispatch import cycle.
        dynamic_inventory_sql,
    )

    dynamic_types = {} if dynamic_types is None else dynamic_types
    pending: list[tuple[str, str, Path]] = [
        (adapter.quote_identifier(name), native, (name,)) for name, native in source_types.items()
    ]
    result: JsonPaths = {}
    visited: set[Path] = set()
    while pending:
        expression, native, path = pending.pop()
        if not metadata_path_selected(path, paths):
            continue
        logical = logical_storage_type(native)
        if logical != native:
            pending.append((expression, logical, path))
            continue
        parsed = parse_native_type(native)
        if parsed.name == "dynamic":
            if path not in dynamic_types:
                values = native_metadata_rows(
                    connection,
                    apply_query_label(dynamic_inventory_sql(table, expression), query_label),
                    text_columns=(0,),
                    driver=driver,
                )
                if any(len(row) != 1 or not isinstance(row[0], str) for row in values):
                    message = "JSON Dynamic discovery returned invalid type metadata."
                    raise InvalidSqlInputError(message)
                dynamic_types[path] = tuple(sorted({row[0] for row in values if row[0] != "None"}))
            pending.extend(
                (
                    f"dynamicElement({expression}, {_literal(member)})",
                    member,
                    (*path, "dynamic", member),
                )
                for member in dynamic_types[path]
            )
        elif parsed.name in {"json", "object"}:
            if path in visited:
                continue
            visited.add(path)
            if parsed.name == "object":
                result[path] = legacy_object_fields(
                    connection, table, expression, driver=driver, query_label=query_label
                )
                continue
            values = native_metadata_rows(
                connection,
                apply_query_label(json_inventory_sql(table, expression), query_label),
                text_columns=(0, 1),
                driver=driver,
            )
            fields = (0, 1)
            if any(
                len(row) != len(fields) or not all(isinstance(item, str) for item in row)
                for row in values
            ):
                message = "JSON discovery returned invalid path/type metadata."
                raise InvalidSqlInputError(message)
            members: dict[str, set[str]] = {}
            for name, member in values:
                if member != "None":
                    members.setdefault(name, set()).add(member)
            declared = typed_json_paths(native)
            members.update({name: {member} for name, member in declared.items()})
            result[path] = {name: tuple(sorted(types)) for name, types in sorted(members.items())}
            for name, types in result[path].items():
                if name in declared:
                    continue
                selected = f"CAST(getSubcolumn({expression}, {_literal(name)}) AS Dynamic)"
                pending.extend(
                    (
                        f"dynamicElement({selected}, {_literal(member)})",
                        member,
                        (*path, "json", name, "dynamic", member),
                    )
                    for member in types
                )
        else:
            pending.extend(_children(expression, native, path))
    return result


def require_stable_json_carriers(context: dict[str, Any]) -> None:
    """Reject transport-dependent tagged leaves before typed/public target writes."""
    from .native_text_opaque import (  # noqa: PLC0415 -- codec dispatch import cycle.
        json_leaf_carrier_stable,
    )

    driver = str(context.get("driver", "native"))
    scopes = context.get("text_conversion_paths")
    for path, paths in context.get("json_paths", {}).items():
        if scopes is not None and not any(path[: len(scope)] == scope for scope in scopes):
            continue
        declared = context.get("json_declared_types", {}).get(path, {})
        for name, members in paths.items():
            if name in declared:
                continue
            if any(
                not json_leaf_carrier_stable(member, driver=driver, context=context)
                for member in members
            ):
                message = (
                    "JSON source values have a transport-dependent tagged representation; "
                    "use an explicit SQL conversion before writing."
                )
                raise InvalidSqlInputError(message)
