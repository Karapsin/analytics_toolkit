"""Lossless native temporal staging through connector-supported VARCHAR columns.

Native type metadata builds the expressions. Selected values stay in Trino;
containers carry positional JSON arrays whose scalar leaves are native strings.
"""

from __future__ import annotations

from analytics_toolkit.sql.backends.nested_types import nested_descriptor
from analytics_toolkit.sql.backends.type_resolution import parse_native_type

_TEMPORAL = {
    "timestamp",
    "timestamp with time zone",
    "timestamp without time zone",
    "time",
    "time with time zone",
    "time without time zone",
    "interval day to second",
    "interval year to month",
}


def contains_temporal(native: str) -> bool:
    """Whether a native field requires a temporal-safe server staging carrier."""
    if parse_native_type(native).base.name in _TEMPORAL:
        return True
    return any(contains_temporal(child) for _name, child in nested_descriptor(native)[1])


def _leaf_wire(value: str, native: str) -> str:
    family = parse_native_type(native).base.name
    if family == "timestamp with time zone":
        fields = f"ARRAY[CAST(at_timezone({value}, 'UTC') AS VARCHAR), timezone({value})]"
        return f"IF({value} IS NULL, NULL, json_format(CAST({fields} AS JSON)))"
    if family == "varbinary":
        return f"to_base64({value})"
    if family == "json":
        return f"json_format({value})"
    if family == "interval day to second":
        return f"CAST(to_milliseconds({value}) AS VARCHAR)"
    if family == "interval year to month":
        return f"CAST((CAST(year({value}) AS BIGINT) * 12 + month({value})) AS VARCHAR)"
    return f"CAST({value} AS VARCHAR)"


def _leaf_restore(value: str, native: str) -> str:
    family = parse_native_type(native).base.name
    if family == "timestamp with time zone":
        instant = f"json_extract_scalar({value}, '$[0]')"
        zone = f"json_extract_scalar({value}, '$[1]')"
        return f"at_timezone(CAST({instant} AS {native}), {zone})"
    expressions = {
        "varbinary": f"from_base64({value})",
        "json": f"json_parse({value})",
        "unknown": "NULL",
        "interval day to second": f"(CAST({value} AS BIGINT) * INTERVAL '0.001' SECOND)",
        "interval year to month": f"(CAST({value} AS BIGINT) * INTERVAL '1' MONTH)",
    }
    return expressions.get(family, f"CAST({value} AS {native})")


def _wire_json(value: str, native: str, depth: int) -> str:
    kind, fields = nested_descriptor(native)
    variable = f"_atk_wire_{depth}"
    if kind == "array":
        child = _wire_json(variable, fields[0][1], depth + 1)
        body = f"CAST(transform({value}, {variable} -> {child}) AS JSON)"
    elif kind == "map":
        key = _wire_json(f"{variable}[1]", fields[0][1], depth + 1)
        item = _wire_json(f"{variable}[2]", fields[1][1], depth + 1)
        pair = f"CAST(ARRAY[{key}, {item}] AS JSON)"
        body = f"CAST(transform(map_entries({value}), {variable} -> {pair}) AS JSON)"
    elif kind == "row":
        children = [
            _wire_json(f"({value})[{index + 1}]", child, depth + 1)
            for index, (_name, child) in enumerate(fields)
        ]
        body = f"CAST(ARRAY[{', '.join(children)}] AS JSON)"
    else:
        return f"CAST({_leaf_wire(value, native)} AS JSON)"
    return f"IF({value} IS NULL, CAST(NULL AS JSON), {body})"


def _restore_json(value: str, native: str, depth: int) -> str:
    kind, fields = nested_descriptor(native)
    variable = f"_atk_restore_{depth}"
    values = f"CAST({value} AS ARRAY(JSON))"
    if kind == "array":
        child = _restore_json(variable, fields[0][1], depth + 1)
        body = f"transform({values}, {variable} -> {child})"
    elif kind == "map":
        pair = f"CAST({variable} AS ARRAY(JSON))"
        key = _restore_json(f"({pair})[1]", fields[0][1], depth + 1)
        item = _restore_json(f"({pair})[2]", fields[1][1], depth + 1)
        body = f"map_from_entries(transform({values}, {variable} -> ROW({key}, {item})))"
    elif kind == "row":
        children = [
            _restore_json(f"({values})[{index + 1}]", child, depth + 1)
            for index, (_name, child) in enumerate(fields)
        ]
        body = f"ROW({', '.join(children)})"
    else:
        return _leaf_restore(f"CAST({value} AS VARCHAR)", native)
    null = f"({value} IS NULL OR json_format({value}) = 'null')"
    return f"IF({null}, CAST(NULL AS {native}), CAST({body} AS {native}))"


def _needs_wire(native: str) -> bool:
    if parse_native_type(native).base.name == "json" or contains_temporal(native):
        return True
    return any(_needs_wire(child) for _name, child in nested_descriptor(native)[1])


def wire_expression(column_sql: str, native: str) -> str | None:
    """Encode a temporal-containing field as one unbounded VARCHAR expression."""
    if not _needs_wire(native):
        return None
    if not nested_descriptor(native)[0]:
        return _leaf_wire(column_sql, native)
    return f"json_format({_wire_json(column_sql, native, 0)})"


def restore_expression(column_sql: str, native: str) -> str | None:
    """Restore the exact native source type before applying conversion policy."""
    if not _needs_wire(native):
        return None
    if not nested_descriptor(native)[0]:
        return _leaf_restore(column_sql, native)
    return _restore_json(f"json_parse({column_sql})", native, 0)


def wire_validation_condition(value: str, native: str, depth: int = 0) -> str | None:
    """Require JSON text to survive Trino's canonicalizing native parser exactly."""
    if parse_native_type(native).base.name == "json":
        text = f"json_format({value})"
        return f"({value} IS NULL OR {text} = json_format(json_parse({text})))"
    kind, fields = nested_descriptor(native)
    variable = f"_atk_wire_valid_{depth}"
    if kind == "row":
        checks = [
            wire_validation_condition(f"({value})[{index + 1}]", child, depth + 1)
            for index, (_name, child) in enumerate(fields)
        ]
    elif kind in {"array", "map"}:
        checks = [
            wire_validation_condition(
                variable if kind == "array" else f"{variable}[{index + 1}]", child, depth + 1
            )
            for index, (_name, child) in enumerate(fields)
        ]
    else:
        return None
    required_checks = [check for check in checks if check is not None]
    if not required_checks:
        return None
    condition = " AND ".join(required_checks)
    if kind in {"array", "map"}:
        values = value if kind == "array" else f"map_entries({value})"
        condition = f"all_match({values}, {variable} -> ({condition}))"
    return f"({value} IS NULL OR ({condition}))"
