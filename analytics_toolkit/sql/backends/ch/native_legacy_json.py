"""Legacy Object('json') metadata uses its documented inferred Tuple schema."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from sqlglot import parse_one

from analytics_toolkit.sql.backends.nested_types import nested_descriptor
from analytics_toolkit.sql.backends.type_resolution import parse_native_type
from analytics_toolkit.sql.connection.errors import InvalidSqlInputError
from analytics_toolkit.sql.execution.labels import apply_query_label

from .native_metadata import native_metadata_rows

if TYPE_CHECKING:
    from .native_text_opaque import OpaqueEncoder


def legacy_object_fields(
    connection: Any, table: str, expression: str, *, driver: str | None, query_label: str | None
) -> dict[str, tuple[str, ...]]:
    """DESCRIBE exposes stored subcolumn types without JSONAllPathsWithTypes.

    ClickHouse documents this metadata setting for the legacy JSON Object:
    https://clickhouse.com/blog/nginx-logs-to-clickhouse-fluent-bit
    """
    query = (
        f"DESCRIBE TABLE (SELECT {expression} AS native_legacy_object FROM {table}) "  # noqa: S608 -- owned identifiers.
        "SETTINGS describe_extend_object_types = 1"
    )
    rows = native_metadata_rows(
        connection, apply_query_label(query, query_label), text_columns=(0, 1), driver=driver
    )
    declarations = [row[1] for row in rows if len(row) > 1 and row[0] == "native_legacy_object"]
    if len(declarations) != 1 or not isinstance(declarations[0], str):
        message = "Legacy Object metadata requires one inferred Tuple schema."
        raise InvalidSqlInputError(message)
    kind, fields = nested_descriptor(declarations[0])
    if kind != "tuple" and parse_native_type(declarations[0]).name != "tuple":
        message = "Legacy Object metadata did not expose its inferred Tuple schema."
        raise InvalidSqlInputError(message)
    from clickhouse_driver.columns.util import (  # noqa: PLC0415 -- exact legacy SDK field-key metadata.
        get_inner_columns_with_types,
        get_inner_spec,
    )

    if not fields:
        return {}
    # Legacy SDK Tuple names intentionally retain identifier quoting. Preserve
    # that historical dictionary key while keeping source subcolumn lookup separate.
    return {
        name: (native,)
        for name, native in get_inner_columns_with_types(get_inner_spec("Tuple", declarations[0]))
    }


def legacy_tuple_node(
    value: str, fields: dict[str, str], encoder: OpaqueEncoder, depth: int
) -> str | None:
    """Object readers without named mappings expose a positional Python Tuple."""
    from .native_text_opaque import _dynamic_value, _literal  # noqa: PLC0415 -- codec cycle.

    contents = [_literal("[")]
    for index, (name, native) in enumerate(fields.items()):
        selected = encoder.source_child(
            f"getSubcolumn({value}, {_literal(legacy_field_name(name))})", value, ("json", name)
        )
        child = _dynamic_value(selected, native, encoder, source_label=None, depth=depth + 1)
        if child is None:
            return None
        if index:
            contents.append(_literal(","))
        contents.append(child)
    contents.append(_literal("]"))
    return encoder.tag("tuple", "concat(" + ", ".join(contents) + ")")


def legacy_field_name(raw: str) -> str:
    """Resolve the physical subcolumn name independently of SDK dict key spelling."""
    return str(parse_one(raw, read="clickhouse").name)
