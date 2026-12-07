"""Hashable OrderedMapPairs produced by exact direct Map readers."""

from __future__ import annotations

from typing import TYPE_CHECKING

from analytics_toolkit.sql.backends.nested_types import nested_descriptor

if TYPE_CHECKING:
    from .native_text_opaque import OpaqueEncoder


def _parts(value: str, native: str, encoder: OpaqueEncoder) -> tuple[str, str, str, str]:
    _kind, fields = nested_descriptor(native)
    key = encoder.source_child(encoder.variable(), value, ("mapkey",))
    item = encoder.source_child(encoder.variable(), value, ("mapvalue",))
    return key, item, fields[0][1], fields[1][1]


def map_pair_hashable(value: str, native: str, encoder: OpaqueEncoder) -> str | None:
    from .native_text_key_context import (  # noqa: PLC0415 -- recursive carrier grammar.
        key_hashable_condition,
        key_identity_expression,
        key_nan_condition,
    )

    key, item, key_type, item_type = _parts(value, native, encoder)
    key_ok = key_hashable_condition(key, key_type, encoder)
    item_ok = key_hashable_condition(item, item_type, encoder)
    identity = key_identity_expression(key, key_type, encoder)
    nan = key_nan_condition(key, key_type, encoder)
    if any(part is None for part in (key_ok, item_ok, identity, nan)):
        return None
    keys, values = f"mapKeys({value})", f"mapValues({value})"
    selected = f"arrayFilter({key} -> NOT ({nan}), {keys})"
    distinct = f"arrayUniq(arrayMap({key} -> {identity}, {selected}))"
    count = f"({distinct} + arrayCount({key} -> {nan}, {keys}))"
    # A unique/hashable key set decodes to dict. Repeated keys preserve the
    # original pairs as a tuple subclass, hashable iff every child is hashable.
    return (
        f"(arrayAll({key} -> {key_ok}, {keys}) AND "
        f"arrayAll({item} -> {item_ok}, {values}) AND {count} != length({keys}))"
    )


def map_pair_nan(value: str, native: str, encoder: OpaqueEncoder) -> str | None:
    from .native_text_key_context import key_nan_condition  # noqa: PLC0415 -- recursive grammar.

    key, item, key_type, item_type = _parts(value, native, encoder)
    left, right = (
        key_nan_condition(key, key_type, encoder),
        key_nan_condition(item, item_type, encoder),
    )
    if left is None or right is None:
        return None
    return (
        f"(arrayExists({key} -> {left}, mapKeys({value})) OR "
        f"arrayExists({item} -> {right}, mapValues({value})))"
    )


def map_pair_identity(
    value: str, native: str, encoder: OpaqueEncoder, *, numeric: bool
) -> str | None:
    from .native_text_key_context import (  # noqa: PLC0415 -- recursive carrier grammar.
        key_identity_expression,
    )

    key, item, key_type, item_type = _parts(value, native, encoder)
    left = key_identity_expression(key, key_type, encoder, numeric=numeric)
    right = key_identity_expression(item, item_type, encoder, numeric=numeric)
    if left is None or right is None:
        return None
    pair = encoder.tag("tuple", f"concat('[', {left}, ',', {right}, ']')")
    contents = (
        f"concat('[', arrayStringConcat(arrayMap(({key}, {item}) -> {pair}, "
        f"mapKeys({value}), mapValues({value})), ','), ']')"
    )
    return encoder.tag("tuple", contents)
