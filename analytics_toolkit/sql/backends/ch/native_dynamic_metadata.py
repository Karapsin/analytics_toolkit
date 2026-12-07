"""Discover Dynamic member declarations inside an owned immutable checkpoint."""

from __future__ import annotations

from typing import Any

from sqlglot import exp, parse_one

from analytics_toolkit.sql.connection.errors import InvalidSqlInputError
from analytics_toolkit.sql.execution.labels import apply_query_label

from .native_metadata import metadata_depth_guard, metadata_path_selected, native_metadata_rows
from .native_text_opaque import dynamic_member_sources, dynamic_type_sources
from .native_text_scope import text_conversion_uses, text_source_context


def pending_dynamic_columns(
    adapter: Any,
    source_types: dict[str, str],
    target_types: dict[str, str],
    context: dict[str, Any] | None,
) -> set[str]:
    if adapter.backend != "ch" or not context or context.get("driver") != "http":
        return set()
    return {
        name
        for name, source in source_types.items()
        if text_conversion_uses(
            source,
            target_types[name],
            lambda native: bool(dynamic_type_sources("native_source", native)),
            text_source_context(name, context),
        )
    }


@metadata_depth_guard
def collect_dynamic_types(  # noqa: PLR0913 -- frozen transport and requested metadata scopes are explicit.
    adapter: Any,
    connection: Any,
    table: str,
    source_types: dict[str, str],
    *,
    query_label: str | None = None,
    driver: str | None = None,
    paths: tuple[tuple[Any, ...], ...] | None = None,
) -> dict[tuple[Any, ...], tuple[str, ...]]:
    pending = {}
    for name, native in source_types.items():
        pending.update(dynamic_type_sources(adapter.quote_identifier(name), native))
    inventory = {}
    while pending:
        path, expression = pending.popitem()
        if not metadata_path_selected(path, paths):
            continue
        sql = dynamic_inventory_sql(table, expression)
        rows = native_metadata_rows(
            connection, apply_query_label(sql, query_label), text_columns=(0,), driver=driver
        )
        if any(len(row) != 1 or not isinstance(row[0], str) for row in rows):
            message = "Dynamic source type discovery returned invalid type metadata."
            raise InvalidSqlInputError(message)
        members = tuple(sorted({row[0] for row in rows if row[0] != "None"}))
        inventory[path] = members
        for member in members:
            pending.update(dynamic_member_sources(path, expression, member))
    return inventory


def dynamic_inventory_sql(table: str, expression: str) -> str:
    """Lift ARRAY JOIN layers into subqueries so nested containers remain valid SQL."""
    tree = parse_one(expression, read="clickhouse")
    source = f"SELECT * FROM {table}"  # noqa: S608 -- owned quoted checkpoint name.
    index = 0
    used = {column.name for column in tree.find_all(exp.Column)}
    for node in reversed(list(tree.walk())):
        if not isinstance(node, exp.Explode):
            continue
        alias = f"native_dynamic_item_{index}"
        while alias in used:
            index += 1
            alias = f"native_dynamic_item_{index}"
        used.add(alias)
        index += 1
        selected = node.sql(dialect="clickhouse")
        source = f"SELECT {selected} AS {alias} FROM ({source}) AS native_dynamic_level"  # noqa: S608 -- generated AST and owned source.
        replacement = exp.column(alias)
        if node is tree:
            tree = replacement
        else:
            node.replace(replacement)
    value = tree.sql(dialect="clickhouse")
    output_alias = "native_dynamic_type"
    while output_alias in used:
        output_alias += "_"
    selected_type = f"SELECT DISTINCT dynamicType({value}) AS {output_alias}"
    return f"{selected_type} FROM ({source}) AS native_dynamic_source"
