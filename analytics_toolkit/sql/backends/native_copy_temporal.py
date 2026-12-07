"""Native SQL for the existing explicit temporal conversion policies."""

from __future__ import annotations

from typing import Any, cast

from .native_copy_types import copy_type
from .type_resolution import integer_domain, is_timestamp_type, parse_native_type, timestamp_scale

_MILLISECOND_SCALE = 3
_MICROSECOND_SCALE = 6
_NANOSECOND_SCALE = 9


def copy_scale(backend: str, native: str) -> int:
    native = copy_type(backend, native)
    if backend == "trino" and is_timestamp_type(native):
        from .trino.timestamp_bounds import timestamp_type  # noqa: PLC0415

        return cast("tuple[int, bool]", timestamp_type(native))[0]
    return timestamp_scale(native)


def timestamp_copy(adapter: Any, source: str, source_type: str, target_type: str) -> str | None:
    """Normalize before CAST, including awareness changes and storage aliases."""
    backend = adapter.backend
    source_type, target_type = copy_type(backend, source_type), copy_type(backend, target_type)
    if not is_timestamp_type(target_type):
        return None
    if backend == "ch" and (
        integer_domain(source_type, backend="ch") is not None
        or parse_native_type(source_type).base.name in {"bool", "boolean"}
    ):
        return _integer_timestamp_copy(source, target_type)
    if not is_timestamp_type(source_type):
        return None
    scale = copy_scale(backend, target_type)
    original_scale = copy_scale(backend, source_type)
    if backend == "gp":
        return _gp_timestamp_copy(source, source_type, scale, original_scale)
    if backend == "trino":
        return _trino_timestamp_copy(source, source_type, scale, original_scale)
    if backend == "ch" and scale < original_scale:
        pattern = f"([.][0-9]{{{scale}}})[0-9]+" if scale else "[.][0-9]+"
        replacement = "'\\\\1'" if scale else "''"
        utc_type = source_type.replace(
            parse_native_type(source_type).base.original,
            f"DateTime64({original_scale}, 'UTC')",
        )
        source = (
            f"CAST(replaceRegexpAll(toString({source}, 'UTC'), '{pattern}', {replacement}) "
            f"AS {utc_type})"
        )
    return source


def _integer_timestamp_copy(source: str, target_type: str) -> str:
    scale = copy_scale("ch", target_type)
    if parse_native_type(target_type).base.name == "datetime":
        return f"toDateTime(CAST({source} AS Nullable(UInt32)))"
    unit, digits = (
        ("Milli", _MILLISECOND_SCALE)
        if scale <= _MILLISECOND_SCALE
        else ("Micro", _MICROSECOND_SCALE)
        if scale <= _MICROSECOND_SCALE
        else ("Nano", _NANOSECOND_SCALE)
    )
    return (
        f"fromUnixTimestamp64{unit}(CAST({source} AS Nullable(Int64)) * {10 ** (digits - scale)})"
    )


def _gp_timestamp_copy(source: str, source_type: str, scale: int, original_scale: int) -> str:
    aware = "with time zone" in parse_native_type(source_type).base.name
    suffix = "+00" if aware else ""
    source = (
        f"CASE WHEN {source} = 'infinity'::{source_type} "
        f"THEN '9999-12-31 23:59:59.999999{suffix}'::{source_type} "
        f"WHEN {source} = '-infinity'::{source_type} "
        f"THEN '0001-01-01 00:00:00{suffix}'::{source_type} ELSE {source} END"
    )
    if scale < original_scale:
        unit = 10 ** (6 - scale)
        return (
            f"(({source}) - mod(CAST(EXTRACT(MICROSECONDS FROM ({source})) AS NUMERIC), "
            f"{unit}) * INTERVAL '1 microsecond')"
        )
    return source


