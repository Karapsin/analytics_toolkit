"""Exact native JSON datetime timezone descriptors from installed codec metadata.

Pytz can disagree with canonical ZoneInfo, including its frozen final offset and
its fold=0 wall interpretation. Preserve exact_values' named-versus-fixed rule
using TZif metadata and a finite Gregorian cycle for POSIX recurrence rules.
"""

from __future__ import annotations

import datetime as dt
import json
from bisect import bisect_right
from functools import lru_cache
from hashlib import sha256
from importlib import import_module
from io import BytesIO
from pathlib import Path
from threading import RLock
from typing import TYPE_CHECKING, Any, Tuple, cast
from weakref import WeakKeyDictionary

from analytics_toolkit.sql.backends.calendar_ticks import civil_from_days, days_from_civil
from analytics_toolkit.sql.connection.errors import InvalidSqlInputError
from analytics_toolkit.sql.core.temporal_zones import ZoneInfoNotFoundError, canonical_named_zone

if TYPE_CHECKING:
    from .native_text_opaque import OpaqueEncoder

Entry = Tuple[int, int, str]
UtcEntry = Tuple[int, int, int]
_MIN_WALL_SECONDS = -62135596801
_CYCLE_YEAR = 2000
_CYCLE_YEARS = 400
_CYCLE_SECONDS = 146097 * 86400
_EPOCH = dt.datetime(1970, 1, 1, tzinfo=dt.timezone.utc)
_BINDING_LOCK = RLock()
_BOUND_TZIF: WeakKeyDictionary[dt.tzinfo, str] = WeakKeyDictionary()


def _zone_rule_error() -> InvalidSqlInputError:
    return InvalidSqlInputError(
        "Canonical timezone rules changed or could not be certified. "
        "Reload the named timezone or use an explicit SQL conversion before writing."
    )


def _tzif_bytes(name: str) -> bytes:
    try:
        path_module = import_module("zoneinfo._tzpath")
        common = import_module("zoneinfo._common")
    except ImportError:
        path_module = import_module("backports.zoneinfo._tzpath")
        common = import_module("backports.zoneinfo._common")
    path = path_module.find_tzfile(name)
    if path is not None:
        return Path(path).read_bytes()
    with common.load_tzdata(name) as handle:
        return cast("bytes", handle.read())


