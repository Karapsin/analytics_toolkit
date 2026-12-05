"""Exact ClickHouse opaque-family text through transport-aware SQL dispatch.

No selected value enters Python. Variant member declarations are metadata; their
values are decoded by the same primitive/container SQL encoders as typed columns.
"""

from __future__ import annotations

import json
from typing import Any, Callable, Protocol
from urllib.parse import unquote

from sqlglot import exp, parse_one

from analytics_toolkit.sql.backends.nested_types import nested_descriptor
from analytics_toolkit.sql.backends.type_resolution import parse_native_type

from .native_json_containers import has_dictionary
from .native_json_timezone import native_json_timezone_offset
from .native_json_timezone_descriptor import (
    native_json_system_timezone,
    native_json_timezone_descriptor,
)
from .native_text_read_formats import (
    numeric_format_node_expression,
    numeric_format_top_expression,
)
from .native_text_special import special_node_expression, special_top_expression
from .storage_types import logical_storage_type


def _child_path(path: tuple[Any, ...], token: tuple[Any, ...]) -> tuple[Any, ...]:
    return (*path, *token)


def source_path(column_sql: str) -> tuple[Any, ...]:
    """Stable root identity for quoted column SQL; values are never inspected."""
    column = parse_one(column_sql, read="clickhouse")
    if not isinstance(column, exp.Column):
        message = "Dynamic source metadata requires a column identifier."
        raise ValueError(message)  # noqa: TRY004 -- text is valid Python input, but invalid column SQL.
    return (column.name,)


def named_tuple_type(native: str) -> bool:
    """Distinguish declared names from generated positional descriptor labels."""
    parsed = parse_one(native, read="clickhouse", into=exp.DataType)
    return any(isinstance(field, exp.ColumnDef) for field in parsed.expressions)


def dynamic_type_sources(
    column_sql: str, source_type: str, *, path: tuple[Any, ...] = ()
) -> dict[tuple[Any, ...], str]:
    """Dynamic leaves mapped to stable paths and server-only scalar expressions.

    Each returned expression can contain ARRAY JOIN and is selected independently
    by the metadata collector against its owned immutable raw source checkpoint.
    """
    path = path or source_path(column_sql)
    logical = logical_storage_type(source_type)
    if logical != source_type:
        return dynamic_type_sources(column_sql, logical, path=path)
    parsed = parse_native_type(source_type)
    if parsed.name in {"nullable", "lowcardinality"}:
        selected = f"assumeNotNull({column_sql})" if parsed.name == "nullable" else column_sql
        return dynamic_type_sources(selected, parsed.arguments[0], path=path)
    if parsed.name == "dynamic":
        return {path: column_sql}
    result: dict[tuple[Any, ...], str] = {}
    if parsed.name == "variant":
        for member in parsed.arguments:
            selected = f"variantElement({column_sql}, {_literal(member)})"
            result.update(
                dynamic_type_sources(selected, member, path=_child_path(path, ("variant", member)))
            )
        return result
    kind, fields = nested_descriptor(source_type)
    children: list[tuple[tuple[Any, ...], str, str]] = []
    if kind == "array":
        children = [(("array",), f"arrayJoin({column_sql})", fields[0][1])]
    elif kind == "tuple":
        children = [
            (("tuple", index + 1), f"tupleElement({column_sql}, {index + 1})", native)
            for index, (_, native) in enumerate(fields)
        ]
    elif kind == "map":
        children = [
            ((token,), f"arrayJoin({function}({column_sql}))", native)
            for token, function, native in (
                ("mapkey", "mapKeys", fields[0][1]),
                ("mapvalue", "mapValues", fields[1][1]),
            )
        ]
    for token, selected, native in children:
        result.update(dynamic_type_sources(selected, native, path=_child_path(path, token)))
    return result


def dynamic_member_sources(
    path: tuple[Any, ...], column_sql: str, member_type: str
) -> dict[tuple[Any, ...], str]:
    """Expand an observed member into additional metadata-only Dynamic leaves."""
    selected = f"dynamicElement({column_sql}, {_literal(member_type)})"
    return dynamic_type_sources(
        selected, member_type, path=_child_path(path, ("dynamic", member_type))
    )


def source_json_serializer() -> str:
    """Identify the installed HTTP carrier serializer without inspecting data."""
    from clickhouse_connect.datatypes.container import any_to_json  # noqa: PLC0415

    module = getattr(any_to_json, "__module__", "")
    name = getattr(any_to_json, "__name__", "")
    if module == "orjson":
        return "orjson"
    if module == "ujson" or name == "_ujson_to_json":
        return "ujson"
    if module == "json" or name == "_pyjson_to_json":
        return "python"
    return module + "." + name


