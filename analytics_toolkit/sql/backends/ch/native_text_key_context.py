"""Python mapping identity for typed and dynamically decoded native CH keys."""

from __future__ import annotations

from typing import TYPE_CHECKING, Callable

from sqlglot import exp, parse_one

from analytics_toolkit.sql.backends.nested_types import nested_descriptor
from analytics_toolkit.sql.backends.type_resolution import parse_native_type

from .native_text_key_identity import key_identity
from .native_text_map_keys import map_pair_hashable, map_pair_identity, map_pair_nan
from .native_text_read_formats import effective_source_carrier, numeric_format_node_expression
from .native_text_timestamps import native_json_key_timestamp
from .storage_types import logical_storage_type

if TYPE_CHECKING:
    from .native_text_opaque import OpaqueEncoder


def _literal(value: str) -> str:
    return "'" + value.replace("\\", "\\\\").replace("'", "\\'") + "'"


def _concat(*values: str) -> str:
    return "concat(" + ", ".join(values) + ")"


def _dispatch(  # noqa: PLR0913 -- immutable carrier and dispatch policy travel together.
    value: str,
    native: str,
    encoder: OpaqueEncoder,
    callback: Callable[[str, str, bool], str | None],
    *,
    decoded: bool,
    fallback: str,
) -> str | None:
    parsed = parse_native_type(native)
    dynamic = parsed.name == "dynamic"
    if dynamic:
        path = encoder.paths.get(value)
        inventory = encoder.context.get("dynamic_types", {})
        if path not in inventory:
            return None
        members = inventory[path]
    else:
        members = parsed.arguments
    kind = "dynamic" if dynamic else "variant"
    branches: list[str] = []
    for member in members:
        if member == "None":
            continue
        selected = encoder.source_child(
            f"{kind}Element({value}, {_literal(member)})", value, (kind, member)
        )
        expression = callback(selected, member, decoded or dynamic)
        if expression is None:
            return None
        branches.extend(
            (f"{kind}Type({value}) = toTypeName(assumeNotNull({selected}))", expression)
        )
    return "multiIf(" + ", ".join([*branches, fallback]) + ")" if branches else fallback


def _named(native: str) -> bool:
    parsed = parse_one(native, read="clickhouse", into=exp.DataType)
    return any(isinstance(field, exp.ColumnDef) for field in parsed.expressions)


def _named_mapping(native: str, encoder: OpaqueEncoder) -> bool:
    if not _named(native):
        return False
    if encoder.context.get("tuple_format") == "json":
        return False
    return bool(
        encoder.context.get(
            "named_tuples_as_map",
            encoder.context.get("driver") == "http"
            and encoder.context.get("tuple_format") != "tuple",
        )
    )


def key_hashable_condition(  # noqa: C901, PLR0911 -- direct cases mirror Python mapping key families.
    value: str, native: str, encoder: OpaqueEncoder, *, decoded: bool = False
) -> str | None:
    if effective_source_carrier(value, native, encoder.context) is not None:
        return "true"
    logical = logical_storage_type(native)
    if logical != native:
        return key_hashable_condition(value, logical, encoder, decoded=decoded)
    parsed = parse_native_type(native)
    if parsed.name in {"nullable", "lowcardinality"}:
        selected = encoder.source_child(f"assumeNotNull({value})", value)
        child = key_hashable_condition(selected, parsed.arguments[0], encoder, decoded=decoded)
        return None if child is None else f"if(isNull({value}), true, {child})"
    if parsed.name in {"dynamic", "variant"}:
        return _dispatch(
            value,
            native,
            encoder,
            lambda selected, child, raw: key_hashable_condition(
                selected, child, encoder, decoded=raw
            ),
            decoded=decoded,
            fallback="true",
        )
    kind, fields = nested_descriptor(native)
    if kind == "map" and not decoded:
        return map_pair_hashable(value, native, encoder)
    if kind in {"array", "map"} or parsed.name in {
        "json",
        "object",
        "linestring",
        "multilinestring",
        "qbit",
    }:
        return "false"
    if kind == "tuple":
        if _named(native) and encoder.context.get("tuple_format") == "json":
            return "true"
        if _named_mapping(native, encoder):
            return "false"
        checks = []
        for index, (_, child) in enumerate(fields):
            selected = encoder.source_child(
                f"tupleElement({value}, {index + 1})", value, ("tuple", index + 1)
            )
            check = key_hashable_condition(selected, child, encoder, decoded=decoded)
            if check is None:
                return None
            checks.append(check)
        return "(" + " AND ".join(checks) + ")" if checks else "true"
    return "true"


