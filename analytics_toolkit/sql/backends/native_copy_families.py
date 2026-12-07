"""Semantic native copy policies for deliberately normalized scalar conversions."""

from __future__ import annotations

from dataclasses import dataclass
from functools import lru_cache
from typing import Any
from unicodedata import decimal

from .native_copy_types import copy_type
from .type_resolution import NativeType, integer_domain, parse_native_type

_TEXT = {"text", "varchar", "char", "character", "character varying", "string", "fixedstring"}
_FLOAT = {"float", "float32", "float64", "real", "double", "double precision", "float4", "float8"}
_BOOLEAN = {"bool", "boolean"}
_DECIMAL = {"decimal", "numeric", "decimal32", "decimal64", "decimal128", "decimal256"}


def _literal(value: str, backend: str) -> str:
    if backend == "trino" and "\0" in value:
        pieces = value.split("\0")
        return "concat(" + ", chr(0), ".join(_literal(piece, backend) for piece in pieces) + ")"
    escaped = value.replace("'", "''")
    if backend in {"ch", "gp"}:
        escaped = escaped.replace("\\", "\\\\").replace("\0", "\\0")
    return ("E" if backend == "gp" else "") + "'" + escaped + "'"


def _regex(value: str, pattern: str, replacement: str, backend: str) -> str:
    if backend != "trino":
        replacement = replacement.replace("$1", "\\1").replace("$2", "\\2")
    args = f"{value}, {_literal(pattern, backend)}, {_literal(replacement, backend)}"
    if backend == "gp":
        return f"regexp_replace({args}, 'g')"
    return f"{'replaceRegexpAll' if backend == 'ch' else 'regexp_replace'}({args})"


def _matches(value: str, pattern: str, backend: str) -> str:
    literal = _literal(pattern, backend)
    if backend == "gp":
        return f"({value} ~ {literal})"
    return f"{'match' if backend == 'ch' else 'regexp_like'}({value}, {literal})"


@lru_cache(maxsize=2)
def _unicode_digits(*, bmp_only: bool) -> tuple[str, str]:
    original, converted = [], []
    for point in range(128, 65536 if bmp_only else 0x110000):
        try:
            number = decimal(chr(point))
        except ValueError:
            continue
        original.append(chr(point))
        converted.append(str(number))
    return "".join(original), "".join(converted)


def _text_token(
    value: str, backend: str, *, decimal_text: bool = False, python_numeric: bool = False
) -> str:
    if backend in {"ch", "trino"}:
        original, converted = _unicode_digits(bmp_only=backend == "trino" and not python_numeric)
        function = "translateUTF8" if backend == "ch" else "translate"
        value = (
            f"{function}({value}, {_literal(original, backend)}, {_literal(converted, backend)})"
        )
    if backend == "ch" or python_numeric:
        # int/float reject ASCII information separators despite str.isspace();
        # Decimal accepts the full Unicode whitespace set.
        whitespace = "".join(
            chr(point)
            for point in range(0x3100)
            if chr(point).isspace() and (decimal_text or point not in range(0x1C, 0x20))
        )
    elif backend == "gp":
        whitespace = " \t\r\n\v\f"
    elif decimal_text:
        whitespace = ""  # Trino BigDecimal does not trim its VARCHAR input.
    else:
        whitespace = "".join(chr(point) for point in range(33))
    if whitespace:
        value = _regex(value, f"^[{whitespace}]+|[{whitespace}]+$", "", backend)
    return value


def _integer_token(value: str, backend: str, *, python_numeric: bool = False) -> tuple[str, str]:
    token = _text_token(value, backend, python_numeric=python_numeric)
    separators = backend == "ch" or python_numeric
    grammar = r"^[+-]?[0-9]+(_[0-9]+)*$" if separators else r"^[+-]?[0-9]+$"
    valid = _matches(token, grammar, backend)
    if separators:
        token = _regex(token, "_", "", backend)
    token = _regex(token, "^[+]", "", backend)
    token = _regex(token, "^(-?)0+", "$1", backend)
    token = _regex(token, "^-?$", "0", backend)
    return token, valid


def _numeric_token(value: str, backend: str) -> str:
    token = _text_token(value, backend, decimal_text=True)
    return _regex(token, "_", "", backend) if backend == "ch" else token


def _as_text(expression: str, backend: str) -> str:
    return f"CAST({expression} AS {'String' if backend == 'ch' else 'VARCHAR'})"