class OpaqueEncoder(Protocol):
    context: dict[str, Any]
    paths: dict[str, tuple[Any, ...]]

    def node(self, expression: str, native: str, depth: int = 0) -> str: ...

    def top(self, expression: str, native: str, source_label: str | None = None) -> str: ...

    def variable(self) -> str: ...

    def quote(self, expression: str) -> str: ...

    def float_hex(self, expression: str) -> str: ...

    def tag(self, name: str, *values: str) -> str: ...

    def string(self, expression: str, *, node: bool, fixed: bool = False) -> str: ...

    def ticks(self, expression: str, name: str) -> str: ...

    def date_integer(self, expression: str, name: str) -> str: ...

    def read_format(self, name: str) -> str: ...

    def timestamp(self, ticks: str, scale: int) -> str: ...

    def source_child(self, expression: str, parent: str, token: tuple[Any, ...] = ()) -> str: ...

    def bind(self, expression: str, body: Callable[[str], str]) -> str: ...

    def constant(self, literal_sql: str) -> str: ...


def _literal(value: str) -> str:
    return "'" + value.replace("\\", "\\\\").replace("'", "\\'") + "'"


def _concat(*values: str) -> str:
    return "concat(" + ", ".join(values) + ")"


def _unicode_unit(number: str) -> str:
    return _concat(_literal("\\u"), f"leftPad(lower(hex({number})), 4, '0')")


def _json_string(value: str, serializer: str, encoder: OpaqueEncoder) -> str:
    if serializer == "orjson":
        return encoder.quote(value)
    char = encoder.variable()
    index = encoder.variable()
    padded = _concat(char, "unhex('00000000')")
    octets = [f"reinterpretAsUInt8(substring({padded}, {index}, 1))" for index in range(1, 5)]
    first, second, third, fourth = octets
    tail2 = f"bitAnd({second}, 63)"
    tail3 = f"bitAnd({third}, 63)"
    tail4 = f"bitAnd({fourth}, 63)"
    ordinal = (
        f"multiIf(length({char}) = 1, {first}, length({char}) = 2, "
        f"bitAnd({first}, 31) * 64 + {tail2}, length({char}) = 3, "
        f"bitAnd({first}, 15) * 4096 + {tail2} * 64 + {tail3}, "
        f"bitAnd({first}, 7) * 262144 + {tail2} * 4096 + {tail3} * 64 + {tail4})"
    )
    base = f"substring({encoder.quote(char)}, 2, length({encoder.quote(char)}) - 2)"
    high = f"(bitShiftRight({ordinal} - 65536, 10) + 55296)"
    low = f"(bitAnd({ordinal} - 65536, 1023) + 56320)"
    pair = _concat(_unicode_unit(high), _unicode_unit(low))
    escaped = f"if({ordinal} > 65535, {pair}, {_unicode_unit(ordinal)})"
    escaped = f"if({ordinal} >= 128, {escaped}, {base})"
    if serializer == "ujson":
        slash = _literal("\\/")
        escaped = f"if({char} = '/', {slash}, {escaped})"
    positions = f"range(1, lengthUTF8({value}) + 1)"
    chars = f"arrayMap({index} -> substringUTF8({value}, {index}, 1), {positions})"
    body = f"arrayStringConcat(arrayMap({char} -> {escaped}, {chars}), '')"
    return _concat(_literal('"'), body, _literal('"'))


def _json_literal(value: str, serializer: str) -> str:
    encoded = json.dumps(value, ensure_ascii=serializer != "orjson", separators=(",", ":"))
    return _literal(encoded.replace("/", "\\/") if serializer == "ujson" else encoded)


def _json_object(fields: list[tuple[str, str]], serializer: str) -> str:
    pairs = [
        _concat(_json_literal(name, serializer), _literal(":"), value) for name, value in fields
    ]
    parts = [_literal("{")]
    for index, pair in enumerate(pairs):
        if index:
            parts.append(_literal(","))
        parts.append(pair)
    return _concat(*parts, _literal("}"))


