"""Native Trino temporal serialization matching the exact source reader.

Expressions select the same datetime/pandas/raw-tick carrier as
``exact_temporal_reads``. Only SQL strings and native type metadata enter Python.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from analytics_toolkit.sql.backends.type_resolution import parse_native_type

if TYPE_CHECKING:
    from collections.abc import Callable

_TIMESTAMP = {"timestamp", "timestamp with time zone", "timestamp without time zone"}
_CLOCK = {"time", "time with time zone", "time without time zone"}
_INTERVAL = "interval day to second"
_MIN_PANDAS_NS = -(2**63) + 1
_MAX_PANDAS_NS = 2**63 - 1
_PYTHON_PRECISION = 6
_PANDAS_PRECISION = 9
_MAX_PRECISION = 12


def _cat(*parts: str) -> str:
    return "concat(" + ", ".join(parts) + ")"


def _closed_range(value: str, lower: int | str, upper: int | str) -> str:
    # Trino 482 can fail while desugaring BETWEEN inside a lambda. The two
    # comparisons keep the SQL null semantics without that planner rewrite.
    return f"({value} >= {lower} AND {value} <= {upper})"


def _calendar_years_valid() -> str:
    local_year = _closed_range("_atk_temporal[5]", 1, 9999)
    utc_year = _closed_range("_atk_temporal[6]", 1, 9999)
    return f"({local_year} AND {utc_year})"


def _pandas_timestamp_range(precision: int) -> str:
    ticks = f"(_atk_temporal[3] * DECIMAL '{10 ** (9 - precision)}')"
    return _closed_range(ticks, f"DECIMAL '{_MIN_PANDAS_NS}'", f"DECIMAL '{_MAX_PANDAS_NS}'")


def _default_quote(value: str) -> str:
    # Keep this import lazy to avoid the temporal/outer encoder cycle.
    from .native_text_encoding import _json_quote  # noqa: PLC0415

    return _json_quote(value)


def _metadata(source_type: str) -> tuple[str, int, bool] | None:
    parsed = parse_native_type(source_type).base
    if parsed.name == _INTERVAL:
        return parsed.name, 3, False
    if parsed.name not in _TIMESTAMP | _CLOCK:
        return None
    precision = int(parsed.arguments[0]) if parsed.arguments else 3
    if not 0 <= precision <= _MAX_PRECISION:
        return None
    return parsed.name, precision, "with time zone" in parsed.name


def _wire(value: str) -> str:
    return f"CAST({value} AS VARCHAR)"


def _digits(wire: str, precision: int) -> str:
    return f"rpad(coalesce(regexp_extract({wire}, '[.]([0-9]+)', 1), ''), {precision}, '0')"


def _fraction(wire: str, precision: int) -> str:
    if not precision:
        return "CAST(0 AS DECIMAL(38,0))"
    return f"CAST({_digits(wire, precision)} AS DECIMAL(38,0))"


def _iso_year(year: str) -> str:
    ordinary = f"lpad(CAST({year} AS VARCHAR), 4, '0')"
    absolute = f"CAST(abs({year}) AS VARCHAR)"
    expanded = _cat(
        f"IF({year} > 0, '+', '-')",
        f"lpad({absolute}, greatest(4, length({absolute})), '0')",
    )
    return f"IF({_closed_range(year, 0, 9999)}, {ordinary}, {expanded})"


def _calendar_prefix(wire: str, year: str) -> str:
    # Trino's output supplies a two-digit month/day/clock independent of session
    # format settings. Normalize expanded-year signs to the toolkit ISO spelling.
    month_day = f"regexp_extract(split_part({wire}, ' ', 1), '(-[0-9]{{2}}-[0-9]{{2}})$', 1)"
    clock = f"regexp_extract(split_part({wire}, ' ', 2), '^([0-9]{{2}}:[0-9]{{2}}:[0-9]{{2}})', 1)"
    return _cat(_iso_year(year), month_day, "'T'", clock)


def _fixed_fraction(wire: str, precision: int) -> str:
    return "''" if not precision else _cat("'.'", _digits(wire, precision))


def _python_fraction(wire: str, *, pandas: bool) -> str:
    six = _digits(wire, 6)
    micros = f"CAST({six} AS BIGINT)"
    micro_text = _cat("'.'", six)
    python = f"IF({micros} = 0, '', {micro_text})"
    if not pandas:
        return python
    nine = _digits(wire, 9)
    nanoseconds = f"CAST(substr({nine}, 7, 3) AS BIGINT)"
    nano_text = _cat("'.'", nine)
    return f"IF({nanoseconds} = 0, {python}, {nano_text})"


def _epoch_ticks(value: str, precision: int, *, aware: bool) -> str:
    epoch = "TIMESTAMP '1970-01-01 00:00:00 UTC'" if aware else "TIMESTAMP '1970-01-01 00:00:00'"
    seconds = f"date_diff('second', {epoch}, date_trunc('second', {value}))"
    return (
        f"(CAST({seconds} AS DECIMAL(38,0)) * DECIMAL '{10**precision}' "
        f"+ {_fraction(_wire(value), precision)})"
    )


def _offset_seconds(value: str, precision: int) -> str:
    utc = f"CAST(at_timezone({value}, 'UTC') AS TIMESTAMP({precision}))"
    local = f"CAST({value} AS TIMESTAMP({precision}))"
    return f"date_diff('second', {utc}, {local})"


def _ambiguity(value: str, precision: int) -> str:
    local = f"CAST({value} AS TIMESTAMP({precision}))"
    before = _offset_seconds(f"date_add('hour', -24, {value})", precision)
    after = _offset_seconds(f"date_add('hour', 24, {value})", precision)
    difference = f"({after} - {before})"
    earlier = f"CAST(date_add('second', -{difference}, {value}) AS TIMESTAMP({precision}))"
    later = f"CAST(date_add('second', {difference}, {value}) AS TIMESTAMP({precision}))"
    fixed = (
        f"(regexp_like(timezone({value}), '^[+-]') OR "
        f"timezone({value}) IN ('UTC', 'GMT', 'Z', 'Etc/UTC', 'Etc/GMT'))"
    )
    probe = f"({difference} <> 0 AND ({earlier} = {local} OR {later} = {local}))"
    return f"IF({fixed} OR NOT {_closed_range(f'year({value})', 1, 9999)}, FALSE, {probe})"


def _failure(wire: str) -> str:
    # An intentionally invalid integer cast is data-dependent (so it is not
    # folded out of an unselected IF branch), but its diagnostic contains no cell.
    token = _cat(
        "'unsupported-native-temporal-'", f"CAST(length(CAST({wire} AS VARCHAR)) AS VARCHAR)"
    )
    return f"CAST(CAST({token} AS BIGINT) AS VARCHAR)"


def _bound(fields: list[str], body: str) -> str:
    return f"element_at(transform(ARRAY[ROW({', '.join(fields)})], _atk_temporal -> {body}), 1)"


def _timestamp_fields(value: str, precision: int, *, aware: bool) -> list[str]:
    utc = f"at_timezone({value}, 'UTC')" if aware else value
    return [
        _wire(value),
        _wire(utc),
        _epoch_ticks(value, precision, aware=aware),
        f"timezone({value})" if aware else "CAST(NULL AS VARCHAR)",
        f"year({value})",
        f"year({utc})",
        _offset_seconds(value, precision) if aware else "CAST(0 AS BIGINT)",
        _ambiguity(value, precision) if aware else "FALSE",
    ]


def _timestamp_valid(*, aware: bool) -> str:
    if not aware:
        return "TRUE"
    calendar = _calendar_years_valid()
    permitted_wide_zone = (
        "(regexp_like(_atk_temporal[4], '^[+-]') OR "
        "_atk_temporal[4] IN ('UTC', 'GMT', 'Z', 'Etc/UTC', 'Etc/GMT'))"
    )
    return f"(NOT _atk_temporal[8] AND ({calendar} OR {permitted_wide_zone}))"


def top_text_expression(
    column_sql: str, source_type: str, *, nested_conversion: bool = False
) -> str | None:
    """Plain UTC ISO text for native TIMESTAMP values, including expanded years."""
    metadata = _metadata(source_type)
    if metadata is None or metadata[0] not in _TIMESTAMP:
        return None
    _family, precision, aware = metadata
    fraction = _fixed_fraction("_atk_temporal[2]", precision)
    if nested_conversion and precision <= _PANDAS_PRECISION:
        carrier = _calendar_years_valid()
        if precision > _PYTHON_PRECISION:
            carrier = f"({carrier} AND {_pandas_timestamp_range(precision)})"
        # convert_nested drops source precision hints at its scalar boundary.
        # Datetime/pandas ISO therefore uses its natural 0/6/9 digit fraction;
        # ExactTemporal retains declared precision, including expanded years.
        natural = _python_fraction("_atk_temporal[2]", pandas=precision > _PYTHON_PRECISION)
        fraction = f"IF({carrier}, {natural}, {fraction})"
    text = _cat(
        _calendar_prefix("_atk_temporal[2]", "_atk_temporal[6]"),
        fraction,
        "'+00:00'" if aware else "''",
    )
    body = f"IF({_timestamp_valid(aware=aware)}, {text}, {_failure('_atk_temporal[1]')})"
    expression = _bound(_timestamp_fields(column_sql, precision, aware=aware), body)
    return f"IF({column_sql} IS NULL, NULL, {expression})"


def validation_condition(column_sql: str, source_type: str) -> str | None:
    """Null-safe source validity predicate for scalar preflight COUNT queries."""
    metadata = _metadata(source_type)
    if metadata is None:
        return None
    family, precision, aware = metadata
    if family == _INTERVAL:
        condition = _bound([_interval_milliseconds(column_sql)], _interval_valid())
        return f"({column_sql} IS NULL OR {condition})"
    if family not in _TIMESTAMP or not aware:
        return "TRUE"
    expression = _bound(
        _timestamp_fields(column_sql, precision, aware=True),
        _timestamp_valid(aware=True),
    )
    return f"({column_sql} IS NULL OR {expression})"


def _offset_days(seconds: str) -> str:
    # Integer division truncates toward zero. Correct its negative half to the
    # floor division used by datetime.timedelta's normalized days/seconds pair.
    return f"IF({seconds} >= 0, {seconds} / 86400, -((-{seconds} + 86399) / 86400))"


def _zone_descriptor(quote: Callable[[str], str]) -> str:
    seconds = "_atk_temporal[7]"
    days = _offset_days(seconds)
    remainder = f"({seconds} - ({days}) * 86400)"
    label = f"IF({seconds} = 0, 'UTC', concat('UTC', _atk_temporal[4]))"
    fixed = _cat(
        "'[\"fixed\",'",
        f"CAST({days} AS VARCHAR)",
        "','",
        f"CAST({remainder} AS VARCHAR)",
        "',0,'",
        quote(label),
        "']'",
    )
    named = _cat("'[\"named\",'", quote("_atk_temporal[4]"), "']'")
    return f"IF(regexp_like(_atk_temporal[4], '^[+-]'), {fixed}, {named})"


def _encoded_timestamp(
    value: str, precision: int, *, aware: bool, quote: Callable[[str], str]
) -> str:
    calendar = _calendar_years_valid()
    raw = _cat(
        "'[\"ticks\",'",
        quote("CAST(_atk_temporal[3] AS VARCHAR)"),
        f"',{precision},'",
        quote("_atk_temporal[4]") if aware else "'null'",
        "',false]'" if aware else "',false,true]'",
    )
    zone = _zone_descriptor(quote) if aware else "'null'"
    datetime = _cat(
        "'[\"datetime\",'",
        quote(
            _cat(
                _calendar_prefix("_atk_temporal[1]", "_atk_temporal[5]"),
                _python_fraction("_atk_temporal[1]", pandas=precision > _PYTHON_PRECISION),
            )
        ),
        "','",
        zone,
        "',0]'",
    )
    if precision <= _PYTHON_PRECISION:
        use_datetime = calendar
    elif precision <= _PANDAS_PRECISION:
        use_datetime = f"({calendar} AND {_pandas_timestamp_range(precision)})"
    else:
        use_datetime = "FALSE"
    selected = f"IF({use_datetime}, {datetime}, {raw})"
    body = f"IF({_timestamp_valid(aware=aware)}, {selected}, {_failure('_atk_temporal[1]')})"
    return _bound(_timestamp_fields(value, precision, aware=aware), body)


def _clock_offset(wire: str) -> str:
    zone = f"regexp_extract({wire}, '([+-][0-9]{{2}}:[0-9]{{2}})$', 1)"
    minutes = f"(CAST(substr({zone}, 2, 2) AS BIGINT) * 60 + CAST(substr({zone}, 5, 2) AS BIGINT))"
    return f"IF(substr({zone}, 1, 1) = '-', -{minutes}, {minutes})"


def _encoded_clock(value: str, precision: int, *, aware: bool, quote: Callable[[str], str]) -> str:
    wire = "_atk_temporal[1]"
    offset = _clock_offset(wire) if aware else "CAST(NULL AS BIGINT)"
    seconds = (
        f"(CAST(substr({wire}, 1, 2) AS BIGINT) * 3600 "
        f"+ CAST(substr({wire}, 4, 2) AS BIGINT) * 60 "
        f"+ CAST(substr({wire}, 7, 2) AS BIGINT))"
    )
    ticks = (
        f"(CAST({seconds} AS DECIMAL(38,0)) * DECIMAL '{10**precision}' "
        f"+ {_fraction(wire, precision)})"
    )
    raw = _cat(
        "'[\"clock_ticks\",'",
        quote(f"CAST({ticks} AS VARCHAR)"),
        f"',{precision},'",
        f"CAST({offset} AS VARCHAR)" if aware else "'null'",
        "',null]'",
    )
    clock = _cat(
        f"substr({wire}, 1, 8)",
        _python_fraction(wire, pandas=False),
        f"regexp_extract({wire}, '([+-][0-9]{{2}}:[0-9]{{2}})$', 1)" if aware else "''",
    )
    if aware:
        offset_seconds = f"(({offset}) * 60)"
        days = _offset_days(offset_seconds)
        remainder = f"({offset_seconds} - ({days}) * 86400)"
        label = (
            f"IF(({offset}) = 0, 'UTC', concat('UTC', "
            f"regexp_extract({wire}, '([+-][0-9]{{2}}:[0-9]{{2}})$', 1)))"
        )
        zone = _cat(
            "'[\"fixed\",'",
            f"CAST({days} AS VARCHAR)",
            "','",
            f"CAST({remainder} AS VARCHAR)",
            "',0,'",
            quote(label),
            "']'",
        )
    else:
        zone = "'null'"
    normal = _cat("'[\"time\",'", quote(clock), "','", zone, "',0]'")
    submicro = (
        f"CAST(substr({_digits(wire, 12)}, 7, 6) AS BIGINT) <> 0"
        if precision > _PYTHON_PRECISION
        else "FALSE"
    )
    return _bound([_wire(value)], f"IF({submicro}, {raw}, {normal})")


def _interval_milliseconds(value: str) -> str:
    return f"CAST(to_milliseconds({value}) AS DECIMAL(38,0))"


def _interval_days() -> str:
    milliseconds = "_atk_temporal[1]"
    remainder = f"mod({milliseconds}, DECIMAL '86400000')"
    correction = f"IF({milliseconds} < 0 AND {remainder} <> 0, DECIMAL '86400000', DECIMAL '0')"
    return f"(({milliseconds} - {remainder} - {correction}) / DECIMAL '86400000')"


def _interval_valid() -> str:
    return _closed_range(_interval_days(), "DECIMAL '-999999999'", "DECIMAL '999999999'")


def _encoded_interval(value: str) -> str:
    remainder = f"(_atk_temporal[1] - {_interval_days()} * DECIMAL '86400000')"
    micros = f"(mod({remainder}, DECIMAL '1000') * DECIMAL '1000')"
    seconds = f"(({remainder} - mod({remainder}, DECIMAL '1000')) / DECIMAL '1000')"
    encoded = _cat(
        "'[\"timedelta\",'",
        f"CAST(CAST({_interval_days()} AS BIGINT) AS VARCHAR)",
        "','",
        f"CAST(CAST({seconds} AS BIGINT) AS VARCHAR)",
        "','",
        f"CAST(CAST({micros} AS BIGINT) AS VARCHAR)",
        "']'",
    )
    return _bound(
        [_interval_milliseconds(value)],
        f"IF({_interval_valid()}, {encoded}, {_failure('_atk_temporal[1]')})",
    )


def encoded_value_expression(
    column_sql: str, source_type: str, *, quote: Callable[[str], str] | None = None
) -> str | None:
    """Tagged encode_value JSON selected by the exact source carrier policy."""
    metadata = _metadata(source_type)
    if metadata is None:
        return None
    family, precision, aware = metadata
    quote = quote or _default_quote
    if family == _INTERVAL:
        encoded = _encoded_interval(column_sql)
    elif family in _TIMESTAMP:
        encoded = _encoded_timestamp(column_sql, precision, aware=aware, quote=quote)
    else:
        encoded = _encoded_clock(column_sql, precision, aware=aware, quote=quote)
    return f"IF({column_sql} IS NULL, '[\"null\"]', {encoded})"
