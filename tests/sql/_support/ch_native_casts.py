"""Small SQL-native scalar evaluator for stateful ClickHouse checkpoint fakes."""

from __future__ import annotations

import re


def native_cast(value, declaration):
    if value is None:
        return None
    native = declaration.strip()
    wrapper = re.fullmatch(r"(?:Nullable|LowCardinality)\((.+)\)", native, re.IGNORECASE)
    if wrapper:
        return native_cast(value, wrapper[1])
    aliases = {"BIGINT": "Int64", "SMALLINT": "Int16", "INTEGER": "Int32"}
    native = aliases.get(native.upper(), native)
    integer = re.fullmatch(r"(U?)Int(8|16|32|64|128|256)", native, re.IGNORECASE)
    if integer:
        bits = int(integer[2])
        result = int(value) % (2**bits)
        if not integer[1] and result >= 2 ** (bits - 1):
            result -= 2**bits
        return result
    if native.casefold() == "string":
        return value if isinstance(value, (str, bytes)) else str(value)
    fixed = re.fullmatch(r"FixedString\((\d+)\)", native, re.IGNORECASE)
    if fixed:
        raw = value.encode() if isinstance(value, str) else bytes(value)
        width = int(fixed[1])
        if len(raw) > width:
            message = "Native FixedString assignment is too long."
            raise ValueError(message)
        return raw + bytes(width - len(raw))
    return value