def _json_value(value: str, native: str, serializer: str, encoder: OpaqueEncoder) -> str | None:  # noqa: C901, PLR0911, PLR0912 -- transport scalar/container codec dispatch mirrors SDK carrier families.
    logical = logical_storage_type(native)
    if logical != native:
        return _json_value(value, logical, serializer, encoder)
    parsed = parse_native_type(native)
    name = parsed.name
    if name == "nullable":
        child = _json_value(f"assumeNotNull({value})", parsed.arguments[0], serializer, encoder)
        return None if child is None else f"if(isNull({value}), 'null', {child})"
    if name == "lowcardinality":
        return _json_value(value, parsed.arguments[0], serializer, encoder)
    if name == "nothing":
        return "'null'"
    if name == "bool":
        return f"if({value}, 'true', 'false')"
    if name.startswith(("int", "uint")):
        text = f"toString({value})"
        if serializer == "orjson":
            invalid = f"({value} < -9223372036854775808 OR {value} > 18446744073709551615)"
            text = (
                f"substring({text}, 1 + throwIf({invalid}, "
                "'HTTP JSON integer exceeds serializer range'))"
            )
        return text
    if name in {"string", "fixedstring"}:
        if encoder.context.get("strings_as_bytes") or (
            name == "fixedstring" and encoder.context.get("fixed_strings_as_bytes", True)
        ):
            return None
        text = encoder.string(f"toString({value})", node=False, fixed=name == "fixedstring")
        return _json_string(text, serializer, encoder)
    if name in {"enum8", "enum16"}:
        return (
            f"toString(toInt64({value}))"
            if encoder.read_format(name) == "int"
            else _json_string(f"toString({value})", serializer, encoder)
        )
    if name in {"date", "date32", "uuid", "ipv4", "ipv6"}:
        source_format = encoder.read_format(name)
        if source_format == "int" and name == "ipv4":
            return f"toString(toUInt32({value}))"
        if source_format == "string" or (
            serializer == "orjson" and name in {"date", "date32", "uuid"}
        ):
            return _json_string(f"toString({value})", serializer, encoder)
        return None
    if name in {"datetime", "datetime64"} and serializer == "orjson":
        scale = int(parsed.arguments[0]) if name == "datetime64" else 0
        return _json_object(
            [
                ("ticks", f"toString({encoder.ticks(value, name)})"),
                ("scale", str(scale)),
                ("timezone", _literal('"UTC"')),
                ("offset_naive", "'false'"),
                ("wall_time", "'false'"),
            ],
            serializer,
        )
    kind, fields = nested_descriptor(native)
    if kind == "array":
        variable = encoder.variable()
        child = _json_value(variable, fields[0][1], serializer, encoder)
        if child is None:
            return None
        body = f"arrayStringConcat(arrayMap({variable} -> {child}, {value}), ',')"
        return _concat(_literal("["), body, _literal("]"))
    if kind == "tuple":
        # Nested named Tuples use the same active json read format, yielding
        # bytes before the outer serializer; supported serializers reject bytes.
        if named_tuple_type(native):
            return None
        items = [
            _json_value(f"tupleElement({value}, {index + 1})", child, serializer, encoder)
            for index, (_, child) in enumerate(fields)
        ]
        if any(item is None for item in items):
            return None
        parts = [_literal("[")]
        for index, item in enumerate(items):
            if index:
                parts.append(_literal(","))
            parts.append(str(item))
        return _concat(*parts, _literal("]"))
    return None


def _tuple_json(column_sql: str, source_type: str, encoder: OpaqueEncoder) -> str | None:
    if encoder.context.get("driver") != "http" or encoder.context.get("tuple_format") != "json":
        return None
    serializer = encoder.context.get("json_serializer")
    if serializer not in {"orjson", "ujson", "python"}:
        return None
    kind, fields = nested_descriptor(source_type)
    if kind != "tuple" or not fields or not named_tuple_type(source_type):
        return None
    values = [
        (name, _json_value(f"tupleElement({column_sql}, {index + 1})", child, serializer, encoder))
        for index, (name, child) in enumerate(fields)
    ]
    if any(value is None for _, value in values):
        return None
    return _json_object([(name, str(value)) for name, value in values], serializer)


def _envelope(node: str, source_label: str, *, encoder: OpaqueEncoder | None = None) -> str:
    nested = bool(encoder and encoder.context.get("_native_nested_conversion"))
    prefix = (
        json.dumps(
            {"v": 1, "backend": "" if nested else "ch", "type": "" if nested else source_label},
            ensure_ascii=False,
            separators=(",", ":"),
        )[:-1]
        + ',"value":'
    )
    return _concat(_literal(prefix), node, _literal("}"))