def _rule_probes(zone: Any) -> set[int]:
    # Check the installed TZif's boundaries against the canonical object before
    # binding the artifact, including its recurring rules and both local folds.
    transitions = zone._trans_utc  # noqa: SLF001 -- parsed timezone metadata.
    local = zone._trans_local  # noqa: SLF001 -- parsed timezone metadata.
    probes = {0, *transitions, *local[0], *local[1]}
    for year in (1900, 2000, 2050, 2400):
        probes.update(days_from_civil(year, month, 1) * 86400 for month in (1, 7))
    tail = zone._tz_after  # noqa: SLF001 -- parsed POSIX tail metadata.
    if hasattr(tail, "transitions"):
        latest = civil_from_days(transitions[-1] // 86400)[0] if transitions else 1970
        first = max(_CYCLE_YEAR, (latest // _CYCLE_YEARS + 1) * _CYCLE_YEARS)
        for year in range(first, min(first + _CYCLE_YEARS, 10000)):
            start, end = tail.transitions(year)
            std, dst = _info(tail.std)[0], _info(tail.dst)[0]
            probes.update((start, end, start - std, end - dst))
            probes.update((start + tail.dst_diff, end - tail.dst_diff))
    return probes


def _wall_info(value: dt.datetime) -> tuple[dt.timedelta | None, str | None, int]:
    return value.utcoffset(), value.tzname(), value.fold


def _matches_installed_rules(canonical: dt.tzinfo, parsed: Any) -> bool:
    for boundary in _rule_probes(parsed):
        for seconds in (boundary - 1, boundary):
            try:
                instant = _EPOCH + dt.timedelta(seconds=seconds)
            except OverflowError:
                continue
            for fold in (0, 1):
                wall = instant.replace(tzinfo=canonical, fold=fold)
                if _wall_info(wall) != _wall_info(wall.replace(tzinfo=parsed)):
                    return False
            try:
                actual = instant.astimezone(canonical)
                expected = instant.astimezone(parsed)
            except OverflowError:
                continue
            if _wall_info(actual) != _wall_info(expected):
                return False
    return True


@lru_cache(maxsize=128)
def _parse_bound_tzif(name: str, canonical: dt.tzinfo, payload: bytes) -> Any:
    try:
        module = import_module("zoneinfo._zoneinfo")
    except ImportError:
        module = import_module("backports.zoneinfo._zoneinfo")
    parsed = module.ZoneInfo.from_file(BytesIO(payload), key=name)
    if not _matches_installed_rules(canonical, parsed):
        raise _zone_rule_error()
    return parsed


def _canonical_tzif(name: str) -> tuple[str, Any]:
    try:
        canonical = canonical_named_zone(name)
        payload = _tzif_bytes(name)
        digest = sha256(payload).hexdigest()
        with _BINDING_LOCK:
            previous = _BOUND_TZIF.get(canonical)
            if previous is not None and previous != digest:
                raise _zone_rule_error()
            parsed = _parse_bound_tzif(name, canonical, payload)
            if canonical_named_zone(name) is not canonical:
                raise _zone_rule_error()
            _BOUND_TZIF[canonical] = digest
    except (ValueError, OSError, ImportError, TypeError, ZoneInfoNotFoundError) as error:
        raise _zone_rule_error() from error
    return digest, parsed


def canonical_timezone_rule_identity(zone_name: str) -> str:
    """Stable canonical TZif identity for a certification or retry context."""
    return _canonical_tzif(zone_name)[0]


def _descriptor_zone(zone_name: str, encoder: OpaqueEncoder) -> Any:
    digest, zone = _canonical_tzif(zone_name)
    expected = encoder.context.get("canonical_timezone_rules", {}).get(zone_name)
    if expected is not None and expected != digest:
        raise _zone_rule_error()
    return zone


def _literal(value: str) -> str:
    return "'" + value.replace("\\", "\\\\").replace("'", "\\'") + "'"


def _info(value: Any) -> tuple[int, str]:
    return int(value.utcoff.total_seconds()), str(value.tzname)


def _cycle(tail: Any) -> tuple[Entry, ...]:
    base = days_from_civil(_CYCLE_YEAR, 1, 1) * 86400
    boundaries = {base}
    for year in range(_CYCLE_YEAR - 1, _CYCLE_YEAR + _CYCLE_YEARS + 1):
        start, end = tail.transitions(year)
        # Exact fold=0 adjustment in the stdlib's parsed POSIX rule evaluator.
        if tail.dst_diff >= 0:
            start += tail.dst_diff
        else:
            end -= tail.dst_diff
        boundaries.update((start, end, days_from_civil(year, 1, 1) * 86400))
    result: list[Entry] = []
    previous: tuple[int, str] | None = None
    for boundary in sorted(boundaries):
        if not base <= boundary < base + _CYCLE_SECONDS:
            continue
        # Rule boundaries can cross a year; ask the existing parsed evaluator
        # using the actual calendar year, just like ZoneInfo's wall lookup.
        year = _CYCLE_YEAR
        while days_from_civil(year + 1, 1, 1) * 86400 <= boundary:
            year += 1
        current = _info(tail.get_trans_info(boundary, year, 0))
        if current != previous:
            result.append((int(boundary - base), *current))
            previous = current
    return tuple(result)


def canonical_local_metadata(
    zone_name: str,
) -> tuple[tuple[Entry, ...], tuple[Entry, ...], int | None]:
    """Read wall-time rules bound to the active canonical timezone."""
    return _local_metadata(_canonical_tzif(zone_name)[1])


@lru_cache(maxsize=128)
def _local_metadata(zone: Any) -> tuple[tuple[Entry, ...], tuple[Entry, ...], int | None]:
    local = zone._trans_local[0]  # noqa: SLF001 -- parsed timezone metadata.
    infos = zone._ttinfos  # noqa: SLF001 -- parsed timezone metadata.
    tail = zone._tz_after  # noqa: SLF001 -- parsed POSIX rule or fixed tail.
    before = zone._tti_before  # noqa: SLF001 -- parsed timezone metadata.
    initial = before if before is not None else (infos[0] if infos else tail)
    recurring = hasattr(tail, "transitions")
    entries: list[Entry] = [] if recurring and not local else [(_MIN_WALL_SECONDS, *_info(initial))]
    entries.extend((int(boundary), *_info(info)) for boundary, info in zip(local, infos))
    if recurring:
        return tuple(entries), _cycle(tail), int(local[-1]) if local else None
    return tuple(entries), ((0, *_info(tail)),), int(local[-1]) if local else None


def _lookup(
    value: str, entries: tuple[tuple[int, int, str | int], ...], encoder: OpaqueEncoder
) -> str:
    def literal(label: str | int) -> str:
        return _literal(label) if isinstance(label, str) else str(label)

    if len(entries) == 1:
        return f"tuple({entries[0][1]}, {literal(entries[0][2])})"
    variable = encoder.variable()
    boundaries = "[" + ",".join(str(entry[0]) for entry in entries) + "]"
    values = (
        "[" + ",".join(f"tuple({offset},{literal(label)})" for _, offset, label in entries) + "]"
    )
    boundaries = encoder.constant(boundaries)
    values = encoder.constant(values)
    index = f"arrayLastIndex({variable} -> {value} >= {variable}, {boundaries})"
    return f"arrayElement({values}, {index})"


def native_json_timezone_descriptor(
    utc_micros_sql: str,
    zone_name: str,
    *,
    offset_sql: str,
    encoder: OpaqueEncoder,
) -> str:
    """Return exactly encode_value(datetime)'s named/fixed descriptor JSON."""
    from .native_json_timezone import (  # noqa: PLC0415 -- companion codec metadata.
        pytz_transition_metadata,
    )

    historical, recurring, cutoff = _local_metadata(_descriptor_zone(zone_name, encoder))
    wall = f"({utc_micros_sql} + toInt128({offset_sql}) * 1000000)"
    wall_seconds = (
        f"(intDiv({wall}, 1000000) - if({wall} < 0 AND modulo({wall}, 1000000) != 0, 1, 0))"
    )
    base = days_from_civil(_CYCLE_YEAR, 1, 1) * 86400
    cycle = (
        f"modulo(modulo({wall_seconds} - {base}, {_CYCLE_SECONDS}) "
        f"+ {_CYCLE_SECONDS}, {_CYCLE_SECONDS})"
    )
    future = _lookup(cycle, recurring, encoder)
    canonical = future
    if cutoff is not None:
        old = _lookup(wall_seconds, historical, encoder)
        canonical = f"if({wall_seconds} > {cutoff}, {future}, {old})"
    source = tuple(
        (int(instant), int(offset), str(label))
        for instant, offset, label in pytz_transition_metadata(zone_name)
    )
    pytz_info = _lookup(utc_micros_sql, source, encoder)
    named = _literal(json.dumps(["named", zone_name], ensure_ascii=False, separators=(",", ":")))

    def compare(bound: str) -> str:
        canonical_info, source_info = f"tupleElement({bound}, 1)", f"tupleElement({bound}, 2)"
        label = f"tupleElement({source_info}, 2)"
        same = f"{canonical_info} = {source_info}"
        days = (
            f"(intDiv({offset_sql}, 86400) - if({offset_sql} < 0 "
            f"AND modulo({offset_sql}, 86400) != 0, 1, 0))"
        )
        seconds = f"({offset_sql} - {days} * 86400)"
        fixed = encoder.tag(
            "fixed", f"toString({days})", f"toString({seconds})", "'0'", encoder.quote(label)
        )
        return f"if({same}, {named}, {fixed})"

    return encoder.bind(f"tuple({canonical}, {pytz_info})", compare)


def _utc_cycle(tail: Any) -> tuple[UtcEntry, ...]:
    base = days_from_civil(_CYCLE_YEAR, 1, 1) * 86400
    boundaries = {base}
    for year in range(_CYCLE_YEAR - 1, _CYCLE_YEAR + _CYCLE_YEARS + 1):
        start, end = tail.transitions(year)
        start -= int(tail.std.utcoff.total_seconds())
        end -= int(tail.dst.utcoff.total_seconds())
        fold_end = end + tail.dst_diff if tail.dst_diff > 0 else start - tail.dst_diff
        boundaries.update((start, end, fold_end, days_from_civil(year, 1, 1) * 86400))
    entries: list[UtcEntry] = []
    previous: tuple[int, int] | None = None
    for boundary in sorted(boundaries):
        if not base <= boundary < base + _CYCLE_SECONDS:
            continue
        year = civil_from_days(int(boundary) // 86400)[0]
        info, fold = tail.get_trans_info_fromutc(boundary, year)
        current = (int(info.utcoff.total_seconds()), int(fold))
        if current != previous:
            entries.append((int(boundary - base), *current))
            previous = current
    return tuple(entries)


def canonical_utc_metadata(
    zone_name: str,
) -> tuple[tuple[UtcEntry, ...], tuple[UtcEntry, ...], int | None]:
    """UTC offset/fold declarations matching canonical ZoneInfo.fromutc."""
    return _utc_metadata(_canonical_tzif(zone_name)[1])


@lru_cache(maxsize=128)
def _utc_metadata(zone: Any) -> tuple[tuple[UtcEntry, ...], tuple[UtcEntry, ...], int | None]:
    transitions = zone._trans_utc  # noqa: SLF001 -- parsed TZif declaration.
    infos = zone._ttinfos  # noqa: SLF001 -- parsed TZif declaration.
    tail = zone._tz_after  # noqa: SLF001 -- parsed POSIX rule or fixed declaration.
    before = zone._tti_before  # noqa: SLF001 -- parsed TZif declaration.
    recurring = hasattr(tail, "transitions")
    if not transitions:
        future = _utc_cycle(tail) if recurring else ((0, _info(tail)[0], 0),)
        return (), future, None
    boundaries = {_MIN_WALL_SECONDS, *transitions}
    previous = before
    for instant, info in zip(transitions, infos):
        shift = _info(previous)[0] - _info(info)[0]
        if shift > 0:
            boundaries.add(instant + shift)
        previous = info

    def reference(instant: int) -> tuple[int, int]:
        if instant < transitions[0]:
            return _info(before)[0], 0
        if recurring and instant > transitions[-1]:
            info, fold = tail.get_trans_info_fromutc(instant, civil_from_days(instant // 86400)[0])
            return _info(info)[0], int(fold)
        index = bisect_right(transitions, instant)
        info = infos[index - 1]
        old = infos[index - 2] if index > 1 else before
        shift = _info(old)[0] - _info(info)[0]
        return _info(info)[0], int(shift > instant - transitions[index - 1])

    historical = tuple(
        (int(boundary), *reference(int(boundary))) for boundary in sorted(boundaries)
    )
    if recurring:
        return historical, _utc_cycle(tail), int(transitions[-1])
    return historical, ((0, _info(tail)[0], 0),), int(max(boundaries))


def native_json_system_timezone(
    utc_micros_sql: str, zone_name: str, *, encoder: OpaqueEncoder
) -> str:
    """Return (offset,fold) for a rounded system-local naive native datetime."""
    historical, recurring, cutoff = _utc_metadata(_descriptor_zone(zone_name, encoder))
    seconds = (
        f"(intDiv({utc_micros_sql}, 1000000) - if({utc_micros_sql} < 0 "
        f"AND modulo({utc_micros_sql}, 1000000) != 0, 1, 0))"
    )
    base = days_from_civil(_CYCLE_YEAR, 1, 1) * 86400
    cycle = (
        f"modulo(modulo({seconds} - {base}, {_CYCLE_SECONDS}) + {_CYCLE_SECONDS}, {_CYCLE_SECONDS})"
    )
    future = _lookup(cycle, recurring, encoder)
    if cutoff is None:
        return future
    old = _lookup(seconds, historical, encoder)
    return f"if({seconds} > {cutoff}, {future}, {old})"
