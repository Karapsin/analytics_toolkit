"""Guard effective source formatting modes until their SQL carrier is explicit."""

from __future__ import annotations

from typing import Any

from analytics_toolkit.sql.backends.nested_types import nested_descriptor
from analytics_toolkit.sql.backends.type_resolution import parse_native_type
from analytics_toolkit.sql.connection.errors import InvalidSqlInputError

from .native_text_read_formats import effective_source_carrier
from .storage_types import logical_storage_type


def require_native_numeric_source_formats(
    name: str,
    source_type: str,
    context: dict[str, Any] | None,
) -> None:
    if not context or context.get("driver") != "http":
        return
    selected = {**context, **context.get("source_columns", {}).get(name, {})}
    formats = selected.get("registered_formats", {})
    types = [source_type]
    types.extend(
        native
        for path, members in context.get("dynamic_types", {}).items()
        if path[0] == name
        for native in members
    )
    for native in types:
        for family in _numeric_families(native):
            mode = selected.get("read_formats", {}).get(family, formats.get(family, "native"))
            requires_view = mode == "string" or (family == "uint64" and mode == "signed")
            if requires_view and effective_source_carrier("_atk_source", family, selected) is None:
                message = (
                    f"Native exact SQL conversion for HTTP source format {family}:{mode} "
                    "is not implemented; expose the intended source SQL type explicitly."
                )
                raise InvalidSqlInputError(message)


def _numeric_families(native: str) -> set[str]:
    native = logical_storage_type(native)
    parsed = parse_native_type(native).base
    family = parsed.name
    if (
        family in {"float32", "float64"}
        or family.startswith("interval")
        or (family.startswith("uint") and family[4:].isdigit())
        or (family.startswith("int") and family[3:].isdigit())
    ):
        return {family}
    result = set()
    for _field, child in nested_descriptor(native)[1]:
        result.update(_numeric_families(child))
    return result
