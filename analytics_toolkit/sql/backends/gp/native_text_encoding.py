"""Greenplum SQL equivalents of the exact internal source ``typed_text`` codec.

Only native metadata is interpreted in Python. The generated expression operates
on database values and returns the same exact text as the source-cursor codec.
PostgreSQL 9.4/Greenplum 6 primitives are used (no JSONB aggregation or LATERAL).
"""

from __future__ import annotations

import json
import re

from analytics_toolkit.sql.backends.native_copy_source import gp_raw_text_expression
from analytics_toolkit.sql.backends.temporal_values import timestamp_scale

from .native_encoder_sql import array_alias_prefix, catalog_codec_sql
from .type_identity import _DECLARATION, _catalog_name, canonical_builtin_type

_MAX_ARRAY_RANK = 6
_ARRAY_TEXT = {"TEXT", "VARCHAR", "CHARACTER", '"char"', "NAME"}
_VECTOR_ARRAYS = {"INT2VECTOR[]", "OIDVECTOR[]"}
_DRIVER_LIST_ARRAYS = {"TIME WITH TIME ZONE[]", "MACADDR[]"} | _VECTOR_ARRAYS
_PYTHON_SPACE = "".join(chr(code) for code in range(0x3100) if chr(code).isspace())


def source_carrier_type(source_type: str) -> str | None:
    """Resolve only native types with a known exact source-cursor carrier."""
    known_oid = {
        "19": "NAME",
        "26": "OID",
        "1002": '"char"[]',
        "1003": "NAME[]",
        "1028": "OID[]",
        "705": "TEXT",
        "829": "MACADDR",
        "1040": "MACADDR[]",
        "1006": "INT2VECTOR[]",
        "1013": "OIDVECTOR[]",
        "22": "INT2VECTOR",
        "30": "OIDVECTOR",
    }.get(source_type)
    if known_oid is not None:
        return known_oid
    native = canonical_builtin_type(source_type)
    if native is not None and native != "VARCHAR[]":
        return native
    declaration = _DECLARATION.fullmatch(source_type)
    if declaration is None or any(
        declaration[key] for key in ("parameters", "zone", "fields", "field_parameters")
    ):
        return native
    carrier = {
        "name": "NAME",
        "oid": "OID",
        "cidr": "CIDR",
        "macaddr": "MACADDR",
        "unknown": "TEXT",
        "int2vector": "INT2VECTOR",
        "oidvector": "OIDVECTOR",
        "_name": "NAME[]",
        "_oid": "OID[]",
        "_cidr": "CIDR[]",
        "_macaddr": "MACADDR[]",
        "_int2vector": "INT2VECTOR[]",
        "_oidvector": "OIDVECTOR[]",
        # Assignment's VARCHAR canonicalization must not trim the raw padded
        # bpchar source cells while encoding the exact array carrier.
        "_bpchar": "CHARACTER[]",
    }.get(_catalog_name(declaration["name"]) or "")
    if carrier is None:
        return native
    return carrier + "[]" * declaration["arrays"].count("[")


def _literal(value: str) -> str:
    return "E'" + value.replace("\\", "\\\\").replace("'", "''") + "'"


def _json(expression: str) -> str:
    return f"CAST(to_json(CAST({expression} AS TEXT)) AS TEXT)"


def _cat(*parts: str) -> str:
    return "(" + " || ".join(parts) + ")"


def _array(*parts: str) -> str:
    combined = []
    for index, item in enumerate(parts):
        if index:
            combined.append("','")
        combined.append(item)
    return _cat("'['", *combined, "']'")


def _nullable(value: str, encoded: str) -> str:
    return f"CASE WHEN {value} IS NULL THEN '[\"null\"]' ELSE {encoded} END"


def _base64(value: str) -> str:
    return f"replace(encode({value}, 'base64'), chr(10), '')"


