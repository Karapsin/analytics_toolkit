"""Ordinary JSON leaves matching the old native OBJECT_V2 replay writer."""

from __future__ import annotations

from typing import TYPE_CHECKING, cast

from analytics_toolkit.sql.backends.type_resolution import parse_native_type

from .native_text_float_repr import python_float_text_expression
from .native_text_key_context import key_identity_expression

if TYPE_CHECKING:
    from .native_text_opaque import OpaqueEncoder


def _array_text(value: str, child: str, encoder: OpaqueEncoder) -> str | None:
    parsed = parse_native_type(child)
    family = parsed.base.name
    if family in {"map", "tuple", "json", "object"}:
        return None
    variable = encoder.variable()
    source = value
    numeric = family.startswith(("int", "uint")) or family in {"float32", "float64"}
    if family == "bool":
        present = f"arrayExists({variable} -> NOT isNull({variable}), {value})"
        selected = f"arrayFilter({variable} -> NOT isNull({variable}), {value})"
        # Without any non-null Bool, the SDK instead infers nullable String
        # and preserves the null placeholders (including an empty array).
        source = f"if({present}, {selected}, {value})"
    elif numeric:
        missing = f"isNull({variable})"
        if family in {"float32", "float64"}:
            missing = f"({missing} OR isNaN(toFloat64(ifNull({variable}, 0))))"
        present = f"arrayExists({variable} -> NOT ({missing}), {value})"
        item = f"if({missing}, 0, assumeNotNull({variable}))"
        rendered = native_json_writer_leaf_sql(item, parsed.base.original, encoder=encoder)
        if rendered is None:
            return None
        # All-null/all-NaN arrays infer Array(Nullable(String)); mixed numeric
        # arrays infer Int64/Float64 and the SDK replaces null elements with 0.
        return encoder.bind(
            present,
            lambda exists: (
                "concat('[', arrayStringConcat("
                f"arrayMap({variable} -> if({exists}, {rendered}, 'null'), {value}), ','), ']')"
            ),
        )
    leaf = native_json_writer_leaf_sql(variable, child, encoder=encoder)
    if leaf is None:
        return None
    return f"concat('[', arrayStringConcat(arrayMap({variable} -> {leaf}, {source}), ','), ']')"


def _map_text(value: str, arguments: tuple[str, ...], encoder: OpaqueEncoder) -> str | None:
    key_type, item_type = arguments
    if parse_native_type(key_type).base.name != "string":
        return None
    if parse_native_type(item_type).base.name in {"map", "tuple", "json", "object"}:
        return None
    key, item = encoder.variable(), encoder.variable()
    key_text = native_json_writer_leaf_sql(key, key_type, encoder=encoder)
    identity = key_identity_expression(key, key_type, encoder, decoded=True)
    item_text = native_json_writer_leaf_sql(item, item_type, encoder=encoder)
    if key_text is None or identity is None or item_text is None:
        return None
    vectors = (
        f"arrayMap({key} -> {key_text}, mapKeys({value}))",
        f"arrayMap({key} -> {identity}, mapKeys({value}))",
        f"mapValues({value})",
    )

    def render(bound: str) -> str:
        keys, identities, values = [f"tupleElement({bound}, {index})" for index in range(1, 4)]
        index, other = encoder.variable(), encoder.variable()
        indices = f"range(1, length({identities}) + 1)"
        matching = f"arrayElement({identities}, {other}) = arrayElement({identities}, {index})"
        first = f"arrayFirstIndex({other} -> {matching}, {indices})"
        last = f"arrayLastIndex({other} -> {matching}, {indices})"
        # The preflight above certified the same value type. Render only the
        # retained last value: overwritten values need no writer conversion.
        item = cast(
            "str",
            native_json_writer_leaf_sql(
                f"arrayElement({values}, {last})", item_type, encoder=encoder
            ),
        )
        # SDK dict construction keeps first insertion order and last value.
        # Prepared null/NaN dict values are omitted by the native V2 writer.
        selected = f"arrayFilter({index} -> {first} = {index} AND {item} != 'null', {indices})"
        pair = f"concat(arrayElement({keys}, {index}), ':', {item})"
        return (
            f"concat('{{', arrayStringConcat(arrayMap({index} -> {pair}, {selected}), ','), '}}')"
        )

    return encoder.bind("tuple(" + ", ".join(vectors) + ")", render)


def native_json_writer_leaf_sql(  # noqa: C901, PLR0911 -- native writer scalar/wrapper/container codec dispatch.
    value: str, native: str, *, encoder: OpaqueEncoder
) -> str | None:
    """Render prepared primitives, arrays and string-key maps as JSON text.

    Native SDK integers always use Int64, irrespective of source signedness.
    The public insert normalization removes scalar NaNs before the V2 writer.
    Infinity is rejected before writing under the explicit native JSON replay
    policy; callers must convert it in source SQL.
    """
    parsed = parse_native_type(native)
    family = parsed.name
    if family == "nullable":
        child = native_json_writer_leaf_sql(
            f"assumeNotNull({value})", parsed.arguments[0], encoder=encoder
        )
        return None if child is None else f"if(isNull({value}), 'null', {child})"
    if family == "lowcardinality":
        return native_json_writer_leaf_sql(value, parsed.arguments[0], encoder=encoder)
    if family == "array":
        return _array_text(value, parsed.arguments[0], encoder)
    if family == "map":
        return _map_text(value, parsed.arguments, encoder)
    if family == "nothing":
        return "'null'"
    if family.startswith(("int", "uint")):
        return f"toString(accurateCast(assumeNotNull({value}), 'Int64'))"
    if family == "bool":
        return f"if({value}, 'true', 'false')"
    if family == "string":
        if encoder.context.get("strings_as_bytes"):
            return None
        return encoder.quote(encoder.string(f"toString({value})", node=False))
    if family in {"float32", "float64"}:
        floating = f"toFloat64(assumeNotNull({value}))"
        rendered = python_float_text_expression(floating)
        bounded = (
            f"substring({rendered}, 1 + throwIf(isInfinite({floating}), "
            "'Native JSON infinity replay requires explicit SQL conversion'))"
        )
        return f"if(isNaN({floating}), 'null', {bounded})"
    return None
