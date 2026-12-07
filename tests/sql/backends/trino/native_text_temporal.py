"""Interpret emitted temporal SQL and compare with actual exact-reader carriers."""

from __future__ import annotations

import datetime as dt
import json
import re
from dataclasses import dataclass, replace
from decimal import Decimal

import pytest
from analytics_toolkit.sql.backends.calendar_ticks import civil_from_days, days_from_civil
from analytics_toolkit.sql.backends.trino.native_text_encoding import native_text_expression
from analytics_toolkit.sql.backends.trino.native_text_temporal import (
    encoded_value_expression,
    top_text_expression,
    validation_condition,
)
from analytics_toolkit.sql.backends.type_resolution import ResolvedColumn
from analytics_toolkit.sql.core.exact_values import encode_value, typed_text
from sqlglot import exp, parse_one
from zoneinfo import ZoneInfo

from tests.sql.backends.trino.native_text_encoding import TrinoExpressionEngine, _source
from tests.sql.integration.core.native_text_trino_temporal import (
    _CLOCK_CASES,
    _INTERVAL_CASES,
    _TIMESTAMP_CASES,
)


@dataclass(frozen=True)
class NativeTimestamp:
    """Native instant plus precision/zone; deliberately has no carrier selection."""

    seconds: int
    digits: str
    zone: str | None

    @classmethod
    def from_wire(cls, wire):
        date, clock, *zones = wire.split(" ")
        year, month, day = map(int, re.fullmatch(r"([+-]?\d+)-(\d+)-(\d+)", date).groups())
        hour, minute, second = clock.split(":")
        second, _, digits = second.partition(".")
        seconds = (
            days_from_civil(year, month, day) * 86400
            + int(hour) * 3600
            + int(minute) * 60
            + int(second)
        )
        zone = zones[0] if zones else None
        if zone:
            if zone.startswith(("+", "-")):
                offset = (int(zone[1:3]) * 3600 + int(zone[4:6]) * 60) * (
                    -1 if zone[0] == "-" else 1
                )
            else:
                offset = int(
                    dt.datetime(
                        year if 1 <= year <= 9999 else 2000,
                        month,
                        day,
                        int(hour),
                        int(minute),
                        int(second),
                        tzinfo=ZoneInfo(zone),
                    )
                    .utcoffset()
                    .total_seconds()
                )
            seconds -= offset
        return cls(seconds, digits, zone)

    def offset(self):
        if not self.zone:
            return 0
        if self.zone.startswith(("+", "-")):
            return (int(self.zone[1:3]) * 3600 + int(self.zone[4:6]) * 60) * (
                -1 if self.zone[0] == "-" else 1
            )
        try:
            instant = dt.datetime(1970, 1, 1, tzinfo=dt.timezone.utc) + dt.timedelta(
                seconds=self.seconds
            )
            return int(instant.astimezone(ZoneInfo(self.zone)).utcoffset().total_seconds())
        except (ValueError, OverflowError):
            return 0

    def wall(self):
        days, second = divmod(self.seconds + self.offset(), 86400)
        year, month, day = civil_from_days(days)
        hour, second = divmod(second, 3600)
        minute, second = divmod(second, 60)
        return year, month, day, hour, minute, second

    def wire(self):
        year, month, day, hour, minute, second = self.wall()
        date = f"{year:04d}-{month:02d}-{day:02d}"
        clock = f"{hour:02d}:{minute:02d}:{second:02d}"
        return (
            date
            + " "
            + clock
            + ("." + self.digits if self.digits else "")
            + (" " + self.zone if self.zone else "")
        )