def _float_tag(value: str) -> str:
    """Build CPython float.hex from the promoted IEEE-754 binary representation."""
    sign = "CASE WHEN get_byte(_atk_bits, 0) >= 128 THEN '-' ELSE '' END"
    exponent = "((get_byte(_atk_bits, 0) % 128) * 16 + get_byte(_atk_bits, 1) / 16)"
    fraction = "substring(_atk_hex, 4, 13)"
    power = "(_atk_exponent - 1023)"
    exponent_text = f"(CASE WHEN {power} >= 0 THEN '+' ELSE '' END || CAST({power} AS TEXT))"
    normal = _cat("_atk_sign", "'0x1.'", "_atk_fraction", "'p'", exponent_text)
    subnormal = _cat("_atk_sign", "'0x0.'", "_atk_fraction", "'p-1022'")
    zero = _cat("_atk_sign", "'0x0.0p+0'")
    infinity = _cat("_atk_sign", "'inf'")
    hex_value = (
        "CASE WHEN _atk_exponent = 2047 THEN "
        + infinity
        + " WHEN _atk_exponent = 0 AND _atk_fraction = '0000000000000' THEN "
        + zero
        + " WHEN _atk_exponent = 0 THEN "
        + subnormal
        + " ELSE "
        + normal
        + " END"
    )
    tag = (
        "CASE WHEN _atk_exponent = 2047 AND _atk_fraction <> '0000000000000' THEN "
        + _array("'\"native_float_nan\"'", _json("_atk_hex"))
        + " ELSE "
        + _array("'\"float\"'", _json(hex_value))
        + " END"
    )
    return (
        "(SELECT "  # noqa: S608 -- native metadata expression; no row values interpolated.
        + tag
        + " FROM (SELECT _atk_bits, _atk_hex, "
        + exponent
        + " AS _atk_exponent, "
        + fraction
        + " AS _atk_fraction, "
        + sign
        + " AS _atk_sign FROM (SELECT _atk_bits, encode(_atk_bits, 'hex') AS _atk_hex "
        + "FROM (SELECT float8send(CAST("
        + value
        + " AS DOUBLE PRECISION)) AS _atk_bits) AS _atk_float_bits) "
        + "AS _atk_float_hex) AS _atk_float_parts)"
    )


def _iso_wall(value: str) -> str:
    fraction = (
        f"CASE WHEN CAST(EXTRACT(MICROSECONDS FROM {value}) AS BIGINT) % 1000000 = 0 THEN '' "
        f"ELSE '.' || to_char({value}, 'US') END"
    )
    return _cat(_calendar_prefix(value), fraction)


def _calendar_prefix(value: str) -> str:
    # PostgreSQL has no year zero, while the exact UTC-overflow formatter uses
    # astronomical ISO years. A valid source wall date can cross either edge
    # when normalized to UTC (year zero or +10000).
    year = f"CAST(EXTRACT(YEAR FROM {value}) AS INTEGER)"
    iso_year = f"(CASE WHEN {year} < 0 THEN {year} + 1 ELSE {year} END)"
    ordinary = f"lpad(CAST({iso_year} AS TEXT), 4, '0')"
    expanded = _cat(
        f"CASE WHEN {iso_year} > 0 THEN '+' ELSE '-' END",
        f"CAST(abs({iso_year}) AS TEXT)",
    )
    prefix = f"CASE WHEN {iso_year} BETWEEN 0 AND 9999 THEN {ordinary} ELSE {expanded} END"
    return _cat(prefix, f"to_char({value}, '-MM-DD\"T\"HH24:MI:SS')")


def _infinity(value: str, finite: str, minimum: str, maximum: str) -> str:
    return (
        f"CASE WHEN {value} = '-infinity' THEN {_literal(minimum)} "
        f"WHEN {value} = 'infinity' THEN {_literal(maximum)} ELSE {finite} END"
    )


def _date_text(value: str) -> str:
    return _infinity(
        value,
        f"to_char(CAST({value} AS TIMESTAMP WITHOUT TIME ZONE), 'YYYY-MM-DD')",
        "0001-01-01",
        "9999-12-31",
    )