def _trino_timestamp_copy(source: str, source_type: str, scale: int, original_scale: int) -> str:
    aware = "with time zone" in parse_native_type(source_type).base.name
    clock = f"at_timezone({source}, 'UTC')" if aware else source
    if scale >= original_scale:
        return clock
    # Anchor fractional matching to the clock, never a locale date/zone.
    pattern = f"([:][0-9]{{2}}[.][0-9]{{{scale}}})[0-9]+" if scale else "([:][0-9]{2})[.][0-9]+"
    return f"CAST(regexp_replace(CAST({clock} AS VARCHAR), '{pattern}', '$1') AS {source_type})"


def temporal_condition(
    adapter: Any, source: str, source_type: str, target_type: str, converted: str
) -> str | None:
    """Prove range/admission while allowing the writer's intentional rounding."""
    backend = adapter.backend
    source_type, target_type = copy_type(backend, source_type), copy_type(backend, target_type)
    source_name, target_name = (
        parse_native_type(source_type).base.name,
        parse_native_type(target_type).base.name,
    )
    if backend in {"gp", "trino"}:
        timestamps = is_timestamp_type(source_type) and is_timestamp_type(target_type)
        clocks = (
            source_name.startswith("time")
            and target_name.startswith("time")
            and not (is_timestamp_type(source_type) or is_timestamp_type(target_type))
        )
        if (
            timestamps
            or clocks
            or (
                backend == "gp"
                and source_name.startswith("interval")
                and target_name.startswith("interval")
            )
        ):
            return f"CAST({converted} AS {target_type}) IS NOT NULL"
        return None
    if backend != "ch" or not is_timestamp_type(target_type):
        return None
    scale = copy_scale("ch", target_type)
    if integer_domain(source_type, backend="ch") is not None or source_name in {"bool", "boolean"}:
        ticks = f"toInt128({source})"
    elif is_timestamp_type(source_type):
        original_scale = copy_scale("ch", source_type)
        raw = (
            f"toInt128(reinterpret({source}, 'Int64'))"
            if source_name == "datetime64"
            else f"toInt128(toUInt32({source}))"
        )
        if original_scale > scale:
            unit = 10 ** (original_scale - scale)
            ticks = f"(intDiv({raw}, {unit}) - if({raw} < 0 AND modulo({raw}, {unit}) != 0, 1, 0))"
        else:
            ticks = f"({raw} * {10 ** (scale - original_scale)})"
    elif source_name in {"date", "date32"}:
        # The resulting local midnight must exist and have only one instant.
        from .temporal_context import effective_timezone  # noqa: PLC0415

        zone = effective_timezone(target_type) or "UTC"
        escaped = zone.replace("'", "''")
        midnight = f"toDateTime64({source}, {scale}, '{escaped}')"
        expected = f"concat(toString({source}), ' 00:00:00')"
        wall = f"formatDateTime({midnight}, '%Y-%m-%d %H:%i:%S', '{escaped}')"
        unique = []
        for seconds in (-172800, 172800):
            other = f"addSeconds({midnight}, {seconds})"
            alternate = (
                f"addSeconds({midnight}, timezoneOffset({midnight}) - timezoneOffset({other}))"
            )
            unique.append(
                f"({alternate} = {midnight} OR formatDateTime({alternate}, "
                f"'%Y-%m-%d %H:%i:%S', '{escaped}') != {expected})"
            )
        lower, upper = (
            (0, 2**32 - 1)
            if target_name == "datetime"
            else (
                max(-(2**63), -2208988800 * 10**scale),
                min(2**63 - 1, 10413792000 * 10**scale - 1),
            )
        )
        ticks = f"toInt128(reinterpret({midnight}, 'Int64'))"
        return (
            f"({wall} = {expected} AND {' AND '.join(unique)} "
            f"AND {ticks} >= toInt128('{lower}') AND {ticks} <= toInt128('{upper}'))"
        )
    else:
        return "FALSE"
    lower, upper = (
        (0, 2**32 - 1)
        if target_name == "datetime"
        else (max(-(2**63), -2208988800 * 10**scale), min(2**63 - 1, 10413792000 * 10**scale - 1))
    )
    return f"({ticks} >= toInt128('{lower}') AND {ticks} <= toInt128('{upper}'))"