class TemporalExpressionEngine(TrinoExpressionEngine):
    """Extend the common SQL AST interpreter with native temporal builtins."""

    def evaluate(self, node, variables):  # noqa: C901, PLR0911, PLR0912 -- explicit temporal SQL AST instruction dispatch.
        def evaluate(item):
            return self.evaluate(item, variables)

        if isinstance(node, exp.Cast):
            value = evaluate(node.this)
            if value is None:
                return None
            native = node.args["to"].sql(dialect="trino").upper()
            if native.startswith("TIMESTAMP"):
                if isinstance(value, str):
                    return NativeTimestamp.from_wire(value)
                return (
                    value
                    if "WITH TIME ZONE" in native
                    else replace(value, seconds=value.seconds + value.offset(), zone=None)
                )
            if native.startswith("DECIMAL"):
                return Decimal(value)
            if native == "BIGINT":
                return int(value)
            if native == "VARCHAR" and isinstance(value, NativeTimestamp):
                return value.wire()
        if isinstance(node, exp.DateDiff):
            assert node.args["unit"].name.lower() == "second"
            return evaluate(node.this).seconds - evaluate(node.expression).seconds
        if isinstance(node, exp.DateAdd):
            value, count = evaluate(node.this), int(evaluate(node.expression))
            multiplier = 3600 if node.args["unit"].name.lower() == "hour" else 1
            return replace(value, seconds=value.seconds + count * multiplier)
        if isinstance(node, exp.TimestampTrunc):
            value = evaluate(node.this)
            return replace(value, digits="0" * len(value.digits))
        if isinstance(node, exp.Year):
            return evaluate(node.this).wall()[0]
        if isinstance(node, exp.Struct):
            return tuple(evaluate(item) for item in node.expressions)
        if isinstance(node, exp.Bracket):
            return evaluate(node.this)[evaluate(node.expressions[0]) - node.args.get("offset", 0)]
        if isinstance(node, exp.Between):
            return evaluate(node.args["low"]) <= evaluate(node.this) <= evaluate(node.args["high"])
        if isinstance(node, exp.In):
            return evaluate(node.this) in [evaluate(item) for item in node.expressions]
        if isinstance(node, exp.Not):
            return not evaluate(node.this)
        if isinstance(node, exp.Neg):
            return -evaluate(node.this)
        operators = {
            exp.GT: lambda a, b: a > b,
            exp.NEQ: lambda a, b: a != b,
            exp.Add: lambda a, b: a + b,
            exp.Mul: lambda a, b: a * b,
            exp.Div: lambda a, b: int(a / b),
            exp.Mod: lambda a, b: a % b if a >= 0 else -((-a) % b),
        }
        if type(node) in operators:
            return operators[type(node)](evaluate(node.this), evaluate(node.expression))
        if isinstance(node, exp.Abs):
            return abs(evaluate(node.this))
        if isinstance(node, exp.Length):
            return len(evaluate(node.this))
        if isinstance(node, exp.Greatest):
            return max(evaluate(node.this), *(evaluate(item) for item in node.expressions))
        if isinstance(node, exp.Pad):
            value, size, fill = (
                evaluate(node.this),
                evaluate(node.expression),
                evaluate(node.args["fill_pattern"]),
            )
            return (value.rjust(size, fill) if node.args["is_left"] else value.ljust(size, fill))[
                :size
            ]
        if isinstance(node, exp.Coalesce):
            return next(
                (
                    value
                    for item in [node.this, *node.expressions]
                    if (value := evaluate(item)) is not None
                ),
                None,
            )
        if isinstance(node, exp.RegexpExtract):
            match = re.search(evaluate(node.expression), evaluate(node.this))
            return match.group(evaluate(node.args["group"])) if match else None
        if isinstance(node, exp.RegexpLike):
            return re.search(evaluate(node.expression), evaluate(node.this)) is not None
        if isinstance(node, exp.SplitPart):
            return evaluate(node.this).split(evaluate(node.args["delimiter"]))[
                evaluate(node.args["part_index"]) - 1
            ]
        if isinstance(node, exp.Substring):
            value, start = evaluate(node.this), evaluate(node.args["start"]) - 1
            length = node.args.get("length")
            return value[start:] if length is None else value[start : start + evaluate(length)]
        if isinstance(node, exp.Anonymous):
            # Let the parent interpret lambda arguments in their own SQL scope;
            # they cannot be evaluated eagerly as scalar temporal arguments.
            if node.name.lower() not in {
                "to_milliseconds",
                "mod",
                "at_timezone",
                "timezone",
                "element_at",
            }:
                return super().evaluate(node, variables)
            values = [evaluate(item) for item in node.expressions]
            if node.name.lower() == "to_milliseconds":
                return values[0]
            if node.name.lower() == "mod":
                return values[0] % values[1] if values[0] >= 0 else -((-values[0]) % values[1])
            if node.name.lower() == "at_timezone":
                return replace(values[0], zone=values[1])
            if node.name.lower() == "timezone":
                return values[0].zone
            if node.name.lower() == "element_at":
                return (
                    values[0][values[1] - 1]
                    if isinstance(values[0], list)
                    else values[0][values[1]]
                )
        return super().evaluate(node, variables)


def _run(expression, value):
    return TemporalExpressionEngine().evaluate(parse_one(expression, read="trino"), {"v": value})


@pytest.mark.parametrize(("native", "wire"), _TIMESTAMP_CASES + _CLOCK_CASES)
def test_native_temporal_sql_matches_exact_protocol_carrier_selection(native, wire):
    value = NativeTimestamp.from_wire(wire) if native.startswith("TIMESTAMP") else wire
    expected_carrier = _source(native, wire)
    actual = _run(encoded_value_expression("v", native), value)
    assert actual == json.dumps(
        encode_value(expected_carrier), ensure_ascii=False, separators=(",", ":")
    )
    assert _run(validation_condition("v", native), value) is True
    top = top_text_expression("v", native)
    if top is not None:
        mapping = ResolvedColumn(
            target_type="VARCHAR",
            target_backend="trino",
            source_type=native,
            source_backend="trino",
        )
        assert _run(top, value) == mapping.convert(expected_carrier)