def _zone(value: str, *, offset_sql: str | None = None) -> tuple[str, str]:
    offset = offset_sql or f"CAST(EXTRACT(TIMEZONE FROM {value}) AS INTEGER)"
    absolute = f"abs({offset})"
    signed = f"CASE WHEN {offset} < 0 THEN '-' ELSE '+' END"
    hour = f"lpad(CAST({absolute} / 3600 AS TEXT), 2, '0')"
    minute = f"lpad(CAST(({absolute} / 60) % 60 AS TEXT), 2, '0')"
    second = (
        f"CASE WHEN {absolute} % 60 = 0 THEN '' "
        f"ELSE ':' || lpad(CAST({absolute} % 60 AS TEXT), 2, '0') END"
    )
    suffix = _cat(signed, hour, "':'", minute, second)
    label = f"CASE WHEN {offset} = 0 THEN 'UTC' ELSE 'UTC' || {suffix} END"
    days = f"CAST(floor(CAST({offset} AS NUMERIC) / 86400) AS TEXT)"
    seconds = f"CAST((({offset} % 86400) + 86400) % 86400 AS TEXT)"
    descriptor = _array("'\"fixed\"'", days, seconds, "'0'", _json(label))
    return descriptor, suffix


def _timestamp_tag(value: str, *, aware: bool, source_timezone: str | None = None) -> str:
    retained = aware and source_timezone is not None
    descriptor = (
        _zone(value, offset_sql="_atk_source_offset" if retained else None)[0]
        if aware
        else "'null'"
    )
    wall = "_atk_source_wall" if retained else value
    finite = _array("'\"datetime\"'", _json(_iso_wall(wall)), descriptor, "'0'")
    if retained and source_timezone is not None:
        local = f"({value} AT TIME ZONE {_literal(source_timezone)})"
        offset = f"CAST(EXTRACT(EPOCH FROM ({local} - ({value} AT TIME ZONE 'UTC'))) AS INTEGER)"
        finite = (
            f"(SELECT {finite} FROM (SELECT {local} AS _atk_source_wall, "  # noqa: S608 -- bound native source expression only.
            f"{offset} AS _atk_source_offset) AS _atk_source_clock)"
        )
    infinity_zone = ["fixed", 0, 0, 0, "UTC"] if aware else None
    return _infinity(
        value,
        finite,
        json.dumps(["datetime", "0001-01-01T00:00:00", infinity_zone, 0], separators=(",", ":")),
        json.dumps(
            ["datetime", "9999-12-31T23:59:59.999999", infinity_zone, 0],
            separators=(",", ":"),
        ),
    )


def _clock_tag(value: str, *, aware: bool) -> str:
    if not aware:
        ticks = f"CAST(CAST(EXTRACT(EPOCH FROM {value}) * 1000000 AS BIGINT) AS TEXT)"
        return _array("'\"clock_ticks\"'", _json(ticks), "'6'", "'null'", "'null'")
    clock = f"(DATE '2000-01-01' + CAST({value} AS TIME))"
    descriptor, suffix = _zone(value)
    fraction = (
        f"CASE WHEN CAST(EXTRACT(MICROSECONDS FROM {clock}) AS BIGINT) % 1000000 = 0 THEN '' "
        f"ELSE '.' || to_char({clock}, 'US') END"
    )
    wall = _cat(f"to_char({clock}, 'HH24:MI:SS')", fraction, suffix)
    return _array("'\"time\"'", _json(wall), descriptor, "'0'")