def _dynamic_zone(value: str, native: str, encoder: OpaqueEncoder) -> str | None:
    parsed = parse_native_type(native)
    path = encoder.paths.get(value, ())
    column = path[0] if path else None
    overrides = encoder.context.get("dynamic_column_timezones", {}) or {}
    if column in overrides:
        zone = overrides[column]
    elif len(parsed.arguments) > (1 if parsed.name == "datetime64" else 0):
        zone = parse_one(parsed.arguments[-1], read="clickhouse").this
    else:
        zone = encoder.context["dynamic_default_timezone"]
    if zone in {"UTC", "Etc/UTC", "GMT", "Etc/GMT", "Z"} and encoder.context.get(
        "dynamic_utc_naive", encoder.context.get("dynamic_tz_mode", "naive_utc") == "naive_utc"
    ):
        return None
    return None if zone is None else str(zone)


def _dynamic_timestamp(
    value: str, native: str, encoder: OpaqueEncoder, *, node: bool
) -> str | None:
    if "dynamic_default_timezone" not in encoder.context:
        return None
    parsed = parse_native_type(native)
    scale = int(parsed.arguments[0]) if parsed.name == "datetime64" else 0
    ticks = f"toInt128({encoder.ticks(value, parsed.name)})"
    factor = 10**scale
    seconds = (
        f"(intDiv({ticks}, {factor}) - if({ticks} < 0 AND modulo({ticks}, {factor}) != 0, 1, 0))"
    )
    micros = f"({seconds} * 1000000 + intDiv(({ticks} - {seconds} * {factor}) * 1000000, {factor}))"
    zone = _dynamic_zone(value, native, encoder)
    offset = f"timezoneOffset(toTimeZone({value}, {_literal(zone)}))" if zone else "0"
    wall = f"({micros} + ({offset}) * 1000000)"
    raw = wall if node else micros
    whole = f"intDiv({raw} - modulo({raw}, 1000000), 1000000)"
    whole_text, fractional_text = encoder.timestamp(whole, 0), encoder.timestamp(raw, 6)
    text = f"if(modulo({raw}, 1000000) = 0, {whole_text}, {fractional_text})"
    if node or zone is None:
        text = f"replaceRegexpOne({text}, '[+]00:00$', '')"
    invalid = (
        f"({seconds} < -62135596800 OR {seconds} > 253402300799 "
        f"OR ({seconds} + ({offset})) < -62135596800 "
        f"OR ({seconds} + ({offset})) > 253402300799)"
    )
    text = (
        f"substring({text}, 1 + throwIf({invalid}, "
        "'Dynamic timestamp exceeds source datetime range'))"
    )
    if not node:
        return text
    descriptor = (
        _literal("null")
        if zone is None
        else _literal(json.dumps(["named", zone], ensure_ascii=False, separators=(",", ":")))
    )
    return encoder.tag("datetime", encoder.quote(text), descriptor, "'0'")


def _native_json_timestamp(value: str, native: str, encoder: OpaqueEncoder) -> str | None:
    parsed = parse_native_type(native)
    scale = int(parsed.arguments[0]) if parsed.name == "datetime64" else 0
    zone_index = 1 if parsed.name == "datetime64" else 0
    aware = len(parsed.arguments) > zone_index
    if not aware and encoder.context.get("native_json_naive_timezone") is None:
        return None
    zone = (
        str(parse_one(parsed.arguments[-1], read="clickhouse").this)
        if aware
        else str(encoder.context["native_json_naive_timezone"])
    )
    quotient = f"(toFloat64({encoder.ticks(value, parsed.name)}) / toFloat64({10**scale}))"

    def rounded(seconds: str) -> str:
        whole = f"floor({seconds})"
        micros = f"roundBankers(({seconds} - {whole}) * 1000000)"
        return f"(toInt128({whole}) * 1000000 + toInt128({micros}))"

    raw = encoder.bind(quotient, rounded)

    def encode(micros: str, timezone: str) -> str:
        offset = f"tupleElement({timezone}, 1)"
        fold = f"toString(tupleElement({timezone}, 2))"
        wall = f"({micros} + toInt128({offset}) * 1000000)"
        whole = f"(intDiv({wall}, 1000000) - if({wall} < 0 AND modulo({wall}, 1000000) != 0, 1, 0))"
        seconds_text = encoder.timestamp(whole, 0)
        fractional_text = encoder.timestamp(wall, 6)
        text = f"if(modulo({wall}, 1000000) = 0, {seconds_text}, {fractional_text})"
        text = f"replaceRegexpOne({text}, '[+]00:00$', '')"
        descriptor = (
            native_json_timezone_descriptor(micros, zone, offset_sql=offset, encoder=encoder)
            if aware
            else _literal("null")
        )
        node = encoder.tag("datetime", encoder.quote(text), descriptor, fold)
        invalid = (
            f"({micros} < -62135596800000000 OR {micros} > 253402300799999999 "
            f"OR {wall} < -62135596800000000 OR {wall} > 253402300799999999)"
        )
        return (
            f"substring({node}, 1 + throwIf({invalid}, "
            "'JSON timestamp exceeds source datetime range'))"
        )

    def source_timezone(micros: str) -> str:
        if not aware and encoder.context.get("native_json_naive_timezone_mode") == "system":
            return native_json_system_timezone(micros, zone, encoder=encoder)
        return f"tuple({native_json_timezone_offset(micros, zone, constant=encoder.constant)}, 0)"

    return encoder.bind(
        raw, lambda micros: encoder.bind(source_timezone(micros), lambda info: encode(micros, info))
    )


