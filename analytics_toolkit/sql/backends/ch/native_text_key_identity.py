"""Exact Python numeric map-key equality using server-side rational identities.

Finite values are sign * coefficient * 2**power2 * 5**power5, with the
coefficient coprime to both primes. UInt256 holds every native coefficient;
exponents retain subnormal binary fractions without constructing denominators.
The caller handles NULL, NaN occurrence identity and nonnumeric tuple members.
"""

from __future__ import annotations

from dataclasses import dataclass
from hashlib import sha256

from analytics_toolkit.sql.backends.type_resolution import (
    decimal_domain,
    integer_domain,
    parse_native_type,
)


def key_identity(expression_sql: str, native_type: str) -> str | None:
    """Return a numeric identity for a nonnull native scalar, or None otherwise.

    Dynamic/Variant callers already require a server newer than arrayFold's
    introduction in ClickHouse 23.10. Homogeneous older-server maps need not use
    this helper. NaN tokens must never group separate NaN key occurrences.
    """
    native = parse_native_type(native_type).base
    value = f"assumeNotNull({expression_sql})"
    token = sha256((expression_sql + "\0" + native_type).encode()).hexdigest()[:12]
    builder = _Identity("_atk_numeric_" + token)
    sign = f"if({value} < 0, '-', '+')"
    if native.name in {"bool", "boolean"}:
        coefficient = f"if({value}, toUInt256(1), toUInt256(0))"
        return builder.rational(coefficient, "0", "0", "'+'")
    if integer_domain(native_type, backend="ch") is not None:
        coefficient = f"toUInt256(replaceRegexpOne(toString({value}), '^-', ''))"
        return builder.rational(coefficient, "0", "0", sign)
    decimal = decimal_domain(native_type)
    if decimal is not None:
        scale = decimal[1]
        coefficient = f"toUInt256(replaceRegexpAll(toDecimalString({value}, {scale}), '[.-]', ''))"
        return builder.rational(coefficient, str(-scale), str(-scale), sign)
    if native.name in {"float32", "float64"}:
        return builder.floating(value)
    return None


@dataclass(frozen=True)
class _Identity:
    prefix: str

    def rational(self, coefficient: str, power2: str, power5: str, sign: str) -> str:
        state, reduced = self.prefix + "_state", self.prefix + "_reduced"
        number = f"tupleElement({state}, 1)"
        twos, fives = f"tupleElement({state}, 2)", f"tupleElement({state}, 3)"
        divisible2 = f"{number} != 0 AND modulo({number}, toUInt256(2)) = 0"
        divisible5 = f"{number} != 0 AND modulo({number}, toUInt256(5)) = 0"
        step = (
            f"if({divisible2}, tuple(intDiv({number}, toUInt256(2)), {twos} + 1, {fives}), "
            f"if({divisible5}, tuple(intDiv({number}, toUInt256(5)), {twos}, {fives} + 1), "
            f"{state}))"
        )
        # Each division removes at least one bit: 256 steps cover UInt256 max.
        fold = (
            f"arrayFold(({state}, {self.prefix}_unused) -> {step}, range(256), "
            f"tuple({coefficient}, toInt64({power2}), toInt64({power5})))"
        )
        result = (
            f"if(tupleElement({reduced}, 1) = 0, 'numeric:0', "
            f"concat('numeric:', {sign}, toString(tupleElement({reduced}, 1)), ':', "
            f"toString(tupleElement({reduced}, 2)), ':', toString(tupleElement({reduced}, 3))))"
        )
        return f"arrayElement(arrayMap({reduced} -> {result}, [{fold}]), 1)"

    def floating(self, value: str) -> str:
        bits = self.prefix + "_bits"
        exponent = f"bitAnd(bitShiftRight({bits}, 52), 2047)"
        fraction = f"bitAnd({bits}, 4503599627370495)"
        coefficient = f"toUInt256(if({exponent} = 0, {fraction}, {fraction} + 4503599627370496))"
        power2 = f"if({exponent} = 0, toInt64(-1074), toInt64({exponent}) - 1075)"
        sign = f"if(bitShiftRight({bits}, 63) = 0, '+', '-')"
        finite = self.rational(coefficient, power2, "0", sign)
        special = f"if({fraction} != 0, 'numeric:nan', concat('numeric:', {sign}, 'inf'))"
        result = f"if({exponent} = 2047, {special}, {finite})"
        return (
            f"arrayElement(arrayMap({bits} -> {result}, "
            f"[reinterpretAsUInt64(toFloat64({value}))]), 1)"
        )