def _interval_tag(value: str) -> str:
    months = (
        f"CAST(CAST(EXTRACT(YEAR FROM {value}) * 12 "
        f"+ EXTRACT(MONTH FROM {value}) AS BIGINT) AS TEXT)"
    )
    days = f"CAST(CAST(EXTRACT(DAY FROM {value}) AS BIGINT) AS TEXT)"
    micros = (
        f"CAST(CAST(EXTRACT(HOUR FROM {value}) AS BIGINT) * 3600000000 "
        f"+ CAST(EXTRACT(MINUTE FROM {value}) AS BIGINT) * 60000000 "
        f"+ CAST(EXTRACT(MICROSECONDS FROM {value}) AS BIGINT) AS TEXT)"
    )
    return _array("'\"native_interval\"'", _json(months), _json(days), _json(micros))


def _plain_text(value: str, base: str) -> str:
    send = {"CHARACTER": "bpcharsend", '"char"': "charsend"}.get(base)
    if send is not None:
        content = f"convert_from(pg_catalog.{send}({value}), current_setting('server_encoding'))"
        if base == '"char"':
            # charout represents the internal zero byte as an empty C string;
            # psycopg2 therefore decodes it as '', rather than a text NUL.
            return (
                f"CASE WHEN get_byte(pg_catalog.charsend({value}), 0) = 0 THEN '' "
                f"ELSE {content} END"
            )
        return content
    return gp_raw_text_expression(value)


def _decimal_text(value: str) -> str:
    """Match Decimal.__str__, including tiny fixed-scale and zero exponents."""
    coefficient = "coalesce(nullif(_atk_digits, ''), '0')"
    count = f"length({coefficient})"
    scientific = _cat(
        "CASE WHEN substring(_atk_numeric, 1, 1) = '-' THEN '-' ELSE '' END",
        f"substring({coefficient}, 1, 1)",
        f"CASE WHEN {count} > 1 THEN '.' || substring({coefficient}, 2) ELSE '' END",
        "'E-'",
        f"CAST(_atk_scale - {count} + 1 AS TEXT)",
    )
    return (
        f"(SELECT CASE WHEN _atk_numeric = 'NaN' THEN _atk_numeric "  # noqa: S608 -- metadata-only expression builder.
        f"WHEN {count} - _atk_scale - 1 < -6 THEN {scientific} ELSE _atk_numeric END "
        "FROM (SELECT _atk_numeric, "
        "regexp_replace(replace(ltrim(_atk_numeric, '-'), '.', ''), '^0+', '') AS _atk_digits, "
        "length(split_part(_atk_numeric, '.', 2)) AS _atk_scale "
        f"FROM (SELECT {gp_raw_text_expression(value)} AS _atk_numeric) AS _atk_decimal_wire) "
        "AS _atk_decimal_parts)"
    )


def _numeric_tag(value: str, base: str) -> str | None:
    if base in {"SMALLINT", "INTEGER", "BIGINT", "OID"}:
        encoded = _array("'\"int\"'", _json(gp_raw_text_expression(value)))
    elif base == "BOOLEAN":
        encoded = _array("'\"bool\"'", f"CASE WHEN {value} THEN 'true' ELSE 'false' END")
    elif base in {"REAL", "DOUBLE PRECISION", "FLOAT"}:
        encoded = _float_tag(value)
    elif base == "NUMERIC":
        tag = (
            f"CASE WHEN CAST({value} AS TEXT) = 'NaN' THEN '\"native_decimal_nan\"' "
            "ELSE '\"decimal\"' END"
        )
        encoded = _array(tag, _json(_decimal_text(value)))
    else:
        return None
    return encoded


