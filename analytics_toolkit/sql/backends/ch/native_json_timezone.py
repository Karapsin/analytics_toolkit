"""Compile the stock native SDK's pytz timezone metadata into SQL lookups.

The SDK rounds its floating timestamp to Python microseconds before pytz calls
bisect_right on the UTC transition table. Lookup those rounded microseconds,
including pytz's initial LMT and its final frozen transition-table offset.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import TYPE_CHECKING

from pytz import timezone as pytz_timezone

from analytics_toolkit.sql.connection.errors import InvalidSqlInputError

if TYPE_CHECKING:
    from collections.abc import Callable

_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)
_INT64_MIN = -(2**63)
_MICROSECONDS_PER_SECOND = 10**6
_SECONDS_PER_DAY = 86400


def _utc_microseconds(value: datetime) -> int:
    delta = value.replace(tzinfo=timezone.utc) - _EPOCH
    return (
        (delta.days * _SECONDS_PER_DAY + delta.seconds) * _MICROSECONDS_PER_SECOND
    ) + delta.microseconds


def pytz_transition_metadata(zone_name: str) -> tuple[tuple[int, int, str], ...]:
    """Return UTC-microsecond thresholds, offsets and exact SDK timezone labels.

    The first offset applies before the first real transition, and the last
    remains in force indefinitely, exactly as pytz.DstTzInfo.fromutc behaves.
    This reads installed timezone metadata only, never selected source values.
    """
    zone = pytz_timezone(zone_name)
    transitions = getattr(zone, "_utc_transition_times", None)
    information = getattr(zone, "_transition_info", None)
    if not transitions or not information:
        offset = zone.utcoffset(None)
        if offset is None:
            message = "Cannot resolve the native SDK timezone offset metadata."
            raise InvalidSqlInputError(message)
        seconds = offset.days * _SECONDS_PER_DAY + offset.seconds
        return ((_INT64_MIN, seconds, str(zone.tzname(None))),)
    first_offset, _dst, first_label = information[0]
    rows = [
        (_INT64_MIN, first_offset.days * _SECONDS_PER_DAY + first_offset.seconds, str(first_label))
    ]
    rows.extend(
        (
            _utc_microseconds(instant),
            offset.days * _SECONDS_PER_DAY + offset.seconds,
            str(label),
        )
        for instant, (offset, _dst, label) in zip(transitions[1:], information[1:])
    )
    return tuple(rows)


def native_json_timezone_offset(
    utc_microseconds_sql: str,
    zone_name: str,
    *,
    constant: Callable[[str], str] | None = None,
) -> str:
    """Return the stock pytz offset in seconds at an already-rounded UTC tick.

    arrayLast is available since ClickHouse 1.1, including the 25.8 baseline:
    https://clickhouse.com/docs/sql-reference/functions/array-functions#arraylast
    Source ticks and the literal transition table each occur only once in SQL.
    A constant callback can share only that metadata array across source fields.
    """
    changes: list[tuple[int, int]] = []
    for threshold, offset, _label in pytz_transition_metadata(zone_name):
        if not changes or offset != changes[-1][1]:
            changes.append((threshold, offset))
    if len(changes) == 1:
        return str(changes[0][1])
    literals = ", ".join(
        f"tuple(toInt64({threshold}), toInt32({offset}))" for threshold, offset in changes
    )
    table = f"[{literals}]"
    if constant is not None:
        table = constant(table)
    lookup = (
        "tupleElement(arrayLast(_atk_json_transition -> "
        "tupleElement(_atk_json_transition, 1) <= _atk_json_utc_microseconds, "
        f"{table}), 2)"
    )
    return (
        "arrayElement(arrayMap(_atk_json_utc_microseconds -> "
        f"{lookup}, [toInt64({utc_microseconds_sql})]), 1)"
    )
