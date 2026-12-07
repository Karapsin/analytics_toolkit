"""Native JSON temporal SQL follows the actual stock pytz source decoder."""

from __future__ import annotations

import struct

import pytest
from analytics_toolkit.sql.backends.calendar_ticks import days_from_civil
from analytics_toolkit.sql.backends.ch.native_codec import read_column
from analytics_toolkit.sql.backends.ch.native_text_encoding import native_text_expression
from analytics_toolkit.sql.backends.type_resolution import resolve_profile
from analytics_toolkit.sql.backends.value_profiles import ColumnProfile
from analytics_toolkit.sql.core.exact_values import ExactTemporal, encode_value

from tests.sql.backends.ch._support.exact_transport import native_context
from tests.sql.backends.ch.native_text_opaque import (
    NativeJSONBuffer,
    OpaqueExpressionEngine,
    StoredVariant,
    _native_json_wire,
)


class NativeJsonTemporalEngine(OpaqueExpressionEngine):
    def function(self, name, values):
        if name == "arraylast":
            callback, items = values
            return next(item for item in reversed(items) if callback(item))
        return super().function(name, values)


@pytest.mark.parametrize(
    ("date", "seconds", "nanoseconds", "wall", "descriptor_kind"),
    [
        ((2024, 3, 31), 3600, -1, "2024-03-31T03:00:00+02:00", "named"),
        ((2024, 10, 27), 5400, 0, "2024-10-27T02:30:00+01:00", "fixed"),
        ((1900, 1, 1), 0, 0, "1900-01-01T00:53:00+00:53", "fixed"),
        ((2040, 7, 1), 43200, 0, "2040-07-01T13:00:00+01:00", "fixed"),
    ],
)
def test_native_json_timezone_uses_rounded_instant_and_exact_installed_pytz_carrier(
    date, seconds, nanoseconds, wall, descriptor_kind
):
    ticks = (days_from_civil(*date) * 86400 + seconds) * 10**9 + nanoseconds
    member = "DateTime64(9, 'Europe/Berlin')"
    wire = _native_json_wire(
        ("z", 0),
        ("marker", 0),
        dynamic_type=member,
        dynamic_payload=struct.pack("<q", ticks),
    )
    carrier = read_column(native_context(), "JSON", 1, NativeJSONBuffer(wire))[0]
    assert carrier["z"].isoformat() == wall
    assert encode_value(carrier["z"])[2][0] == descriptor_kind
    profile = ColumnProfile(native_type="JSON", source_backend="ch")
    profile.add(carrier)
    mapping = resolve_profile(
        profile, "ch", source_type="JSON", source_backend="ch", authoritative_type="String"
    )
    context = {
        "driver": "native",
        "native_json_naive_timezone": None,
        "json_paths": {("payload",): {"z": (member,), "marker": ("Int64",)}},
    }
    expression = native_text_expression("payload", "JSON", context=context)
    assert expression is not None
    stored = {
        "z": StoredVariant(member, ExactTemporal(ticks, 9, "Europe/Berlin")),
        "marker": StoredVariant("Int64", 0),
    }
    assert NativeJsonTemporalEngine(stored).run(expression) == mapping.convert(
        dict(sorted(carrier.items()))
    )


@pytest.mark.parametrize("ticks", [-1001, 999999999, 981173106123456789])
def test_native_json_datetime64_preserves_stock_sdk_binary_rounding(ticks):
    member = "DateTime64(9)"
    wire = _native_json_wire(
        ("z", 0), ("marker", 0), dynamic_type=member, dynamic_payload=struct.pack("<q", ticks)
    )
    carrier = read_column(native_context(), "JSON", 1, NativeJSONBuffer(wire))[0]
    profile = ColumnProfile(native_type="JSON", source_backend="ch")
    profile.add(carrier)
    mapping = resolve_profile(
        profile, "ch", source_type="JSON", source_backend="ch", authoritative_type="String"
    )
    context = {
        "driver": "native",
        "native_json_naive_timezone": "UTC",
        "json_paths": {("payload",): {"z": (member,), "marker": ("Int64",)}},
    }
    expression = native_text_expression("payload", "JSON", context=context)
    stored = {
        "z": StoredVariant(member, ExactTemporal(ticks, 9, "UTC")),
        "marker": StoredVariant("Int64", 0),
    }
    assert OpaqueExpressionEngine(stored).run(expression) == mapping.convert(
        dict(sorted(carrier.items()))
    )