def _dynamic_value(  # noqa: C901, PLR0911, PLR0912, PLR0915 -- transport carrier recursion must distinguish every native family.
    value: str, native: str, encoder: OpaqueEncoder, *, source_label: str | None, depth: int
) -> str | None:
    formatted = (
        numeric_format_node_expression(value, native, encoder=encoder)
        if source_label is None
        else numeric_format_top_expression(value, native, encoder=encoder)
    )
    if formatted is not None:
        return formatted
    logical = logical_storage_type(native)
    if logical != native:
        return _dynamic_value(value, logical, encoder, source_label=source_label, depth=depth + 1)
    parsed = parse_native_type(native)
    name = parsed.name
    node = source_label is None
    if name == "nullable":
        selected = encoder.source_child(f"assumeNotNull({value})", value)
        child = _dynamic_value(
            selected, parsed.arguments[0], encoder, source_label=source_label, depth=depth + 1
        )
        missing = _literal('["null"]') if node else "NULL"
        return None if child is None else f"if(isNull({value}), {missing}, {child})"
    if name == "lowcardinality":
        return _dynamic_value(
            value, parsed.arguments[0], encoder, source_label=source_label, depth=depth + 1
        )
    if name in {"json", "object"}:
        encoded = _json_node(value, native, encoder, depth)
        return (
            encoded
            if node or encoded is None
            else _envelope(encoded, str(source_label), encoder=encoder)
        )
    if name == "dynamic":
        return _dynamic(value, native, encoder=encoder, source_label=source_label, depth=depth)
    if name in {"datetime", "datetime64"}:
        if encoder.context.get("driver") == "native" and "json" in encoder.paths.get(value, ()):
            return _native_json_timestamp(value, native, encoder)
        if encoder.read_format(name) == "int":
            return (
                encoder.node(encoder.ticks(value, name), "Int64", depth)
                if node
                else f"toString({encoder.ticks(value, name)})"
            )
        return _dynamic_timestamp(value, native, encoder, node=node)
    if name in {"float32", "float64"}:
        ordinary = (
            encoder.node(value, native, depth) if node else encoder.top(value, native, source_label)
        )
        missing = _literal('["float","nan"]') if node else "NULL"
        return f"if(isNaN({value}), {missing}, {ordinary})"
    kind, fields = nested_descriptor(native)
    if kind == "array":
        item = encoder.source_child(encoder.variable(), value, ("array",))
        child = _dynamic_value(item, fields[0][1], encoder, source_label=None, depth=depth + 1)
        if child is None:
            return None
        body = f"arrayStringConcat(arrayMap({item} -> {child}, {value}), ',')"
        encoded = encoder.tag("array", _concat(_literal("["), body, _literal("]")))
    elif kind == "tuple":
        if named_tuple_type(native) and encoder.context.get("tuple_format") == "json":
            return None
        values = []
        for index, (_, child_type) in enumerate(fields):
            child_value = encoder.source_child(
                f"tupleElement({value}, {index + 1})", value, ("tuple", index + 1)
            )
            child = _dynamic_value(
                child_value, child_type, encoder, source_label=None, depth=depth + 1
            )
            if child is None:
                return None
            values.append(child)
        named = named_tuple_type(native) and bool(
            encoder.context.get(
                "named_tuples_as_map",
                encoder.context.get("driver") == "http"
                and encoder.context.get("tuple_format", "native") != "tuple",
            )
        )
        if named:
            values = [
                _concat(
                    _literal("["),
                    encoder.tag("str", _literal(json.dumps(field, ensure_ascii=False))),
                    _literal(","),
                    child,
                    _literal("]"),
                )
                for (field, _), child in zip(fields, values)
            ]
        parts = [_literal("[")]
        for index, child in enumerate(values):
            if index:
                parts.append(_literal(","))
            parts.append(child)
        kind_tag = "map" if named else "tuple"
        content = _concat(*parts, _literal("]"))
        encoded = encoder.tag(kind_tag, content)
        if (
            not named
            and encoder.context.get("driver") == "native"
            and "json" in encoder.paths.get(value, ())
        ):
            condition = has_dictionary(value, native, encoder=encoder)
            if condition is None:
                return None
            if condition != "false":
                array = encoder.tag("array", content)
                encoded = array if condition == "true" else f"if({condition}, {array}, {encoded})"
    elif kind == "map":
        return _dynamic_map(value, fields, encoder, source_label=source_label, depth=depth)
    elif name == "variant":
        return _dynamic_variant(value, native, encoder, source_label=source_label, depth=depth)
    else:
        return (
            encoder.node(value, native, depth) if node else encoder.top(value, native, source_label)
        )
    return encoded if node else _envelope(encoded, str(source_label), encoder=encoder)