def _scalar_tag(value: str, native: str, source_timezone: str | None = None) -> str | None:
    base = re.sub(r"\([^)]*\)", "", native).strip()
    encoded = _numeric_tag(value, base)
    if encoded is not None:
        return _nullable(value, encoded)
    if base == "BYTEA":
        encoded = _array("'\"bytes\"'", _json(_base64(value)))
    elif base in {"JSON", "JSONB"}:
        encoded = _array("'\"json_document\"'", _json(gp_raw_text_expression(value)))
    elif base in {
        "TEXT",
        "VARCHAR",
        "CHARACTER",
        '"char"',
        "NAME",
        "INET",
        "CIDR",
        "MACADDR",
        "INT2VECTOR",
        "OIDVECTOR",
    }:
        encoded = _array("'\"str\"'", _json(_plain_text(value, base)))
    elif base == "UUID":
        encoded = _array("'\"uuid\"'", _json(gp_raw_text_expression(value)))
    elif base == "DATE":
        encoded = _array("'\"date\"'", _json(_date_text(value)))
    elif base in {"TIMESTAMP", "TIMESTAMP WITHOUT TIME ZONE", "TIMESTAMP WITH TIME ZONE"}:
        encoded = _timestamp_tag(
            value, aware=base.endswith("WITH TIME ZONE"), source_timezone=source_timezone
        )
    elif base in {"TIME", "TIME WITHOUT TIME ZONE", "TIME WITH TIME ZONE"}:
        encoded = _clock_tag(value, aware=base.endswith("WITH TIME ZONE"))
    elif base.startswith("INTERVAL"):
        encoded = _interval_tag(value)
    else:
        return None
    return _nullable(value, encoded)


def _array_text_parts(value: str, element: str) -> tuple[str, str]:
    raw = _plain_text(value, element)
    special = _literal('{}",\\ \t\r\n\v\f')
    quoted = f"({raw} = '' OR upper({raw}) = 'NULL' OR translate({raw}, {special}, '') <> {raw})"
    logical = f"CASE WHEN {quoted} THEN {raw} ELSE btrim({raw}, {_literal(_PYTHON_SPACE)}) END"
    return quoted, logical


def _native_array(value: str, element: str, source_timezone: str | None = None) -> str | None:
    prefix = array_alias_prefix(value, "_atk")
    clauses = [f"WHEN coalesce(array_ndims({value}), 0) = 0 THEN '[\"native_array\",[],[],[]]' "]
    for rank in range(1, _MAX_ARRAY_RANK + 1):
        indexes = [f"{prefix}_i{index}" for index in range(1, rank + 1)]
        item = value + "".join(f"[{index}]" for index in indexes)
        base = re.sub(r"\([^)]*\)", "", element).strip()
        if base in _ARRAY_TEXT:
            quoted, logical = _array_text_parts(item, base)
            missing = f"({item} IS NULL OR (NOT {quoted} AND upper({logical}) = 'NULL'))"
            encoded_text = _array("'\"str\"'", _json(logical))
            cell: str | None = f"CASE WHEN {missing} THEN '[\"null\"]' ELSE {encoded_text} END"
        else:
            cell = _scalar_tag(item, element, source_timezone)
        if cell is None:
            return None
        dimensions = _array(
            *(f"CAST(array_length({value}, {index}) AS TEXT)" for index in range(1, rank + 1))
        )
        bounds = _array(
            *(f"CAST(array_lower({value}, {index}) AS TEXT)" for index in range(1, rank + 1))
        )
        generators = ", ".join(
            f"generate_subscripts({value}, {index}) AS {prefix}_s{index}({prefix}_i{index})"
            for index in range(1, rank + 1)
        )
        cells = (
            f"(SELECT coalesce(string_agg({cell}, ',' ORDER BY {', '.join(indexes)}), '') "  # noqa: S608 -- ordered generated subscripts.
            f"FROM {generators})"
        )
        payload = _array("'\"native_array\"'", _cat("'['", cells, "']'"), dimensions, bounds)
        clauses.append(f"WHEN array_ndims({value}) = {rank} THEN {payload} ")
    # GP itself limits array rank to six; an unsupported native declaration must
    # not be silently rendered in another format.
    return _nullable(value, "CASE " + "".join(clauses) + "END")


