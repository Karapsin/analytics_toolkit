"""Render nested native DECIMAL leaves as the exact SDK Decimal spelling."""

from __future__ import annotations

from analytics_toolkit.sql.backends.type_resolution import parse_native_type

_FIXED_EXPONENT_LIMIT = 6


def decimal_tag_text(value: str, native: str) -> str:
    parsed = parse_native_type(native).base
    scale = int(parsed.arguments[1]) if len(parsed.arguments) > 1 else 0
    fixed = f"CAST({value} AS VARCHAR)"
    if scale <= _FIXED_EXPONENT_LIMIT:
        return fixed
    unsigned = f"regexp_replace({fixed}, '^-', '')"
    fraction = f"substr({unsigned}, 3)"
    digits = f"regexp_replace({fraction}, '^0+', '')"
    mantissa = (
        f"concat(substr({digits}, 1, 1), "
        f"IF(length({digits}) > 1, concat('.', substr({digits}, 2)), ''))"
    )
    scientific = (
        f"concat(IF({value} < 0, '-', ''), {mantissa}, 'E-', "
        f"CAST(length({fraction}) - length({digits}) + 1 AS VARCHAR))"
    )
    return (
        f"CASE WHEN {value} = 0 THEN '0E-{scale}' "
        f"WHEN abs({value}) < DECIMAL '0.000001' THEN {scientific} ELSE {fixed} END"
    )