def _concat(parts: list[str]) -> str:
    return "concat(" + ", ".join(parts) + ")"


def _canonical_decimal(token: str, backend: str, *, signed_zero: bool = False) -> str:
    """Canonicalize coefficient/exponent text, without bounded decimal rounding."""
    token = f"lower({token})"
    mantissa = _regex(token, "e.*$", "", backend)
    coefficient = _regex(mantissa, "[+.-]", "", backend)
    fraction = _regex(mantissa, "^[^.]*[.]?", "", backend)
    no_trailing = _regex(coefficient, "0+$", "", backend)
    significant = _regex(no_trailing, "^0+", "", backend)
    exponent = (
        f"CASE WHEN {_matches(token, 'e', backend)} "
        f"THEN {_regex(token, '^.*e', '', backend)} ELSE '0' END"
    )
    integer = "Int64" if backend == "ch" else "BIGINT"
    scale = (
        f"(CAST({exponent} AS {integer}) - length({fraction}) "
        f"+ length({coefficient}) - length({no_trailing}))"
    )
    sign = f"CASE WHEN {_matches(mantissa, '^[-]', backend)} THEN '-' ELSE '' END"
    finite = _concat([sign, significant, "'e'", _as_text(scale, backend)])
    # The zero branch avoids parsing a huge exponent for an all-zero coefficient.
    zero = f"concat({sign}, '0')" if signed_zero else "'0'"
    canonical = f"CASE WHEN {significant} = '' THEN {zero} ELSE {finite} END"
    return (
        f"CASE WHEN {token} IN ('inf', '+inf', 'infinity', '+infinity') THEN 'infinity' "
        f"WHEN {token} IN ('-inf', '-infinity') THEN '-infinity' "
        f"ELSE {canonical} END"
    )


def _uuid_token(source: str, backend: str) -> str:
    token = _regex(source, "urn:|uuid:", "", backend)
    token = _regex(token, "^[{}]+|[{}]+$", "", backend)
    return f"lower({_regex(token, '-', '', backend)})"


def _uuid_value(source: str, backend: str) -> str:
    token = _uuid_token(source, backend)
    chunks = [
        f"substring({token}, {start}, {size})"
        for start, size in ((1, 8), (9, 4), (13, 4), (17, 4), (21, 12))
    ]
    return _concat(
        [
            part
            for index, chunk in enumerate(chunks)
            for part in (["'-'", chunk] if index else [chunk])
        ]
    )


def copy_value(
    adapter: Any,
    column: str,
    source_type: str,
    target_type: str,
    *,
    source_sql: str | None = None,
) -> str | None:
    """Return an allowed normalization before the final native target CAST."""
    source = adapter.quote_identifier(column) if source_sql is None else source_sql
    source_type = copy_type(adapter.backend, source_type)
    target_type = copy_type(adapter.backend, target_type)
    source_name = parse_native_type(source_type).base.name
    target_name = parse_native_type(target_type).base.name
    integer = integer_domain(target_type, backend=adapter.backend)
    if integer is not None:
        return _integer_copy_value(adapter, source, source_name, target_name)
    if (
        target_name in _BOOLEAN
        and adapter.backend in {"trino", "ch"}
        and (
            source_name in _DECIMAL | _FLOAT
            or integer_domain(source_type, backend=adapter.backend) is not None
        )
    ):
        return f"({source} <> 0)"
    if target_name in _DECIMAL and source_name in _TEXT:
        return _numeric_token(source, adapter.backend)
    if target_name in _FLOAT and source_name in _TEXT and adapter.backend == "ch":
        return _canonical_decimal(
            _numeric_token(source, adapter.backend), adapter.backend, signed_zero=True
        )
    if target_name == "uuid" and source_name in _TEXT:
        return _uuid_value(source, adapter.backend)
    return None


def _integer_copy_value(
    adapter: Any, source: str, source_name: str, target_name: str
) -> str | None:
    if source_name in _TEXT:
        return _integer_token(
            source,
            adapter.backend,
            python_numeric=adapter.backend == "trino" and target_name == "bigint",
        )[0]
    if source_name in _BOOLEAN:
        return f"CASE WHEN {source} IS NULL THEN NULL WHEN {source} THEN 1 ELSE 0 END"
    if source_name in _DECIMAL | _FLOAT and (
        adapter.backend == "ch" or (adapter.backend == "trino" and target_name == "bigint")
    ):
        return f"CASE WHEN {source} < 0 THEN ceil({source}) ELSE floor({source}) END"
    return None