def _ordinary_array_rank(value: str, rank: int, *, element: str) -> str:
    prefix = array_alias_prefix(value, "_atk_plain")
    indexes = [f"{prefix}_i{level}" for level in range(1, rank + 1)]
    item = value + "".join(f"[{index}]" for index in indexes)
    scalar = (
        _clock_tag(item, aware=True)
        if element == "clock"
        else _array(_literal(element), _json(gp_raw_text_expression(item)))
    )
    encoded = _nullable(item, scalar)
    generators = ", ".join(
        f"generate_subscripts({value}, {level}) AS {prefix}_s{level}({index})"
        for level, index in enumerate(indexes, 1)
    )
    levels = [
        f"{prefix}_l0 AS (SELECT {', '.join(indexes)}, {encoded} AS {prefix}_encoded "  # noqa: S608 -- native generated subscripts.
        f"FROM {generators})"
    ]
    for level in range(1, rank + 1):
        parent = indexes[: rank - level]
        contents = (
            f"coalesce(string_agg({prefix}_encoded, ',' ORDER BY {indexes[rank - level]}), '')"
        )
        nested = _array("'\"array\"'", _cat("'['", contents, "']'"))
        columns = [*parent, f"{nested} AS {prefix}_encoded"]
        grouping = f" GROUP BY {', '.join(parent)}" if parent else ""
        levels.append(
            f"{prefix}_l{level} AS (SELECT {', '.join(columns)} "  # noqa: S608 -- generated CTE identifiers only.
            f"FROM {prefix}_l{level - 1}{grouping})"
        )
    return "(WITH " + ", ".join(levels) + f" SELECT {prefix}_encoded FROM {prefix}_l{rank})"  # noqa: S608 -- generated CTE identifiers only.


def _ordinary_array(value: str, *, element: str) -> str:
    clauses = [f"WHEN coalesce(array_ndims({value}), 0) = 0 THEN '[\"array\",[]]' "]
    for rank in range(1, _MAX_ARRAY_RANK + 1):
        encoded = _ordinary_array_rank(value, rank, element=element)
        clauses.append(f"WHEN array_ndims({value}) = {rank} THEN {encoded} ")
    return _nullable(value, "CASE " + "".join(clauses) + "END")


def native_text_expression(
    column_sql: str,
    source_type: str,
    *,
    resolved_type: str | None = None,
    raw_text: bool = False,
    source_timezone: str | None = None,
) -> str | None:
    """Return exact source-codec text SQL, or None for an unresolved native type."""
    if raw_text:
        return gp_raw_text_expression(column_sql)
    native = source_carrier_type(resolved_type or source_type)
    if native is None:
        return None
    tagged: str | None
    if native in _DRIVER_LIST_ARRAYS:
        # These arrays use psycopg2's existing list decoder rather than the
        # source_codecs ExactArray registration; bounds are not retained.
        element = (
            "clock"
            if native == "TIME WITH TIME ZONE[]"
            else '"str"'
            if native == "MACADDR[]"
            else '"int"'
        )
        tagged = _ordinary_array(column_sql, element=element)
    elif native.endswith("[]"):
        tagged = _native_array(column_sql, native[:-2], source_timezone)
    else:
        tagged = _scalar_tag(column_sql, native, source_timezone)
    if tagged is None:
        return None
    base = re.sub(r"\([^)]*\)", "", native).strip()
    if base in {
        "TEXT",
        "VARCHAR",
        "CHARACTER",
        '"char"',
        "NAME",
        "INET",
        "CIDR",
        "MACADDR",
        "INT2VECTOR",
        "OIDVECTOR",
        "UUID",
        "NUMERIC",
        "SMALLINT",
        "INTEGER",
        "BIGINT",
        "OID",
        "JSON",
        "JSONB",
    }:
        content = _plain_text(column_sql, base)
    elif base == "DATE":
        content = _date_text(column_sql)
    elif base == "BYTEA":
        content = _cat("'base64:'", _base64(column_sql))
    elif base in {"TIMESTAMP", "TIMESTAMP WITHOUT TIME ZONE", "TIMESTAMP WITH TIME ZONE"}:
        value = (
            f"({column_sql} AT TIME ZONE 'UTC')" if base.endswith("WITH TIME ZONE") else column_sql
        )
        scale = timestamp_scale(native)
        fraction = f"'.' || substring(to_char({value}, 'US'), 1, {scale})" if scale else "''"
        zone = "+00:00" if base.endswith("WITH TIME ZONE") else ""
        content = _infinity(
            column_sql,
            _cat(_calendar_prefix(value), fraction, _literal(zone)),
            "0001-01-01T00:00:00" + ("." + "0" * scale if scale else "") + zone,
            "9999-12-31T23:59:59" + ("." + "9" * scale if scale else "") + zone,
        )
    else:
        prefix = (
            json.dumps(
                {"v": 1, "backend": "gp", "type": source_type},
                ensure_ascii=False,
                separators=(",", ":"),
            )[:-1]
            + ',"value":'
        )
        content = _cat(_literal(prefix), tagged, "'}'")
    return catalog_codec_sql(f"CASE WHEN {column_sql} IS NULL THEN NULL ELSE {content} END")


