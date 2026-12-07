"""Exact stock-driver ClickHouse timestamp carriers, compiled without row reads."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any, cast

from sqlglot import parse_one

from analytics_toolkit.sql.backends.type_resolution import parse_native_type

from .native_json_timezone import native_json_timezone_offset
from .native_json_timezone_descriptor import (
    native_json_system_timezone,
    native_json_timezone_descriptor,
)

if TYPE_CHECKING:
    from .native_text_opaque import OpaqueEncoder


def native_json_timestamp_domain(*, system: bool) -> tuple[int, int]:
    """Probe only fixed codec-domain metadata against the actual host clock."""

    def accepted(seconds: int) -> bool:
        try:
            datetime.fromtimestamp(seconds, None if system else timezone.utc)
        except (OverflowError, OSError, ValueError):
            return False
        return True

    low, high = -62135596800, 0
    while low < high:
        middle = (low + high) // 2
        if accepted(middle):
            high = middle
        else:
            low = middle + 1
    minimum = low
    low, high = 0, 253402300799
    while low < high:
        middle = (low + high + 1) // 2
        if accepted(middle):
            low = middle
        else:
            high = middle - 1
    return minimum, low


def _literal(value: str) -> str:
    return "'" + value.replace("\\", "\\\\").replace("'", "\\'") + "'"


def _dynamic_zone(value: str, native: str, encoder: OpaqueEncoder) -> str | None:
    parsed = parse_native_type(native)
    path = encoder.paths.get(value, ())
    column = path[0] if path else None
    overrides = encoder.context.get("dynamic_column_timezones", {}) or {}
    if column in overrides:
        zone = overrides[column]
    elif len(parsed.arguments) > (1 if parsed.name == "datetime64" else 0):
        zone = parse_one(parsed.arguments[-1], read="clickhouse").this
    else:
        zone = encoder.context["dynamic_default_timezone"]
    if zone in {"UTC", "Etc/UTC", "GMT", "Etc/GMT", "Z"} and encoder.context.get(
        "dynamic_utc_naive", encoder.context.get("dynamic_tz_mode", "naive_utc") == "naive_utc"
    ):
        return None
    return None if zone is None else str(zone)


def _dynamic_timestamp(
    value: str, native: str, encoder: OpaqueEncoder, *, node: bool
) -> str | None:
    if "dynamic_default_timezone" not in encoder.context:
        return None
    parsed = parse_native_type(native)
    scale = int(parsed.arguments[0]) if parsed.name == "datetime64" else 0
    ticks = f"toInt128({encoder.ticks(value, parsed.name)})"
    factor = 10**scale
    seconds = (
        f"(intDiv({ticks}, {factor}) - if({ticks} < 0 AND modulo({ticks}, {factor}) != 0, 1, 0))"
    )
    micros = f"({seconds} * 1000000 + intDiv(({ticks} - {seconds} * {factor}) * 1000000, {factor}))"
    zone = _dynamic_zone(value, native, encoder)
    provider = _dynamic_provider(value, native, zone, encoder)
    kind = provider["kind"]
    fold = "'0'"
    if zone and kind == "zoneinfo":
        info = native_json_system_timezone(micros, zone, encoder=encoder)
        offset = f"tupleElement({info}, 1)"
        fold = f"toString(tupleElement({info}, 2))"
    elif kind == "fixed":
        offset = str(provider["seconds"])
    else:
        offset = (
            native_json_timezone_offset(micros, zone, constant=encoder.constant) if zone else "0"
        )
    wall = f"({micros} + ({offset}) * 1000000)"
    raw = wall if node else micros
    whole = f"intDiv({raw} - modulo({raw}, 1000000), 1000000)"
    whole_text, fractional_text = encoder.timestamp(whole, 0), encoder.timestamp(raw, 6)
    text = f"if(modulo({raw}, 1000000) = 0, {whole_text}, {fractional_text})"
    if node or zone is None:
        text = f"replaceRegexpOne({text}, '[+]00:00$', '')"
    invalid = (
        f"({seconds} < -62135596800 OR {seconds} > 253402300799 "
        f"OR ({seconds} + ({offset})) < -62135596800 "
        f"OR ({seconds} + ({offset})) > 253402300799)"
    )
    text = (
        f"substring({text}, 1 + throwIf({invalid}, "
        "'Dynamic timestamp exceeds source datetime range'))"
    )
    if not node:
        return text
    if zone is None:
        descriptor = _literal("null")
    elif kind == "zoneinfo":
        descriptor = _literal(json.dumps(["named", zone], separators=(",", ":")))
    elif kind == "fixed":
        days, fixed_seconds = divmod(int(provider["seconds"]), 86400)
        descriptor = _literal(
            json.dumps(["fixed", days, fixed_seconds, 0, provider["label"]], separators=(",", ":"))
        )
    else:
        descriptor = native_json_timezone_descriptor(
            micros, zone, offset_sql=offset, encoder=encoder
        )
    return encoder.tag("datetime", encoder.quote(text), descriptor, fold)


def _dynamic_provider(
    value: str, native: str, zone: str | None, encoder: OpaqueEncoder
) -> dict[str, Any]:
    from .native_http_timezone import resolve_http_timezone, timezone_provider  # noqa: PLC0415

    parsed = parse_native_type(native)
    path = encoder.paths.get(value, ())
    column = path[0] if path else None
    if column in (encoder.context.get("dynamic_column_timezones") or {}):
        provider = (encoder.context.get("dynamic_column_timezone_providers") or {}).get(column)
    elif len(parsed.arguments) > (1 if parsed.name == "datetime64" else 0):
        provider = encoder.context.get("dynamic_schema_timezone_provider")
    else:
        provider = encoder.context.get("dynamic_default_timezone_provider")
    if provider is None or (zone and zone.startswith("Fixed/")):
        return timezone_provider(resolve_http_timezone(zone)) if zone else {"kind": "naive"}
    return cast("dict[str, Any]", provider)


def _native_json_microseconds(
    value: str, name: str, scale: int, encoder: OpaqueEncoder, *, system: bool = False
) -> str:
    """Mirror the SDK's floating divisor and Python signed-fraction rounding."""
    ticks = encoder.ticks(value, name)
    # The installed SDK makes scale a float; Python therefore rounds the int
    # operand to Float64 before division, unlike int/int true division.
    quotient = f"(toFloat64({ticks}) / toFloat64({10**scale}))"

    def rounded(seconds: str) -> str:
        whole = f"trunc({seconds})"
        micros = f"roundBankers(({seconds} - {whole}) * 1000000)"
        return f"(toInt128({whole}) * 1000000 + toInt128({micros}))"

    raw = encoder.bind(quotient, rounded)
    prefix = "native_json_timestamp_" if system else "native_json_timestamp_aware_"
    minimum = (
        int(
            encoder.context.get(
                prefix + "min_seconds",
                encoder.context.get("native_json_timestamp_min_seconds", -62135596800),
            )
        )
        * 1000000
    )
    maximum = (
        int(
            encoder.context.get(
                prefix + "max_seconds",
                encoder.context.get("native_json_timestamp_max_seconds", 253402300799),
            )
        )
        * 1000000
        + 999999
    )
    return encoder.bind(
        raw,
        lambda value: (
            f"({value} + toInt128(throwIf("
            f"{value} < {minimum} OR {value} > {maximum}, "
            "'Native JSON timestamp exceeds host decoder range')))"
        ),
    )


