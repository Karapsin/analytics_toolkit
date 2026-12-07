"""Execute temporal copy/admission SQL at units, timezone and calendar boundaries."""

from __future__ import annotations

import datetime as dt
from types import SimpleNamespace

import pytest
from analytics_toolkit.sql.backends.native_copy_temporal import temporal_condition, timestamp_copy
from analytics_toolkit.sql.backends.type_resolution import integer_domain, parse_native_type
from analytics_toolkit.sql.core.exact_values import ExactTemporal
from sqlglot import exp
from zoneinfo import ZoneInfo

from tests.sql._support.ch_native_casts import native_cast
from tests.sql.backends.ch._support.native_text_engine import NativeTextEngine
from tests.sql.backends.gp.native_text_encoding import NativeTextEngine as GpExpressionEngine


class TemporalAdmissionEngine(NativeTextEngine):
    def evaluate(self, node, environment):
        if isinstance(node, exp.TimeToStr):
            return self.function(
                "formatdatetime",
                [
                    self.evaluate(node.this, environment),
                    self.evaluate(node.args["format"], environment),
                    self.evaluate(node.args["zone"], environment),
                ],
            )
        if isinstance(node, exp.Cast):
            value = self.evaluate(node.this, environment)
            native = node.to.sql(dialect="clickhouse")
            if integer_domain(native, backend="ch") is not None:
                return native_cast(value, native)
            if isinstance(value, ExactTemporal):
                scale = int(parse_native_type(native).base.arguments[0])
                return ExactTemporal(value.ticks_floor(scale), scale, value.timezone)
        return super().evaluate(node, environment)

    def function(self, name, values):
        units = {
            "todatetime": 0,
            "fromunixtimestamp64milli": 3,
            "fromunixtimestamp64micro": 6,
            "fromunixtimestamp64nano": 9,
        }
        if name in units:
            return ExactTemporal(values[0], units[name], "UTC")
        if name == "todatetime64":
            day, scale, zone = values
            local = dt.datetime.combine(day, dt.time(), ZoneInfo(zone))
            delta = local.astimezone(dt.timezone.utc) - dt.datetime(
                1970, 1, 1, tzinfo=dt.timezone.utc
            )
            return ExactTemporal((delta.days * 86400 + delta.seconds) * 10**scale, scale, zone)
        if name == "formatdatetime":
            value, pattern, zone = values
            return (
                value.calendar_datetime()
                .astimezone(ZoneInfo(zone))
                .strftime(pattern.replace("%i", "%M"))
            )
        if name == "addseconds":
            value, seconds = values
            return ExactTemporal(
                value.ticks + seconds * 10**value.scale, value.scale, value.timezone
            )
        if name == "timezoneoffset":
            return int(values[0].calendar_datetime().utcoffset().total_seconds())
        return super().function(name, values)


def adapter(backend):
    return SimpleNamespace(backend=backend)


@pytest.mark.parametrize(
    ("native", "ticks"),
    [
        ("DateTime", 123),
        ("DateTime64(3)", -1),
        ("DateTime64(5)", 12345),
        ("DateTime64(8)", 12345678),
    ],
)
def test_integer_temporal_copy_preserves_the_declared_tick_unit(native, ticks):
    expression = timestamp_copy(adapter("ch"), "payload", "Int64", native)
    result = TemporalAdmissionEngine(ticks).run(expression)
    scale = int(parse_native_type(native).base.arguments[0]) if "(" in native else 0
    assert result.ticks_floor(scale) == ticks
    proof = temporal_condition(adapter("ch"), "payload", "Int64", native, expression)
    assert TemporalAdmissionEngine(ticks).run(proof) is True


def test_datetime_integer_wrap_is_rejected_by_the_original_value_proof():
    expression = timestamp_copy(adapter("ch"), "payload", "Int64", "DateTime")
    proof = temporal_condition(adapter("ch"), "payload", "Int64", "DateTime", expression)
    assert TemporalAdmissionEngine(-1).run(proof) is False
    assert TemporalAdmissionEngine(2**32).run(proof) is False


@pytest.mark.parametrize("source", ["DateTime", "DateTime64(3)"])
def test_timestamp_widening_keeps_original_instant_and_accepts_native_range(source):
    value = ExactTemporal(123, 0 if source == "DateTime" else 3, "UTC")
    expression = timestamp_copy(adapter("ch"), "payload", source, "DateTime64(6)")
    result = TemporalAdmissionEngine(value).run(f"CAST({expression} AS DateTime64(6))")
    assert result.ticks_floor(6) == value.ticks_floor(6)
    proof = temporal_condition(adapter("ch"), "payload", source, "DateTime64(6)", expression)
    assert TemporalAdmissionEngine(value).run(proof) is True


@pytest.mark.parametrize(
    ("day", "zone", "native", "accepted"),
    [
        (dt.date(2024, 1, 2), "UTC", "DateTime64(3, 'UTC')", True),
        (dt.date(2011, 12, 30), "Pacific/Apia", "DateTime64(3, 'Pacific/Apia')", False),
        (dt.date(2020, 11, 1), "America/Havana", "DateTime64(3, 'America/Havana')", False),
        (dt.date(2024, 1, 2), "UTC", "DateTime", True),
        (dt.date(2299, 12, 31), "UTC", "DateTime", False),
        (dt.date(2299, 12, 31), "UTC", "DateTime64(9, 'UTC')", False),
    ],
)
def test_date_midnight_admission_checks_gaps_folds_and_storage_bounds(day, zone, native, accepted):
    expression = timestamp_copy(adapter("ch"), "payload", "Date32", native)
    assert expression is None
    proof = temporal_condition(adapter("ch"), "payload", "Date32", native, "payload")
    assert TemporalAdmissionEngine(day).run(proof) is accepted


def test_unsupported_float_timestamp_input_is_not_admitted_by_a_native_cast():
    assert timestamp_copy(adapter("ch"), "payload", "Float64", "DateTime64(6)") is None
    proof = temporal_condition(adapter("ch"), "payload", "Float64", "DateTime64(6)", "payload")
    assert TemporalAdmissionEngine(1.5).run(proof) is False


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("infinity", "9999-12-31 23:59:59.999999"),
        ("-infinity", "0001-01-01 00:00:00"),
        ("2024-01-02 03:04:05.123", "2024-01-02 03:04:05.123"),
    ],
)
def test_gp_widening_preserves_finite_values_and_existing_infinity_mapping(value, expected):
    expression = timestamp_copy(adapter("gp"), '"payload"', "TIMESTAMP(3)", "TIMESTAMP(6)")
    engine = GpExpressionEngine(value)
    try:
        assert engine._execute(expression) == expected
    finally:
        engine.close()
