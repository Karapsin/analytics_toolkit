"""Render a decoded binary64 float as Python str() entirely in ClickHouse SQL.

ClickHouse 26.3's writeFloatTextFastPath uses Dragonbox shortest digits, with
nearest-even parsing and nearest-even final digit ties. Those match CPython's
dtoa(mode=0). Its integer shortcut covers only exact integers below 2**53;
their fixed digits also agree. Normalize notation rather than round the value.

Primary implementation references:
https://github.com/ClickHouse/ClickHouse/blob/v26.3.15.4-lts/src/IO/WriteHelpers.cpp
https://github.com/ClickHouse/dragonbox/tree/923705af6fd953aa948fc175f6020b15f7359838
https://github.com/python/cpython/blob/v3.14.0/Python/pystrtod.c
"""

from __future__ import annotations


def _bind(expression: str, variable: str, body: str) -> str:
    return f"arrayElement(arrayMap({variable} -> {body}, [{expression}]), 1)"


def _concat(*parts: str) -> str:
    return "concat(" + ", ".join(parts) + ")"


def _finite(digits: str, exponent: str, sign: str) -> str:
    count = f"length({digits})"
    mantissa = (
        f"if({count} = 1, {digits}, concat(substring({digits}, 1, 1), '.', substring({digits}, 2)))"
    )
    exponent_digits = f"toString(abs({exponent}))"
    scientific = _concat(
        sign,
        mantissa,
        "'e'",
        f"if({exponent} >= 0, '+', '-')",
        f"leftPad({exponent_digits}, greatest(2, length({exponent_digits})), '0')",
    )
    # Clamped counts keep every branch well-defined even when the server does
    # not short-circuit IF expressions for a scientific-notation value.
    leading = _concat(sign, "'0.'", f"repeat('0', greatest(0, -{exponent} - 1))", digits)
    integral = _concat(sign, f"rightPad({digits}, greatest(0, {exponent} + 1), '0')", "'.0'")
    fraction = _concat(
        sign,
        f"substring({digits}, 1, greatest(0, {exponent} + 1))",
        "'.'",
        f"substring({digits}, greatest(1, {exponent} + 2))",
    )
    fixed = f"if({exponent} < 0, {leading}, if({exponent} + 1 >= {count}, {integral}, {fraction}))"
    return (
        f"if({digits} = '0', concat({sign}, '0.0'), "
        f"if({exponent} < -4 OR {exponent} >= 16, {scientific}, {fixed}))"
    )


def python_float_text_expression(expression: str) -> str:
    """Return Python's float spelling; callers choose SQL-NULL read semantics.

    Float32 callers promote their stored binary32 value to Float64, just as the
    HTTP SDK exposes that decoded value as a Python float. assumeNotNull avoids
    invalid Nullable(Array(...)) intermediates; an outer caller handles NULL.
    """
    value = "_atk_pyfloat_value"
    wire = "_atk_pyfloat_wire"
    parts = "_atk_pyfloat_parts"
    components = "_atk_pyfloat_components"
    decimal = "_atk_pyfloat_decimal"
    coefficient = f"arrayElement({parts}, 1)"
    all_digits = f"tupleElement({components}, 1)"
    nonzero = f"replaceRegexpOne({all_digits}, '^0+', '')"
    trimmed = f"replaceRegexpOne({nonzero}, '0+$', '')"
    digits = f"tupleElement({decimal}, 1)"
    exponent = f"tupleElement({decimal}, 2)"
    sign = f"if(bitShiftRight(reinterpretAsUInt64({value}), 63) = 1, '-', '')"
    rendered = (
        f"if(isNaN({value}), 'nan', if(isInfinite({value}), concat({sign}, 'inf'), "
        f"{_finite(digits, exponent, sign)}))"
    )
    decimal_components = (
        f"tuple(if(length({trimmed}) = 0, '0', {trimmed}), "
        f"toInt32(tupleElement({components}, 2)) - 2 "
        f"- toInt32(length({all_digits}) - length({nonzero})) "
        f"+ tupleElement({components}, 3))"
    )
    raw_components = (
        f"tuple(replaceAll({coefficient}, '.', ''), "
        f"if(position({coefficient}, '.') = 0, length({coefficient}) + 1, "
        f"position({coefficient}, '.')), toInt32OrZero(arrayElement({parts}, 2)))"
    )
    return _bind(
        f"toFloat64(assumeNotNull({expression}))",
        value,
        _bind(
            f"lower(toString({value}))",
            wire,
            _bind(
                f"splitByChar('e', replaceRegexpOne({wire}, '^[+-]', ''))",
                parts,
                _bind(raw_components, components, _bind(decimal_components, decimal, rendered)),
            ),
        ),
    )