def key_nan_condition(  # noqa: C901, PLR0911 -- NULL and recursive carrier families have distinct NaN rules.
    value: str, native: str, encoder: OpaqueEncoder, *, decoded: bool = False
) -> str | None:
    if effective_source_carrier(value, native, encoder.context) is not None:
        return "false"
    logical = logical_storage_type(native)
    if logical != native:
        return key_nan_condition(value, logical, encoder, decoded=decoded)
    parsed = parse_native_type(native)
    if parsed.name in {"nullable", "lowcardinality"}:
        selected = encoder.source_child(f"assumeNotNull({value})", value)
        child = key_nan_condition(selected, parsed.arguments[0], encoder, decoded=decoded)
        return None if child is None else f"if(isNull({value}), false, {child})"
    if parsed.name in {"dynamic", "variant"}:
        return _dispatch(
            value,
            native,
            encoder,
            lambda selected, child, raw: key_nan_condition(selected, child, encoder, decoded=raw),
            decoded=decoded,
            fallback="false",
        )
    if parsed.name in {"float32", "float64", "bfloat16"}:
        selected = f"toFloat32({value})" if parsed.name == "bfloat16" else value
        return f"ifNull(isNaN({selected}), false)"
    kind, fields = nested_descriptor(native)
    if kind == "map" and not decoded:
        return map_pair_nan(value, native, encoder)
    if kind == "tuple":
        if _named(native) and encoder.context.get("tuple_format") == "json":
            return "false"
        checks = []
        for index, (_, child) in enumerate(fields):
            selected = encoder.source_child(
                f"tupleElement({value}, {index + 1})", value, ("tuple", index + 1)
            )
            check = key_nan_condition(selected, child, encoder, decoded=decoded)
            if check is None:
                return None
            checks.append(check)
        return "(" + " OR ".join(checks) + ")" if checks else "false"
    return "false"


