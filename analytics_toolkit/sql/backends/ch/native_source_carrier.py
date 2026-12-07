"""Server-side views of the native/HTTP String decoder's str-or-bytes carrier."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from analytics_toolkit.sql.backends.nested_types import nested_descriptor
from analytics_toolkit.sql.backends.type_resolution import integer_domain, parse_native_type
from analytics_toolkit.sql.connection.errors import InvalidSqlInputError

from .storage_types import logical_storage_type
from .value_validation import _permits_null


@dataclass(frozen=True)
class StringCarrier:
    text: str
    binary: str
    is_binary: str


def requires_native_carrier_checkpoint(
    source_type: str, target_type: str, context: dict[str, Any] | None = None
) -> bool:
    """Detect decoder changes needing value checks beyond native domain inclusion."""
    source_type, target_type = map(logical_storage_type, (source_type, target_type))
    source, target = parse_native_type(source_type).base, parse_native_type(target_type).base
    if _requires_numeric_format_checkpoint(source_type, target_type, context or {}):
        return True
    if source.name == target.name == "fixedstring":
        options = context or {}
        settings = options.get("client_settings", {})
        driver = options.get("driver", "native")
        bytes_mode = options.get(
            "fixed_strings_as_bytes",
            driver == "http"
            or options.get("strings_as_bytes", settings.get("strings_as_bytes", False)),
        )
        encoding = options.get(
            "strings_encoding", settings.get("strings_encoding", "utf-8")
        ).lower()
        factor = 1
        if not bytes_mode:
            if encoding == "cp1251":
                factor = 3  # CP1251's widest decoded Unicode character occupies three UTF8 bytes.
            elif driver == "http":
                factor = 2  # Invalid source bytes become two ASCII hex characters each.
        return int(target.arguments[0]) < factor * int(source.arguments[0])
    source_kind, source_fields = nested_descriptor(source.original)
    target_kind, target_fields = nested_descriptor(target.original)
    if not source_kind or source_kind != target_kind or len(source_fields) != len(target_fields):
        return False
    return any(
        requires_native_carrier_checkpoint(left, right, context)
        for (_, left), (_, right) in zip(source_fields, target_fields)
    )


def _requires_numeric_format_checkpoint(
    source_type: str, target_type: str, context: dict[str, Any]
) -> bool:
    if context.get("driver", "native") != "http":
        return False
    source, target = (
        parse_native_type(source_type).base.name,
        parse_native_type(target_type).base.name,
    )
    registered = context.get("registered_formats", {}).get(source, "native")
    selected = context.get("read_formats", {}).get(source, registered)
    if source == "uint64" and selected == "signed":
        domain = integer_domain(target_type, backend="ch")
        return (domain is not None and domain[0] == 0) or target in {"ipv4", "ipv6"}
    numerics = {f"{prefix}{bits}" for prefix in ("int", "uint") for bits in (8, 16, 32, 64)}
    if selected != "string" or source not in numerics | {"float32", "float64"}:
        return False
    if target in {
        "string",
        "fixedstring",
        "text",
        "varchar",
        "char",
        "character",
        "character varying",
    }:
        return False
    # Numeric strings reject nonfinite floats; nullable ordinary numeric codecs
    # turn NULL into literal 'None' instead of the nullable target's SQL NULL.
    return source in {"float32", "float64"} or _permits_null(source_type)


def stored_string_sql(expression: str, *, fixed: bool) -> str:
    # A regular conversion to String discards a FixedString's trailing zeros.
    return f"unhex(hex({expression}))" if fixed else f"toString({expression})"


def string_carrier(
    source_sql: str, source_type: str, context: dict[str, Any] | None = None
) -> StringCarrier | None:
    source = parse_native_type(logical_storage_type(source_type)).base.name
    if source not in {"string", "fixedstring"}:
        return None
    options = context or {}
    driver = options.get("driver", "native")
    settings = options.get("client_settings", {})
    encoding = options.get("strings_encoding", settings.get("strings_encoding", "utf-8")).lower()
    binary = stored_string_sql(source_sql, fixed=source == "fixedstring")
    bytes_mode = options.get("strings_as_bytes", settings.get("strings_as_bytes", False))
    if source == "fixedstring":
        bytes_mode = options.get("fixed_strings_as_bytes", driver == "http" or bytes_mode)
    if bytes_mode:
        return StringCarrier("''", binary, "TRUE")
    if encoding not in {"utf-8", "utf8", "ascii", "us-ascii", "cp1251"}:
        message = "The native source string codec requires explicit SQL conversion before writing."
        raise InvalidSqlInputError(message)
    text = binary
    if source == "fixedstring":
        text = f"replaceRegexpOne({text}, '\\0+$', '')"
    if encoding == "cp1251":
        valid = f"position({text}, unhex('98')) = 0"
        decoded = f"convertCharset(if({valid}, {text}, ''), 'Windows-1251', 'UTF-8')"
    else:
        predicate = "isASCII" if encoding in {"ascii", "us-ascii"} else "isValidUTF8"
        valid = f"{predicate}({text})"
        decoded = f"if({valid}, {text}, '')"
    if driver == "http":
        return StringCarrier(f"if({valid}, {decoded}, lower(hex({binary})))", binary, "FALSE")
    return StringCarrier(decoded, binary, f"NOT ifNull({valid}, false)")


def nontext_carrier(
    source_sql: str,
    source_type: str,
    target_type: str,
    context: dict[str, Any] | None = None,
) -> tuple[str, str] | None:
    """Return the source value view and the old decoder's admissibility proof."""
    carrier = string_carrier(source_sql, source_type, context)
    if carrier is None:
        return None
    target = parse_native_type(logical_storage_type(target_type)).base.name
    if target in {
        "string",
        "fixedstring",
        "text",
        "varchar",
        "char",
        "character",
        "character varying",
    }:
        return None
    if target in {"ipv4", "ipv6"}:
        packed, packed_valid = _packed_ip(carrier.binary, ipv6=target == "ipv6")
        textual_valid = _textual_ip(carrier.text, ipv6=target == "ipv6")
        value = f"if({carrier.is_binary}, {packed}, {carrier.text})"
        proof = f"if({carrier.is_binary}, {packed_valid}, {textual_valid})"
        return value, proof
    if integer_domain(target_type, backend="ch") is not None:
        value = f"if({carrier.is_binary}, {carrier.binary}, {carrier.text})"
        return value, f"(NOT ({carrier.is_binary}) OR isASCII({carrier.binary}))"
    return carrier.text, f"NOT ({carrier.is_binary})"