def _dynamic_variant(
    value: str, native: str, encoder: OpaqueEncoder, *, source_label: str | None, depth: int
) -> str | None:
    branches: list[str] = []
    for member in parse_native_type(native).arguments:
        selected = encoder.source_child(
            f"variantElement({value}, {_literal(member)})", value, ("variant", member)
        )
        child = _dynamic_value(
            selected, member, encoder, source_label=source_label, depth=depth + 1
        )
        if child is None:
            return None
        branches.extend((f"variantType({value}) = toTypeName(assumeNotNull({selected}))", child))
    branches.append(_literal('["null"]') if source_label is None else "NULL")
    return "multiIf(" + ", ".join(branches) + ")"


def _dynamic_map(
    value: str,
    fields: list[tuple[str, str]],
    encoder: OpaqueEncoder,
    *,
    source_label: str | None,
    depth: int,
) -> str | None:
    from .native_text_key_context import (  # noqa: PLC0415 -- carrier bridge avoids a module import cycle.
        key_hashable_condition,
        key_identity_expression,
        key_nan_condition,
    )

    key_type, item_type = fields[0][1], fields[1][1]
    keys, values = f"mapKeys({value})", f"mapValues({value})"
    key = encoder.source_child(encoder.variable(), value, ("mapkey",))
    item_value = encoder.source_child(encoder.variable(), value, ("mapvalue",))
    key_node = _dynamic_value(key, key_type, encoder, source_label=None, depth=depth + 1)
    equality = key_identity_expression(key, key_type, encoder, decoded=True, depth=depth + 1)
    is_nan = key_nan_condition(key, key_type, encoder, decoded=True)
    hashable = key_hashable_condition(key, key_type, encoder, decoded=True)
    item = _dynamic_value(item_value, item_type, encoder, source_label=None, depth=depth + 1)
    if any(part is None for part in (key_node, equality, is_nan, hashable, item)):
        return None
    vectors = [
        f"arrayMap({key} -> {part}, {keys})" for part in (key_node, equality, is_nan, hashable)
    ]
    vectors.append(f"arrayMap({item_value} -> {item}, {values})")

    def render(bound: str) -> str:
        nodes, identities, nans, valid, values = [
            f"tupleElement({bound}, {index})" for index in range(1, 6)
        ]
        index, other, present = encoder.variable(), encoder.variable(), encoder.variable()
        indices = f"range(1, length({identities}) + 1)"
        nan = f"arrayElement({nans}, {index})"
        matching = f"arrayElement({identities}, {other}) = arrayElement({identities}, {index})"
        first = f"arrayFirstIndex({other} -> {matching}, {indices})"
        last = f"if({nan}, {index}, arrayLastIndex({other} -> {matching}, {indices}))"
        selected = f"arrayFilter({index} -> {nan} OR {first} = {index}, {indices})"
        pair = _concat(
            _literal("["),
            f"arrayElement({nodes}, {index})",
            _literal(","),
            f"arrayElement({values}, {last})",
            _literal("]"),
        )
        contents = f"arrayStringConcat(arrayMap({index} -> {pair}, {selected}), ',')"
        encoded = encoder.tag("map", _concat(_literal("["), contents, _literal("]")))
        result = (
            encoded if source_label is None else _envelope(encoded, source_label, encoder=encoder)
        )
        invalid = f"arrayExists({present} -> NOT {present}, {valid})"
        return (
            f"substring({result}, 1 + throwIf({invalid}, 'Dynamic map source has unhashable keys'))"
        )

    return encoder.bind("tuple(" + ", ".join(vectors) + ")", render)