def validation_condition(  # noqa: PLR0911 -- independent authoritative source-family policies.
    column_sql: str,
    source_type: str,
    *,
    resolved_type: str | None = None,
    raw_text: bool = False,
    source_timezone: str | None = None,
) -> str | None:
    """Preserve authoritative GP text rejection of top-level binary values.

    Bytes inside ExactArray containers use tagged base64 safely; a top-level
    binary family has historically required BYTEA rather than TEXT.
    """
    if raw_text:
        return None
    native = source_carrier_type(resolved_type or source_type)
    if native == "BYTEA":
        return "FALSE"
    if native is None:
        return None
    if native in _DRIVER_LIST_ARRAYS:
        # Psycopg accepts an explicit bound prefix for one dimension only.
        default_bounds = " AND ".join(
            f"coalesce(array_lower({column_sql}, {dimension}), 1) = 1"
            for dimension in range(1, _MAX_ARRAY_RANK + 1)
        )
        valid = f"(coalesce(array_ndims({column_sql}), 0) <= 1 OR ({default_bounds}))"
        if native in _VECTOR_ARRAYS:
            valid += (
                f" AND NOT EXISTS (SELECT 1 FROM unnest({column_sql}) "  # noqa: S608 -- native column expression only.
                "AS _atk_vectors(_atk_vector) WHERE _atk_vector IS NOT NULL "
                "AND coalesce(array_length(_atk_vector, 1), 0) <> 1)"
            )
        return catalog_codec_sql(valid)
    scalar = native[:-2] if native.endswith("[]") else native
    base = re.sub(r"\([^)]*\)", "", scalar).strip()
    if native.endswith("[]") and base in _ARRAY_TEXT:
        value = "_atk_text_cell"
        quoted, logical = _array_text_parts(value, base)
        return catalog_codec_sql(
            f"NOT EXISTS (SELECT 1 FROM unnest({column_sql}) AS _atk_text_cells({value}) "  # noqa: S608 -- native column expression only.
            f"WHERE {value} IS NOT NULL AND NOT {quoted} AND {logical} = '')"
        )
    if base not in {"DATE", "TIMESTAMP", "TIMESTAMP WITHOUT TIME ZONE", "TIMESTAMP WITH TIME ZONE"}:
        return None
    value = "_atk_calendar_cell" if native.endswith("[]") else column_sql
    if source_timezone is not None and base.endswith("WITH TIME ZONE"):
        value = f"({value} AT TIME ZONE {_literal(source_timezone)})"
    valid = f"(NOT isfinite({value}) OR EXTRACT(YEAR FROM {value}) BETWEEN 1 AND 9999)"
    if native.endswith("[]"):
        return catalog_codec_sql(
            f"NOT EXISTS (SELECT 1 FROM unnest({column_sql}) AS _atk_cells(_atk_calendar_cell) "  # noqa: S608 -- native column expression only.
            f"WHERE _atk_calendar_cell IS NOT NULL AND NOT {valid})"
        )
    return catalog_codec_sql(valid)