def key_identity_expression(  # noqa: C901, PLR0911, PLR0912, PLR0913 -- exact carrier identity dispatch spans numeric, tuple and transport policies.
    value: str,
    native: str,
    encoder: OpaqueEncoder,
    *,
    decoded: bool = False,
    numeric: bool = False,
    depth: int = 0,
) -> str | None:
    view = effective_source_carrier(value, native, encoder.context)
    if view is not None:
        semantic, expression = view
        if parse_native_type(semantic).base.name == "string":
            return numeric_format_node_expression(value, native, encoder=encoder)
        encoded = (
            key_identity(expression, semantic)
            if numeric
            else encoder.tag("int", encoder.quote(f"toString({expression})"))
        )
        if encoded is not None and parse_native_type(semantic).name == "nullable":
            missing = _literal('["null"]')
            return f"if(isNull({expression}), {missing}, {encoded})"
        return encoded
    logical = logical_storage_type(native)
    if logical != native:
        return key_identity_expression(
            value, logical, encoder, decoded=decoded, numeric=numeric, depth=depth + 1
        )
    parsed = parse_native_type(native)
    if parsed.name in {"nullable", "lowcardinality"}:
        selected = encoder.source_child(f"assumeNotNull({value})", value)
        child = key_identity_expression(
            selected,
            parsed.arguments[0],
            encoder,
            decoded=decoded,
            numeric=numeric,
            depth=depth + 1,
        )
        missing = _literal('["null"]')
        return None if child is None else f"if(isNull({value}), {missing}, {child})"
    if parsed.name in {"dynamic", "variant"}:
        return _dispatch(
            value,
            native,
            encoder,
            lambda selected, child, raw: key_identity_expression(
                selected, child, encoder, decoded=raw, numeric=True, depth=depth + 1
            ),
            decoded=decoded,
            fallback=_literal('["null"]'),
        )
    kind, fields = nested_descriptor(native)
    if kind == "map" and not decoded:
        return map_pair_identity(value, native, encoder, numeric=numeric)
    if (
        kind in {"array", "map"}
        or parsed.name in {"json", "object", "linestring", "multilinestring", "qbit"}
        or (kind == "tuple" and _named_mapping(native, encoder))
    ):
        return _literal("unhashable-source-key")
    if kind == "tuple":
        # A json-format named Tuple is an encoded bytes carrier, not a tuple.
        if _named(native) and encoder.context.get("tuple_format") == "json":
            return encoder.node(value, native, depth)
        parts = [_literal("[")]
        for index, (_, child) in enumerate(fields):
            selected = encoder.source_child(
                f"tupleElement({value}, {index + 1})", value, ("tuple", index + 1)
            )
            encoded = key_identity_expression(
                selected, child, encoder, decoded=decoded, numeric=numeric, depth=depth + 1
            )
            if encoded is None:
                return None
            if index:
                parts.append(_literal(","))
            parts.append(encoded)
        return encoder.tag("tuple", _concat(*parts, _literal("]")))
    if numeric:
        if parsed.name in {"enum8", "enum16"} and encoder.read_format(parsed.name) == "int":
            return key_identity(f"toInt64({value})", "Int64")
        if parsed.name in {"date", "date32"} and encoder.read_format(parsed.name) == "int":
            return key_identity(f"toInt64({encoder.date_integer(value, parsed.name)})", "Int64")
        if parsed.name == "ipv4" and encoder.read_format(parsed.name) == "int":
            return key_identity(f"toUInt32({value})", "UInt32")
        if (
            decoded
            and parsed.name in {"datetime", "datetime64"}
            and encoder.read_format(parsed.name) == "int"
        ):
            return key_identity(encoder.ticks(value, parsed.name), "Int64")
        identity = (
            key_identity(f"toFloat32({value})", "Float32")
            if parsed.name == "bfloat16"
            else key_identity(value, native)
        )
        if identity is not None:
            return identity
    if parsed.name == "bfloat16":
        from .native_text_opaque import (  # noqa: PLC0415 -- codec bridge avoids a runtime import cycle.
            raw_float_node_expression,
        )

        # Its SDK finalizer always returns a plain float, independently of
        # registered Float32 formatting and the exact Float32 decoder patch.
        normalized = f"if({value} = 0, toFloat32(0), toFloat32({value}))"
        return raw_float_node_expression(normalized, encoder=encoder)
    if parsed.name in {"float32", "float64"}:
        value = encoder.source_child(f"if({value} = 0, toFloat64(0), {value})", value)
    if decoded:
        from .native_text_opaque import (  # noqa: PLC0415 -- source carrier bridge avoids an import cycle.
            _dynamic_timestamp,
            _dynamic_value,
            _dynamic_zone,
        )

        if parsed.name in {"datetime", "datetime64"} and encoder.read_format(parsed.name) != "int":
            if (
                encoder.context.get("driver") == "native"
                and "json" in encoder.paths.get(value, ())[1:]
            ):
                return native_json_key_timestamp(value, native, encoder)
            timestamp = _dynamic_timestamp(value, native, encoder, node=False)
            if timestamp is None:
                return None
            aware = _dynamic_zone(value, native, encoder) is not None
            return _concat(_literal("datetime-aware:" if aware else "datetime-naive:"), timestamp)
        return _dynamic_value(value, native, encoder, source_label=None, depth=depth)
    return encoder.node(value, native, depth)