@dataclass(frozen=True)
class _Condition:
    backend: str
    source: str
    source_name: str
    source_type: str
    target: NativeType
    target_type: str
    value: str
    integer: tuple[int, int] | None


def copy_condition(
    adapter: Any,
    column: str,
    source_type: str,
    target_type: str,
    *,
    source_sql: str | None = None,
) -> str | None:
    """Prove semantic conversions without requiring original text spelling."""
    source = adapter.quote_identifier(column) if source_sql is None else source_sql
    source_type = copy_type(adapter.backend, source_type)
    target_type = copy_type(adapter.backend, target_type)
    condition = _Condition(
        backend=adapter.backend,
        source=source,
        source_name=parse_native_type(source_type).base.name,
        source_type=source_type,
        target=parse_native_type(target_type).base,
        target_type=target_type,
        value=copy_value(adapter, column, source_type, target_type, source_sql=source) or source,
        integer=integer_domain(target_type, backend=adapter.backend),
    )
    for policy in (
        _integer_condition,
        _boolean_condition,
        _decimal_condition,
        _float_condition,
        _bounded_text_condition,
        _other_condition,
    ):
        result = policy(condition)
        if result is not None:
            return result
    return None


def _integer_condition(policy: _Condition) -> str | None:
    backend = policy.backend
    source = policy.source
    source_name = policy.source_name
    target_type = policy.target_type
    value = policy.value
    integer = policy.integer
    if integer is None:
        return None
    if source_name in _TEXT:
        canonical, grammar = _integer_token(
            source, backend, python_numeric=backend == "trino" and policy.target.name == "bigint"
        )
        rendered = _as_text(f"CAST({canonical} AS {target_type})", backend)
        return f"({grammar} AND {canonical} = {rendered})"
    if source_name in _FLOAT and not (
        backend == "ch"
        or (backend == "trino" and parse_native_type(target_type).base.name == "bigint")
    ):
        return "FALSE"
    # Exclusive powers-of-two bounds avoid float rounding of MAX_INT.
    lower, upper = str(integer[0]), str(integer[1] + 1)
    if backend == "ch":
        if integer[0] < -(2**63):
            lower = f"CAST('{integer[0]}' AS Int256)"
        if 2**64 < integer[1] + 1 < 2**256:
            upper = f"CAST('{integer[1] + 1}' AS UInt256)"
    elif backend == "trino" and integer[1] + 1 > 2**63 - 1:
        # Trino rejects this as a bare BIGINT literal before coercion.
        upper = f"DECIMAL '{integer[1] + 1}'"
    result = f"({value} >= {lower} AND {value} < {upper})"
    if source_name in _DECIMAL and value == source:
        result += f" AND {source} = floor({source})"
    return result


def _boolean_condition(policy: _Condition) -> str | None:
    backend = policy.backend
    source = policy.source
    source_name = policy.source_name
    source_type = policy.source_type
    target = policy.target
    if target.name not in _BOOLEAN:
        return None
    if source_name in _BOOLEAN:
        return "TRUE"
    if backend in {"trino", "ch"} and (
        source_name in _DECIMAL | _FLOAT or integer_domain(source_type, backend=backend) is not None
    ):
        return "TRUE"
    if source_name in _TEXT and backend in {"gp", "trino"}:
        if backend == "trino":
            return f"lower({source}) IN ('true', 't', '1', 'false', 'f', '0')"
        return f"CAST({source} AS BOOLEAN) IS NOT NULL"
    return "FALSE"


def _decimal_condition(policy: _Condition) -> str | None:
    backend = policy.backend
    source = policy.source
    source_name = policy.source_name
    target = policy.target
    target_type = policy.target_type
    if target.name in _DECIMAL and source_name in _TEXT:
        token = _numeric_token(source, backend)
        converted = _as_text(f"CAST({token} AS {target_type})", backend)
        grammar = _matches(
            token, r"^[+-]?(?:[0-9]+(?:[.][0-9]*)?|[.][0-9]+)(?:[eE][+-]?[0-9]+)?$", backend
        )
        if backend == "gp":
            grammar = (
                f"({grammar} OR lower({token}) IN ('nan', 'inf', '+inf', '-inf', "
                "'infinity', '+infinity', '-infinity'))"
            )
        equivalent = (
            f"{_canonical_decimal(token, backend)} = {_canonical_decimal(converted, backend)}"
        )
        return f"({grammar} AND {equivalent})"
    return None


