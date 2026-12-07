"""Choose exact inferred timestamp carriers using aggregate frozen-source proofs."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from analytics_toolkit.sql.backends.nested_types import nested_descriptor
from analytics_toolkit.sql.backends.type_resolution import is_timestamp_type, timestamp_scale

if TYPE_CHECKING:
    from collections.abc import Callable


def inference_projection_types(
    adapter: Any, source_types: dict[str, str], target_types: dict[str, str]
) -> dict[str, str]:
    """Preserve source timestamp precision until value-dependent inference is complete."""

    def preserve(source: str, target: str) -> str:
        if is_timestamp_type(source) and is_timestamp_type(target):
            return source
        kind, fields = nested_descriptor(source)
        target_kind, targets = nested_descriptor(target)
        if not kind or kind != target_kind or len(fields) != len(targets):
            return target
        children = [
            (name, preserve(child, target_child))
            for (_, child), (name, target_child) in zip(fields, targets)
        ]
        return _render(adapter, kind, children)

    return {name: preserve(source_types[name], native) for name, native in target_types.items()}


def infer_native_query_schema(  # noqa: PLR0913 -- aggregate proof binds source, target and connection.
    adapter: Any,
    connection: Any,
    source: str,
    source_types: dict[str, str],
    target_types: dict[str, str],
    *,
    query_label: str | None = None,
) -> dict[str, str]:
    """Keep inferred native types only when no frozen value needs wider precision."""

    def resolve(
        original: str, target: str, value: str, wrap: Callable[[str], str], depth: int
    ) -> str:
        if is_timestamp_type(original) and is_timestamp_type(target):
            if timestamp_scale(original) <= timestamp_scale(target):
                return target
            condition = f"{value} <> CAST(CAST({value} AS {target}) AS {original})"
            query = f"SELECT 1 FROM {source} WHERE {wrap(condition)}"  # noqa: S608 -- owned source and metadata-validated native declarations.
            return (
                "VARCHAR"
                if adapter.count_source_rows(connection, query, query_label=query_label)
                else target
            )
        kind, fields = nested_descriptor(original)
        target_kind, targets = nested_descriptor(target)
        if not kind or kind != target_kind or len(fields) != len(targets):
            return target
        children = []
        for index, ((_, child), (name, target_child)) in enumerate(zip(fields, targets)):
            variable = f"_atk_inferred_{depth}"
            if kind == "row":
                selected, child_wrap = f"({value})[{index + 1}]", wrap
            else:
                values = value
                if kind == "map":
                    values = f"{'map_keys' if index == 0 else 'map_values'}({value})"
                selected = variable

                def child_wrap(
                    condition: str,
                    wrap: Callable[[str], str] = wrap,
                    values: str = values,
                    variable: str = variable,
                ) -> str:
                    return wrap(f"any_match({values}, {variable} -> ({condition}))")

            children.append((name, resolve(child, target_child, selected, child_wrap, depth + 1)))
        return _render(adapter, kind, children)

    return {
        name: resolve(source_types[name], native, adapter.quote_identifier(name), lambda x: x, 0)
        for name, native in target_types.items()
    }


def _render(adapter: Any, kind: str, children: list[tuple[str, str]]) -> str:
    if kind == "array":
        return f"ARRAY({children[0][1]})"
    if kind == "map":
        return f"MAP({children[0][1]}, {children[1][1]})"
    return (
        "ROW("
        + ", ".join(f"{adapter.quote_identifier(name)} {native}" for name, native in children)
        + ")"
    )