def native_json_key_timestamp(value: str, native: str, encoder: OpaqueEncoder) -> str | None:
    """Python datetime key identity from the native JSON decoder's rounded clock."""
    parsed = parse_native_type(native)
    scale = int(parsed.arguments[0]) if parsed.name == "datetime64" else 0
    aware = len(parsed.arguments) > (1 if parsed.name == "datetime64" else 0)
    raw = _native_json_microseconds(
        value,
        parsed.name,
        scale,
        encoder,
        system=not aware and encoder.context.get("native_json_naive_timezone_mode") == "system",
    )
    if aware:
        return f"concat('datetime-aware:', toString({raw}))"
    zone = encoder.context.get("native_json_naive_timezone")
    if zone is None:
        return None

    def wall(micros: str) -> str:
        if encoder.context.get("native_json_naive_timezone_mode") == "system":
            info = native_json_system_timezone(micros, str(zone), encoder=encoder)
            offset = f"tupleElement({info}, 1)"
        else:
            offset = native_json_timezone_offset(micros, str(zone), constant=encoder.constant)
        return f"concat('datetime-naive:', toString({micros} + toInt128({offset}) * 1000000))"

    return encoder.bind(raw, wall)


def _native_json_timestamp(value: str, native: str, encoder: OpaqueEncoder) -> str | None:
    parsed = parse_native_type(native)
    scale = int(parsed.arguments[0]) if parsed.name == "datetime64" else 0
    zone_index = 1 if parsed.name == "datetime64" else 0
    aware = len(parsed.arguments) > zone_index
    if not aware and encoder.context.get("native_json_naive_timezone") is None:
        return None
    zone = (
        str(parse_one(parsed.arguments[-1], read="clickhouse").this)
        if aware
        else str(encoder.context["native_json_naive_timezone"])
    )
    raw = _native_json_microseconds(
        value,
        parsed.name,
        scale,
        encoder,
        system=not aware and encoder.context.get("native_json_naive_timezone_mode") == "system",
    )

    def encode(micros: str, timezone: str) -> str:
        offset = f"tupleElement({timezone}, 1)"
        fold = f"toString(tupleElement({timezone}, 2))"
        wall = f"({micros} + toInt128({offset}) * 1000000)"
        whole = f"(intDiv({wall}, 1000000) - if({wall} < 0 AND modulo({wall}, 1000000) != 0, 1, 0))"
        seconds_text = encoder.timestamp(whole, 0)
        fractional_text = encoder.timestamp(wall, 6)
        text = f"if(modulo({wall}, 1000000) = 0, {seconds_text}, {fractional_text})"
        text = f"replaceRegexpOne({text}, '[+]00:00$', '')"
        descriptor = (
            native_json_timezone_descriptor(micros, zone, offset_sql=offset, encoder=encoder)
            if aware
            else _literal("null")
        )
        node = encoder.tag("datetime", encoder.quote(text), descriptor, fold)
        invalid = (
            f"({micros} < -62135596800000000 OR {micros} > 253402300799999999 "
            f"OR {wall} < -62135596800000000 OR {wall} > 253402300799999999)"
        )
        return (
            f"substring({node}, 1 + throwIf({invalid}, "
            "'JSON timestamp exceeds source datetime range'))"
        )

    def source_timezone(micros: str) -> str:
        if not aware and encoder.context.get("native_json_naive_timezone_mode") == "system":
            return native_json_system_timezone(micros, zone, encoder=encoder)
        return f"tuple({native_json_timezone_offset(micros, zone, constant=encoder.constant)}, 0)"

    return encoder.bind(
        raw, lambda micros: encoder.bind(source_timezone(micros), lambda info: encode(micros, info))
    )