def _packed_ip(binary: str, *, ipv6: bool) -> tuple[str, str]:
    if not ipv6:
        padded = f"substring(concat({binary}, unhex('00000000')), 1, 4)"
        value = f"IPv4NumToString(reinterpretAsUInt32(reverse({padded})))"
        return value, f"length({binary}) = 4"
    mapped = f"concat(unhex('00000000000000000000ffff'), {binary})"
    selected = f"if(length({binary}) = 4, {mapped}, {binary})"
    padded = f"substring(concat({selected}, unhex('00000000000000000000000000000000')), 1, 16)"
    value = f"IPv6NumToString(toFixedString({padded}, 16))"
    return value, f"length({binary}) IN (4, 16)"


def _textual_ip(text: str, *, ipv6: bool) -> str:
    text = f"ifNull({text}, '')"
    octet = "(0|[1-9][0-9]{0,2})"
    pattern = "^" + "[.]".join([octet] * 4) + "$"
    v4 = f"(match({text}, '{pattern}') AND IPv4StringToNumOrNull({text}) IS NOT NULL)"
    if not ipv6:
        return v4
    tail = f"arrayElement(splitByChar(':', {text}), -1)"
    embedded = f"(position({text}, '.') = 0 OR match({tail}, '{pattern}'))"
    v6 = f"(position({text}, '%') = 0 AND {embedded} AND IPv6StringToNumOrNull({text}) IS NOT NULL)"
    return f"if(position({text}, ':') = 0, {v4}, {v6})"