def _dynamic(
    value: str, native: str, *, encoder: OpaqueEncoder, source_label: str | None, depth: int
) -> str | None:
    if parse_native_type(native).name != "dynamic" or (
        encoder.context.get("driver", "native") != "http"
        and "json" not in encoder.paths.get(value, ())
    ):
        return None
    path = encoder.paths.get(value)
    inventory = encoder.context.get("dynamic_types", {})
    if path not in inventory:
        return None
    branches: list[str] = []
    for member in inventory[path]:
        if member == "None":
            continue
        selected = encoder.source_child(
            f"dynamicElement({value}, {_literal(member)})", value, ("dynamic", member)
        )
        child = _dynamic_value(
            selected, member, encoder, source_label=source_label, depth=depth + 1
        )
        if child is None:
            return None
        branches.extend((f"dynamicType({value}) = toTypeName(assumeNotNull({selected}))", child))
    fallback = _literal('["null"]') if source_label is None else "NULL"
    return "multiIf(" + ", ".join([*branches, fallback]) + ")" if branches else fallback


def raw_http_geo_expression(
    column_sql: str,
    source_type: str,
    *,
    encoder: OpaqueEncoder,
    source_label: str | None,
    depth: int = 0,
) -> str | None:
    """HTTP geometric classes delegate to unpatched global Float64 readers."""
    if encoder.context.get("driver") != "http":
        return None
    aliases = {
        "point": "Tuple(Float64, Float64)",
        "ring": "Array(Tuple(Float64, Float64))",
        "linestring": "Array(Tuple(Float64, Float64))",
        "polygon": "Array(Array(Tuple(Float64, Float64)))",
        "multilinestring": "Array(Array(Tuple(Float64, Float64)))",
        "multipolygon": "Array(Array(Array(Tuple(Float64, Float64))))",
    }
    logical = aliases.get(parse_native_type(source_type).name)
    return (
        None
        if logical is None
        else _dynamic_value(column_sql, logical, encoder, source_label=source_label, depth=depth)
    )


def raw_float_node_expression(column_sql: str, *, encoder: OpaqueEncoder) -> str:
    """A plain Python floating carrier, independent of Float read-format hooks."""
    finite = encoder.tag("float", encoder.quote(encoder.float_hex(column_sql)))
    nan = _literal('["float","nan"]')
    return f"if(isNaN({column_sql}), {nan}, {finite})"


def raw_float_top_expression(column_sql: str, *, encoder: OpaqueEncoder, source_label: str) -> str:
    """Typed text for an always-numeric plain float (BFloat16/QBit codecs)."""
    encoded = _envelope(
        raw_float_node_expression(column_sql, encoder=encoder), source_label, encoder=encoder
    )
    return f"if(isNaN({column_sql}), NULL, {encoded})"


def _variant(
    column_sql: str,
    source_type: str,
    *,
    encoder: OpaqueEncoder,
    depth: int,
    source_label: str | None,
) -> str | None:
    if encoder.context.get("driver", "native") != "http":
        # clickhouse-driver's column factory does not implement Variant.
        return None
    parsed = parse_native_type(source_type)
    if parsed.name != "variant" or not parsed.arguments:
        return None
    branches: list[str] = []
    for member in parsed.arguments:
        literal = _literal(member)
        selected = encoder.source_child(
            f"variantElement({column_sql}, {literal})", column_sql, ("variant", member)
        )
        encoded = (
            encoder.node(selected, member, depth + 1)
            if source_label is None
            else encoder.top(selected, member, source_label)
        )
        canonical = f"toTypeName(assumeNotNull({selected}))"
        branches.extend((f"variantType({column_sql}) = {canonical}", encoded))
    branches.append(_literal('["null"]') if source_label is None else "NULL")
    return "multiIf(" + ", ".join(branches) + ")"


def json_leaf_carrier_stable(native: str, *, driver: str) -> bool:
    """Whether HTTP promotion/shared storage preserves this leaf carrier family."""
    if driver != "http":
        return True
    # The HTTP shared-data decoder only implements these binary discriminators.
    # Other logical types have transport-layout-dependent bytes carriers.
    name = parse_native_type(native).name
    return name in {"string", "bool", "float32", "float64"} or name.startswith(("int", "uint"))


