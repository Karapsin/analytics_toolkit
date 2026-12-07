"""Runtime dictionary presence for the native JSON reader's tuple normalization."""

from __future__ import annotations

from typing import TYPE_CHECKING

from analytics_toolkit.sql.backends.nested_types import nested_descriptor
from analytics_toolkit.sql.backends.type_resolution import parse_native_type

from .storage_types import logical_storage_type

if TYPE_CHECKING:
    from .native_text_opaque import OpaqueEncoder


def has_dictionary(  # noqa: C901, PLR0911 -- source container families have distinct runtime predicates.
    value: str, native: str, *, encoder: OpaqueEncoder
) -> str | None:
    """The stock JSON reader converts only tuples containing a dict to lists."""
    from .native_text_key_context import (  # noqa: PLC0415 -- carrier metadata dispatch cycle.
        _dispatch,
    )
    from .native_text_opaque import (  # noqa: PLC0415 -- structured field parser cycle.
        named_tuple_type,
    )

    parsed = parse_native_type(native)
    if parsed.name in {"json", "object", "map"}:
        return "true"
    if parsed.name in {"nullable", "lowcardinality"}:
        child = encoder.source_child(f"assumeNotNull({value})", value)
        condition = has_dictionary(child, parsed.arguments[0], encoder=encoder)
        return None if condition is None else f"if(isNull({value}), false, {condition})"
    if parsed.name in {"dynamic", "variant"}:
        return _dispatch(
            value,
            native,
            encoder,
            lambda child, member, _decoded: has_dictionary(child, member, encoder=encoder),
            decoded=True,
            fallback="false",
        )
    logical = logical_storage_type(native)
    if logical != native:
        return has_dictionary(value, logical, encoder=encoder)
    kind, fields = nested_descriptor(native)
    if kind == "array":
        item = encoder.source_child(encoder.variable(), value, ("array",))
        array_condition = has_dictionary(item, fields[0][1], encoder=encoder)
        return (
            None
            if array_condition is None
            else f"arrayExists({item} -> {array_condition}, {value})"
        )
    if kind == "tuple":
        if named_tuple_type(native) and encoder.context.get("named_tuples_as_map"):
            return "true"
        checks = []
        for index, (_name, member) in enumerate(fields, 1):
            child = encoder.source_child(f"tupleElement({value}, {index})", value, ("tuple", index))
            condition = has_dictionary(child, member, encoder=encoder)
            if condition is None:
                return None
            if condition == "true":
                return "true"
            if condition != "false":
                checks.append(condition)
        return "(" + " OR ".join(checks) + ")" if checks else "false"
    return "false"
