"""Exact native Trino text serialization without fetching selected row payloads.

Only native type metadata is inspected in Python. The generated expression runs
inside the source engine and implements the version-one exact-values wire tree.
"""

from __future__ import annotations

import json
from typing import Any

from analytics_toolkit.sql.backends.nested_types import nested_descriptor
from analytics_toolkit.sql.backends.trino import native_text_temporal
from analytics_toolkit.sql.backends.type_resolution import parse_native_type

from .native_text_decimal import decimal_tag_text

_INTEGER = {"tinyint", "smallint", "integer", "int", "bigint"}
_TEXT = {"varchar", "char", "ipaddress"}
_FLOAT = {"real", "double", "double precision"}
_PLAIN = _INTEGER | _TEXT | {"decimal", "uuid", "date"}
_MAP_FIELD_COUNT = 2


def _literal(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def _concat(*parts: str) -> str:
    return "concat(" + ", ".join(parts) + ")"


def _json_quote(value: str) -> str:
    # Native JSON generators may use uppercase hex escapes; construct the
    # exact json.dumps escapes without deeply nested per-character REPLACE.
    short = {8: "\\b", 9: "\\t", 10: "\\n", 12: "\\f", 13: "\\r"}
    keys = [f"chr({code})" for code in range(32)] + [_literal("\\"), _literal('"')]
    escaped_controls = [short.get(code, f"\\u{code:04x}") for code in range(32)]
    values = [_literal(item) for item in [*escaped_controls, "\\\\", '\\"']]
    lookup = f"MAP(ARRAY[{', '.join(keys)}], ARRAY[{', '.join(values)}])"
    pattern = _literal(r'(["\\\x00-\x1f])')
    escaped = (
        f"regexp_replace({value}, {pattern}, "
        f"_atk_json_escape -> element_at({lookup}, _atk_json_escape[1]))"
    )
    return _concat(_literal('"'), escaped, _literal('"'))


def _string_value(value: str) -> str:
    return f"CAST({value} AS VARCHAR)"


def _source_string(value: str, native: str) -> str:
    parsed = parse_native_type(native).base
    text = _string_value(value)
    # CHAR's protocol carrier is padded to the declared width, regardless of
    # whether the session's CHAR-to-VARCHAR coercion pads or strips its value.
    if parsed.name == "char" and parsed.arguments:
        return f"rpad({text}, {int(parsed.arguments[0])}, ' ')"
    return text


def _tag(tag: str, value: str) -> str:
    return _concat(_literal("[" + json.dumps(tag) + ","), value, _literal("]"))


def _float_hex(value: str) -> str:
    # REAL is exposed by Trino's JSON protocol as its shortest decimal string,
    # then decoded by the installed SDK using Python float(), i.e. binary64.
    # Reparse that same native VARCHAR representation before inspecting bits.
    number = f"CAST(CAST({value} AS VARCHAR) AS DOUBLE)"
    bits = f"from_big_endian_64(to_ieee754_64({number}))"
    exponent = f"bitwise_and(bitwise_right_shift({bits}, 52), 2047)"
    fraction = f"bitwise_and({bits}, 4503599627370495)"
    fraction_hex = f"lower(substr(to_hex(to_big_endian_64({fraction})), 4))"
    power = f"({exponent} - 1023)"
    signed_power = _concat(f"IF({power} >= 0, '+', '')", f"CAST({power} AS VARCHAR)")
    normal = _concat(_literal("0x1."), fraction_hex, _literal("p"), signed_power)
    subnormal = _concat(_literal("0x0."), fraction_hex, _literal("p-1022"))
    finite = (
        f"CASE WHEN {exponent} = 0 AND {fraction} = 0 THEN '0x0.0p+0' "
        f"WHEN {exponent} = 0 THEN {subnormal} ELSE {normal} END"
    )
    magnitude = f"IF(is_infinite({number}), 'inf', {finite})"
    signed = _concat(f"IF({bits} < 0, '-', '')", magnitude)
    return f"IF(is_nan({number}), 'nan', {signed})"


def _join_array(value: str, child: str, depth: int, *, tag: str) -> str | None:
    variable = f"_atk_text_{depth}"
    encoded = _encoded(variable, child, depth + 1)
    if encoded is None:
        return None
    body = f"array_join(transform({value}, {variable} -> {encoded}), ',')"
    return _tag(tag, _concat(_literal("["), body, _literal("]")))


def _row(value: str, fields: list[tuple[str, str]], depth: int) -> str | None:
    encoded = [
        _encoded(f"({value})[{index + 1}]", native, depth + 1)
        for index, (_, native) in enumerate(fields)
    ]
    if any(item is None for item in encoded):
        return None
    body = [_literal("[")]
    for index, item in enumerate(encoded):
        if index:
            body.append(_literal(","))
        body.append(str(item))
    return _tag("tuple", _concat(*body, _literal("]")))


def _map(value: str, fields: list[tuple[str, str]], depth: int) -> str | None:
    variable = f"_atk_text_{depth}"
    key = _encoded(f"{variable}[1]", fields[0][1], depth + 1)
    item = _encoded(f"{variable}[2]", fields[1][1], depth + 1)
    if key is None or item is None:
        return None
    pair = _concat(_literal("["), key, _literal(","), item, _literal("]"))
    body = f"array_join(transform(map_entries({value}), {variable} -> {pair}), ',')"
    return _tag("map", _concat(_literal("["), body, _literal("]")))


def _scalar_encoded(value: str, native: str) -> str | None:
    parsed = parse_native_type(native).base
    family = parsed.name
    if family == "unknown":
        # UNKNOWN is Trino's null-only type, including ARRAY[]/NULL fields.
        return "'[\"null\"]'"
    if family in _PLAIN:
        tag = "int" if family in _INTEGER else "str" if family in _TEXT else family
        text = (
            decimal_tag_text(value, native)
            if family == "decimal"
            else _source_string(value, native)
            if family in _TEXT
            else _string_value(value)
        )
        return _tag(tag, _json_quote(text))
    if family == "boolean":
        return _tag("bool", _string_value(value))
    if family in _FLOAT:
        return _tag("float", _json_quote(_float_hex(value)))
    special = {
        "varbinary": ("bytes", f"to_base64({value})"),
        "json": ("json_document", f"json_format({value})"),
    }.get(family)
    return _tag(special[0], _json_quote(special[1])) if special is not None else None


def _nonnull_encoded(value: str, native: str, depth: int) -> str | None:
    scalar = _scalar_encoded(value, native)
    if scalar is not None:
        return scalar
    temporal = native_text_temporal.encoded_value_expression(value, native, quote=_json_quote)
    if temporal is not None:
        return temporal
    kind, fields = nested_descriptor(native)
    if kind == "array" and len(fields) == 1:
        return _join_array(value, fields[0][1], depth, tag="array")
    if kind == "map" and len(fields) == _MAP_FIELD_COUNT:
        return _map(value, fields, depth)
    if kind == "row":
        return _row(value, fields, depth)
    return None


def _encoded(value: str, native: str, depth: int) -> str | None:
    expression = _nonnull_encoded(value, native, depth)
    return None if expression is None else f"IF({value} IS NULL, '[\"null\"]', {expression})"


def native_text_expression(
    column_sql: str, source_type: str, *, context: dict[str, Any] | None = None
) -> str | None:
    """Return the exact typed_text SQL expression, or None for an unproved type.

    Scalar SQL NULL stays NULL; nested nulls retain their tagged identity. Map
    entries keep the engine/protocol order and ROW values keep tuple identity.
    """
    nested = bool(context and context.get("_native_nested_conversion"))
    parsed = parse_native_type(source_type).base
    family = parsed.name
    if family == "unknown":
        return "CAST(NULL AS VARCHAR)"
    temporal = (
        native_text_temporal.top_text_expression(column_sql, source_type, nested_conversion=True)
        if nested
        else native_text_temporal.top_text_expression(column_sql, source_type)
    )
    if temporal is not None:
        return temporal
    if family in _PLAIN:
        expression = _source_string(column_sql, source_type)
    elif family == "json":
        expression = f"json_format({column_sql})"
    elif family == "varbinary":
        expression = _concat(_literal("base64:"), f"to_base64({column_sql})")
    else:
        encoded = _nonnull_encoded(column_sql, source_type, 0)
        if encoded is None:
            return None
        prefix = (
            json.dumps(
                {
                    "v": 1,
                    "backend": "" if nested else "trino",
                    "type": "" if nested else source_type,
                },
                ensure_ascii=False,
                separators=(",", ":"),
            )[:-1]
            + ',"value":'
        )
        expression = _concat(_literal(prefix), encoded, _literal("}"))
    if family in _FLOAT:
        # The exact Trino source SDK maps NaN to ordinary Python float('nan'),
        # which typed_text treats as missing at the top level, but not nested.
        return (
            f"IF({column_sql} IS NULL OR is_nan(CAST({column_sql} AS DOUBLE)), NULL, {expression})"
        )
    return f"IF({column_sql} IS NULL, NULL, {expression})"


def supports_native_text(source_type: str) -> bool:
    return native_text_expression("_atk_text_value", source_type) is not None


def _validation(value: str, native: str, depth: int) -> str | None:
    temporal = native_text_temporal.validation_condition(value, native)
    if parse_native_type(native).base.name == "date":
        year = f"year({value})"
        temporal = f"({value} IS NULL OR ({year} >= 1 AND {year} <= 9999))"
    if temporal is not None:
        return temporal
    kind, fields = nested_descriptor(native)
    if kind == "map" and nested_descriptor(fields[0][1])[0]:
        return f"({value} IS NULL OR cardinality({value}) = 0)"
    if kind in {"array", "map"}:
        variable = f"_atk_validate_{depth}"
        if kind == "array":
            condition = _validation(variable, fields[0][1], depth + 1)
            source = value
        else:
            checks = [
                _validation(f"{variable}[{index + 1}]", child, depth + 1)
                for index, (_, child) in enumerate(fields)
            ]
            condition = " AND ".join(check for check in checks if check is not None) or None
            source = f"map_entries({value})"
        return (
            None
            if condition is None
            else f"({value} IS NULL OR all_match({source}, {variable} -> ({condition})))"
        )
    if kind == "row":
        checks = [
            _validation(f"({value})[{index + 1}]", child, depth + 1)
            for index, (_, child) in enumerate(fields)
        ]
        applicable = [check for check in checks if check is not None]
        if not applicable:
            return None
        return f"({value} IS NULL OR ({' AND '.join(applicable)}))"
    return "TRUE" if _nonnull_encoded(value, native, depth) is not None else None


def validation_condition(column_sql: str, source_type: str) -> str | None:
    """Null-safe exact-reader validity check, evaluated before target mutation."""
    return _validation(column_sql, source_type, 0)