def _json_node(value: str, native: str, encoder: OpaqueEncoder, depth: int) -> str | None:  # noqa: C901 -- metadata trie branches mirror conditional JSON object membership.
    if parse_native_type(native).name not in {"json", "object"}:
        return None
    if encoder.read_format("json") == "string":
        return None  # A selected serializer mode has its own bytes-carrier policy.
    path = encoder.paths.get(value)
    inventory = encoder.context.get("json_paths", {})
    if path not in inventory:
        return None
    trie: dict[str | None, Any] = {}
    for raw_path, members in inventory[path].items():
        branch = trie
        segments = raw_path.split(".")
        if encoder.context.get("driver") == "http":
            segments = [unquote(segment) for segment in segments]
        for segment in segments:
            branch = branch.setdefault(segment, {})
        branch[None] = (raw_path, members)
    all_paths = f"JSONAllPaths({value})"

    def leaf(raw_path: str, members: tuple[str, ...]) -> str | None:
        dynamic = encoder.source_child(
            f"toDynamic(getSubcolumn({value}, {_literal(raw_path)}))", value, ("json", raw_path)
        )
        branches: list[str] = []
        for member in members:
            if not json_leaf_carrier_stable(
                member, driver=str(encoder.context.get("driver", "native"))
            ):
                return None
            selected = encoder.source_child(
                f"dynamicElement({dynamic}, {_literal(member)})", dynamic, ("dynamic", member)
            )
            child = _dynamic_value(selected, member, encoder, source_label=None, depth=depth + 1)
            if child is None:
                return None
            branches.extend(
                (f"dynamicType({dynamic}) = toTypeName(assumeNotNull({selected}))", child)
            )
        return (
            "multiIf(" + ", ".join([*branches, _literal('["null"]')]) + ")"
            if branches
            else _literal('["null"]')
        )

    def render(branch: dict[str | None, Any]) -> tuple[str, str] | None:
        pairs: list[str] = []
        present: list[str] = []
        for name in sorted(key for key in branch if key is not None):
            child = render(branch[name])
            if child is None:
                return None
            exists, encoded = child
            key = encoder.tag("str", _literal(json.dumps(name, ensure_ascii=False)))
            pair = _concat(_literal("["), key, _literal(","), encoded, _literal("]"))
            pairs.append(f"if({exists}, {pair}, '')")
            present.append(exists)
        joined = "''"
        if pairs:
            item = encoder.variable()
            joined = (
                f"arrayStringConcat(arrayFilter({item} -> {item} != '', [{', '.join(pairs)}]), ',')"
            )
        encoded = encoder.tag("map", _concat(_literal("["), joined, _literal("]")))
        exists = "(" + " OR ".join(present) + ")" if present else "false"
        if None in branch:
            raw_path, members = branch[None]
            leaf_sql = leaf(raw_path, members)
            if leaf_sql is None:
                return None
            leaf_exists = f"has({all_paths}, {_literal(raw_path)})"
            encoded = f"if({leaf_exists}, {leaf_sql}, {encoded})"
            exists = f"({leaf_exists} OR {exists})"
        return exists, encoded

    result = render(trie)
    return None if result is None else result[1]


def opaque_node_expression(
    column_sql: str,
    source_type: str,
    *,
    encoder: OpaqueEncoder,
    depth: int = 0,
) -> str | None:
    """Return an encode_value JSON fragment for a supported opaque carrier."""
    json_node = _json_node(column_sql, source_type, encoder, depth)
    if json_node is not None:
        return json_node
    tuple_json = _tuple_json(column_sql, source_type, encoder)
    if tuple_json is not None:
        return encoder.tag("bytes", encoder.quote(f"base64Encode({tuple_json})"))
    dynamic = _dynamic(column_sql, source_type, encoder=encoder, source_label=None, depth=depth)
    if dynamic is not None:
        return dynamic
    variant = _variant(column_sql, source_type, encoder=encoder, depth=depth, source_label=None)
    if variant is not None:
        return variant
    return special_node_expression(column_sql, source_type, encoder=encoder, depth=depth)


def opaque_top_expression(
    column_sql: str,
    source_type: str,
    *,
    encoder: OpaqueEncoder,
    source_label: str | None = None,
) -> str | None:
    """Return exact top-level String conversion, keeping the outer type label."""
    json_node = _json_node(column_sql, source_type, encoder, 0)
    if json_node is not None:
        return _envelope(
            json_node, source_type if source_label is None else source_label, encoder=encoder
        )
    tuple_json = _tuple_json(column_sql, source_type, encoder)
    if tuple_json is not None:
        return tuple_json
    label = source_type if source_label is None else source_label
    dynamic = _dynamic(column_sql, source_type, encoder=encoder, source_label=label, depth=0)
    if dynamic is not None:
        return dynamic
    variant = _variant(column_sql, source_type, encoder=encoder, depth=0, source_label=label)
    if variant is not None:
        return variant
    return special_top_expression(column_sql, source_type, encoder=encoder, source_label=label)
