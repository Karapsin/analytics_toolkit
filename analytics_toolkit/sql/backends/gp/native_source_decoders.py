"""Certify the old GP source cursor's effective decoder dependencies.

Only registry identities, native type declarations and catalog metadata enter
Python. Custom callbacks cannot be inferred by observing a source sample.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from datetime import timezone
from typing import Any

from analytics_toolkit.sql.backends.execution_outcome import close_cursor
from analytics_toolkit.sql.connection.errors import InvalidSqlInputError

from .native_text_encoding import source_carrier_type
from .source_codecs import _ARRAY_ELEMENTS, _CURSOR_DECODERS, _VALUE_DECODERS, _registration_cursor
from .source_float_wire import _FLOAT_ARRAYS, _FLOATS, _native_float_kind
from .type_identity import _DECLARATION, _catalog_name

_SCALAR_OIDS = {
    "BOOLEAN": 16,
    "BYTEA": 17,
    '"char"': 18,
    "NAME": 19,
    "BIGINT": 20,
    "SMALLINT": 21,
    "INT2VECTOR": 22,
    "INTEGER": 23,
    "TEXT": 25,
    "OID": 26,
    "OIDVECTOR": 30,
    "JSON": 114,
    "CIDR": 650,
    "REAL": 700,
    "DOUBLE PRECISION": 701,
    "MACADDR": 829,
    "INET": 869,
    "CHARACTER": 1042,
    "VARCHAR": 1043,
    "DATE": 1082,
    "TIME": 1083,
    "TIME WITHOUT TIME ZONE": 1083,
    "TIMESTAMP": 1114,
    "TIMESTAMP WITHOUT TIME ZONE": 1114,
    "TIMESTAMP WITH TIME ZONE": 1184,
    "INTERVAL": 1186,
    "TIME WITH TIME ZONE": 1266,
    "NUMERIC": 1700,
    "UUID": 2950,
    "JSONB": 3802,
}
_ARRAY_OIDS = {
    16: 1000,
    17: 1001,
    18: 1002,
    19: 1003,
    21: 1005,
    22: 1006,
    23: 1007,
    25: 1009,
    30: 1013,
    1042: 1014,
    1043: 1015,
    20: 1016,
    700: 1021,
    701: 1022,
    26: 1028,
    829: 1040,
    869: 1041,
    1114: 1115,
    1082: 1182,
    1083: 1183,
    1184: 1185,
    1186: 1187,
    1700: 1231,
    1266: 1270,
    114: 199,
    2950: 2951,
    3802: 3807,
    650: 651,
}
_RAW_ARRAY_LEAVES = {18, 19, 25, 1042, 1043, 869, 650}
_STANDARD_NAMES = (
    "LONGINTEGER",
    "INTEGER",
    "FLOAT",
    "DECIMAL",
    "STRING",
    "BOOLEAN",
    "DATETIME",
    "DATETIMETZ",
    "TIME",
    "DATE",
    "INTERVAL",
    "BINARY",
    "ROWID",
    "LONGINTEGERARRAY",
    "INTEGERARRAY",
    "FLOATARRAY",
    "DECIMALARRAY",
    "STRINGARRAY",
    "BOOLEANARRAY",
    "DATETIMEARRAY",
    "DATETIMETZARRAY",
    "TIMEARRAY",
    "DATEARRAY",
    "INTERVALARRAY",
    "BINARYARRAY",
    "ROWIDARRAY",
    "UNKNOWN",
    "INETARRAY",
    "CIDRARRAY",
    "MACADDRARRAY",
)
_TIMESTAMPTZ_OID = 1184
_FLOAT32_BYTES = 4


def _standard(oid: int) -> tuple[str, tuple[Any, ...]]:
    from psycopg2 import _psycopg  # noqa: PLC0415 -- optional selected-backend dependency.

    for name in _STANDARD_NAMES:
        caster = getattr(_psycopg, name)
        if oid in caster.values:
            alias = (
                "UNICODE"
                if name == "STRING"
                else "UNICODEARRAY"
                if name == "STRINGARRAY"
                else "PY" + name
            )
            equivalents = (caster, getattr(_psycopg, alias, caster))
            return name, equivalents
    return "RAW_TEXT", (_psycopg.STRING, _psycopg.UNICODE, None)


def _reject(oid: int) -> None:
    message = (
        f"Native source conversion cannot infer a custom Greenplum decoder for OID {oid}; "
        "use explicit SQL conversion to a standard decoded type before writing."
    )
    raise InvalidSqlInputError(message)


def _registry_value(registry: Any, oid: int) -> tuple[bool, Any]:
    if isinstance(registry, Mapping) and oid in registry:
        return True, registry[oid]
    return False, None


def _effective(connection: Any, cursor: Any, oid: int) -> Any:
    from psycopg2 import extensions  # noqa: PLC0415 -- optional selected-backend dependency.

    for registry in (
        getattr(cursor, "string_types", None),
        getattr(connection, "string_types", None),
        extensions.string_types,
    ):
        found, caster = _registry_value(registry, oid)
        if found:
            return caster
    return None


def source_decoder_is_standard(connection: Any, cursor: Any, oid: int) -> bool:
    """Check the actual callback selected by libpq, including local overrides."""
    _name, allowed = _standard(oid)
    actual = _effective(_registration_cursor(connection), _registration_cursor(cursor), oid)
    return any(actual is caster for caster in allowed)


def _token(connection: Any, cursor: Any, scope: str, oid: int) -> tuple[str, int, str]:
    from psycopg2 import extensions  # noqa: PLC0415 -- optional selected-backend dependency.

    actual = (
        extensions.string_types.get(oid)
        if scope == "global"
        else _effective(connection, cursor, oid)
    )
    name, allowed = _standard(oid)
    # psycopg2 typecaster equality compares OID lists, even for different Python
    # callbacks. Only identity against immutable exported C casters is proof.
    if not any(actual is caster for caster in allowed):
        _reject(oid)
    return scope, oid, name


def _known_oid(source: str) -> int | None:
    if source.isdecimal():
        return int(source)
    declaration = _DECLARATION.fullmatch(source)
    if declaration is not None and _catalog_name(declaration["name"]) in {"bpchar", "_bpchar"}:
        return (
            1014
            if declaration["arrays"] or _catalog_name(declaration["name"]) == "_bpchar"
            else 1042
        )
    carrier = source_carrier_type(source)
    if carrier is None:
        return None
    if carrier == "TEXT":
        declaration = _DECLARATION.fullmatch(source)
        if declaration is not None and _catalog_name(declaration["name"]) == "unknown":
            return 705
    array = carrier.endswith("[]")
    scalar = carrier[:-2] if array else carrier
    scalar = re.sub(r"\([^)]*\)", "", scalar).strip()
    if scalar.startswith("INTERVAL"):
        scalar = "INTERVAL"
    oid = _SCALAR_OIDS.get(scalar)
    return _ARRAY_OIDS.get(oid) if array and oid is not None else oid


def _dependencies(oid: int, policy: Mapping[str, Any]) -> tuple[set[tuple[str, int]], bool]:
    resolved = policy.get("resolved_type", "")
    if oid in _FLOATS or oid in _FLOAT_ARRAYS or resolved.startswith(("REAL", "DOUBLE PRECISION")):
        return {("effective", 17)}, False
    if oid in _ARRAY_ELEMENTS:
        leaf = _ARRAY_ELEMENTS[oid]
        delegated = (
            leaf not in _VALUE_DECODERS
            and leaf not in _CURSOR_DECODERS
            and leaf not in _RAW_ARRAY_LEAVES
        )
        return ({("global", leaf)} if delegated else set()), leaf == _TIMESTAMPTZ_OID
    if oid in _CURSOR_DECODERS:
        return set(), False
    return {("effective", oid)}, oid in {1184, 1266, 1270}


def capture_source_decoders(
    connection: Any,
    source_types: Iterable[str],
    *,
    type_oids: dict[str, int] | None = None,
    policies: dict[str, dict[str, Any]] | None = None,
) -> tuple[tuple[str, int, str], ...]:
    """Capture only source-used standard decoders, without executing source SQL."""
    owned = connection.cursor()
    dependencies: set[tuple[str, int]] = set()
    aware = False
    try:
        cursor = _registration_cursor(owned)
        native_connection = _registration_cursor(connection)
        for source in dict.fromkeys(source_types):
            policy = (policies or {}).get(source, {})
            if str(policy.get("resolved_type", "")).startswith(("REAL", "DOUBLE PRECISION")):
                dependencies.add(("effective", 17))
                continue
            oid = (type_oids or {}).get(source, _known_oid(source))
            if oid is None:
                dependencies.add(("metadata", 26))
                _token(native_connection, cursor, "metadata", 26)
                cursor.execute("SELECT %s::regtype::oid", (source,))
                row = cursor.fetchone()
                if row is None or len(row) != 1:
                    message = "Cannot resolve Greenplum source decoder type metadata."
                    raise InvalidSqlInputError(message)
                oid = int(row[0])
                if not policy:
                    dependencies.add(("metadata", 18))
                    _token(native_connection, cursor, "metadata", 18)
                    kind = _native_float_kind(connection, oid)
                    if kind is not None:
                        policy = {
                            "resolved_type": "REAL"
                            if kind[0] == _FLOAT32_BYTES
                            else "DOUBLE PRECISION"
                        }
            needed, temporal = _dependencies(oid, policy)
            dependencies.update(needed)
            aware = aware or temporal
        receipt = [
            _token(native_connection, cursor, scope, oid) for scope, oid in sorted(dependencies)
        ]
        if aware:
            if getattr(cursor, "tzinfo_factory", timezone) is not timezone:
                _reject(1184)
            receipt.append(("cursor", 0, "datetime.timezone"))
        return tuple(receipt)
    finally:
        close_cursor(owned, backend="gp")


def require_source_decoders(
    connection: Any,
    source_types: Iterable[str],
    receipt: tuple[tuple[str, int, str], ...],
    *,
    type_oids: dict[str, int] | None = None,
    policies: dict[str, dict[str, Any]] | None = None,
) -> None:
    """Reject changed source decoder dependencies before a checkpoint retry."""
    current = capture_source_decoders(
        connection, source_types, type_oids=type_oids, policies=policies
    )
    if current != tuple(tuple(item) for item in receipt):
        message = "Greenplum source decoder policy differs from the native checkpoint."
        raise InvalidSqlInputError(message)