def _float_condition(policy: _Condition) -> str | None:
    backend = policy.backend
    source = policy.source
    source_name = policy.source_name
    source_type = policy.source_type
    target = policy.target
    if target.name not in _FLOAT:
        return None
    if source_name in _BOOLEAN:
        return "FALSE"
    if source_name in _TEXT:
        return _float_text_condition(policy)
    if source_name in _FLOAT | _DECIMAL or integer_domain(source_type, backend=backend) is not None:
        maximum = (
            "3.4028234663852885981170418348451692544e38"
            if target.name in {"float32", "float4", "real"}
            else "1.7976931348623157e308"
        )
        specials = (
            f"lower({_as_text(source, backend)}) IN ('nan', 'infinity', '-infinity', 'inf', '-inf')"
        )
        return f"(({source} >= -{maximum} AND {source} <= {maximum}) OR {specials})"
    return None


def _float_text_condition(policy: _Condition) -> str:
    backend, source = policy.backend, policy.source
    converted = f"CAST({policy.value} AS {policy.target_type})"
    if backend == "ch":
        token = _text_token(source, backend)
        grammar = _matches(
            token,
            r"^[+-]?(?:[0-9](?:_?[0-9])*(?:[.](?:[0-9](?:_?[0-9])*)?)?|[.][0-9](?:_?[0-9])*)(?:[eE][+-]?[0-9](?:_?[0-9])*)?$",
            backend,
        )
        magnitude = "TRUE"
        if policy.target.name in {"float32", "float4", "real"}:
            magnitude = (
                f"abs(CAST({policy.value} AS Float64)) "
                "<= 3.4028234663852885981170418348451692544e38"
            )
        return f"({grammar} AND isFinite({converted}) AND {magnitude})"
    if backend == "gp":
        token = _text_token(source, backend)
        grammar = _matches(
            token, r"^[+-]?(?:[0-9]+(?:[.][0-9]*)?|[.][0-9]+)(?:[eE][+-]?[0-9]+)?$", backend
        )
        return (
            f"(({grammar} OR lower({token}) IN ('nan', 'inf', '+inf', '-inf', "
            f"'infinity', '+infinity', '-infinity')) AND {converted} IS NOT NULL)"
        )
    explicit = f"trim({source}) IN ('NaN', '+NaN', '-NaN', 'Infinity', '+Infinity', '-Infinity')"
    return f"(is_finite({converted}) OR {explicit})"


def _bounded_text_condition(policy: _Condition) -> str | None:
    target = policy.target
    if (
        target.name in _TEXT - {"fixedstring"}
        and target.arguments
        and target.arguments[0].isdigit()
        and policy.source_name in _TEXT
    ):
        return f"length({policy.source}) <= {int(target.arguments[0])}"
    return None


def _network_condition(policy: _Condition) -> str | None:
    backend = policy.backend
    source = policy.source
    source_name = policy.source_name
    source_type = policy.source_type
    target = policy.target
    target_type = policy.target_type
    if target.name == "uuid" and source_name in _TEXT:
        return _matches(_uuid_token(source, backend), "^[0-9a-f]{32}$", backend)
    if target.name in {"inet", "cidr", "ipaddress", "ipv4", "ipv6"}:
        if source_name in _TEXT:
            return f"CAST({source} AS {target_type}) IS NOT NULL"
        if backend == "ch" and integer_domain(source_type, backend=backend) is not None:
            return f"({source} >= 0 AND {source} < {2 ** (32 if target.name == 'ipv4' else 128)})"
    return None


def _other_condition(policy: _Condition) -> str | None:
    network = _network_condition(policy)
    if network is not None:
        return network
    backend, source = policy.backend, policy.source
    source_name, target = policy.source_name, policy.target
    target_type = policy.target_type
    if target.name == "date" and (
        source_name in _TEXT or source_name.startswith(("timestamp", "datetime"))
    ):
        return "FALSE" if backend == "ch" else f"CAST({source} AS {target_type}) IS NOT NULL"
    if target.name in {"bytea", "varbinary", "binary"}:
        return "TRUE" if source_name in {"bytea", "varbinary", "binary"} else "FALSE"
    if backend == "gp" and source_name in {"json", "jsonb"} and target.name in {"json", "jsonb"}:
        return "TRUE"
    if backend == "ch" and target.name == "fixedstring" and source_name in _TEXT:
        return f"(isValidUTF8({source}) AND length({source}) <= {int(target.arguments[0])})"
    return None