@pytest.mark.parametrize(
    "native",
    ["TIMESTAMP", "TIMESTAMP(0)", "TIMESTAMP(9) WITH TIME ZONE", "TIME", "TIME(12) WITH TIME ZONE"],
)
def test_native_temporal_nulls(native):
    assert _run(encoded_value_expression("v", native), None) == '["null"]'
    assert _run(validation_condition("v", native), None) is True
    top = top_text_expression("v", native)
    if top is not None:
        assert _run(top, None) is None


@pytest.mark.parametrize("native", ["BIGINT", "TIMESTAMP(13)", "TIME(13)"])
def test_unsupported_temporal_type_is_not_encoded(native):
    assert encoded_value_expression("v", native) is None
    assert top_text_expression("v", native) is None
    assert validation_condition("v", native) is None


@pytest.mark.parametrize(
    "inner", ["TIMESTAMP(9)", "TIMESTAMP(12) WITH TIME ZONE", "INTERVAL DAY TO SECOND"]
)
def test_nested_temporal_ranges_avoid_trino_lambda_between_rewrite(inner):
    expression = native_text_expression("v", f"ARRAY({inner})")
    assert expression is not None
    tree = parse_one(expression, read="trino")
    assert tree.find(exp.Lambda) is not None
    assert tree.find(exp.Between) is None
    assert tree.find(exp.GTE) is not None
    assert tree.find(exp.LTE) is not None


@pytest.mark.parametrize(
    "wire", ["2024-11-03 01:30:00 America/New_York", "10000-01-02 01:30:00 America/New_York"]
)
def test_unsupported_source_timezone_wall_is_rejected_before_serialization(wire):
    native = "TIMESTAMP(0) WITH TIME ZONE"
    value = NativeTimestamp.from_wire(wire)
    assert _run(validation_condition("v", native), value) is False
    with pytest.raises(ValueError, match="unsupported-native-temporal"):
        _run(encoded_value_expression("v", native), value)
    with pytest.raises(ValueError, match="unsupported-native-temporal"):
        _run(top_text_expression("v", native), value)


@pytest.mark.parametrize(("native", "wire"), _INTERVAL_CASES)
def test_native_interval_sql_matches_actual_source_timedelta_carrier(native, wire):
    expected = _source(native, wire)
    milliseconds = (expected.days * 86400 + expected.seconds) * 1000 + expected.microseconds // 1000
    assert _run(validation_condition("v", native), milliseconds) is True
    assert _run(encoded_value_expression("v", native), milliseconds) == json.dumps(
        encode_value(expected), separators=(",", ":")
    )
    assert top_text_expression("v", native) is None


@pytest.mark.parametrize("milliseconds", [1000000000 * 86400000, -999999999 * 86400000 - 1])
def test_source_interval_overflow_is_rejected_before_serialization(milliseconds):
    native = "INTERVAL DAY TO SECOND"
    assert _run(validation_condition("v", native), milliseconds) is False
    with pytest.raises(ValueError, match="unsupported-native-temporal"):
        _run(encoded_value_expression("v", native), milliseconds)


def test_year_month_source_carrier_already_rejects_exact_serialization():
    value = _source("INTERVAL YEAR TO MONTH", "1-2")
    with pytest.raises(TypeError, match="relativedelta"):
        typed_text(value, source_backend="trino", source_type="INTERVAL YEAR TO MONTH")
    assert encoded_value_expression("v", "INTERVAL YEAR TO MONTH") is None


@pytest.mark.parametrize(
    ("native", "raw"),
    [
        (
            "ARRAY(TIMESTAMP(9))",
            ["2001-02-03 04:05:06.123456789", "1500-02-03 04:05:06.123456789", None],
        ),
        (
            "ARRAY(TIME(12) WITH TIME ZONE)",
            ["12:30:45.123456000000 +03:00", "12:30:45.123456789012 -03:00", None],
        ),
        ("ARRAY(INTERVAL DAY TO SECOND)", ["-0 00:00:00.001", None]),
    ],
)
def test_temporal_tags_are_preserved_inside_native_container_text(native, raw):
    child = native[len("ARRAY(") : -1]
    values = [
        NativeTimestamp.from_wire(item)
        if item is not None and child.startswith("TIMESTAMP")
        else item
        for item in raw
    ]
    if child.startswith("INTERVAL"):
        values = [-1, None]
    assert _run(native_text_expression("v", native), values) == typed_text(
        _source(native, raw), source_backend="trino", source_type=native
    )
