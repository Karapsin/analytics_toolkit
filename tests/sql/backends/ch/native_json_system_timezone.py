"""Native JSON's stock system-local datetime branch retains offset and fold."""

from __future__ import annotations

import datetime as dt
import struct
import time

import pytest
from analytics_toolkit.sql.backends.calendar_ticks import days_from_civil
from analytics_toolkit.sql.backends.ch.native_codec import read_column
from analytics_toolkit.sql.backends.ch.native_text_encoding import native_text_expression
from analytics_toolkit.sql.backends.ch.native_text_timestamps import native_json_timestamp_domain
from analytics_toolkit.sql.backends.type_resolution import resolve_profile
from analytics_toolkit.sql.backends.value_profiles import ColumnProfile
from analytics_toolkit.sql.core.exact_values import ExactTemporal
from clickhouse_driver.columns import datetimecolumn

from tests.sql.backends.ch._support.exact_transport import native_context
from tests.sql.backends.ch.native_json_temporal_source import NativeJsonTemporalEngine
from tests.sql.backends.ch.native_text_opaque import (
    NativeJSONBuffer,
    StoredVariant,
    _native_json_wire,
)


@pytest.fixture
def selected_system_timezone(monkeypatch):
    # POSIX can select Berlin through libc. Windows must retain its actual
    # host clock; replacing the SDK datetime would bypass its CRT range/rules.
    if not hasattr(time, "tzset"):
        yield datetimecolumn.get_localzone_name_compat()
        return
    try:
        with monkeypatch.context() as patch:
            patch.setenv("TZ", "Europe/Berlin")
            time.tzset()
            yield "Europe/Berlin"
    finally:
        # The context restores the previous environment before restoring libc.
        time.tzset()


@pytest.mark.parametrize("client_timezone", [False, True])
@pytest.mark.parametrize(
    ("date", "seconds", "adjustment", "wall", "fold"),
    [
        ((2024, 3, 31), 3600, -1, "2024-03-31T03:00:00", 0),
        ((2024, 10, 27), 5400, 0, "2024-10-27T02:30:00", 1),
        ((1900, 1, 1), 0, 0, "1900-01-01T01:00:00", 0),
        ((2040, 7, 1), 43200, 0, "2040-07-01T14:00:00", 0),
    ],
)
def test_native_json_system_local_factory_matches_actual_old_source_carrier(  # noqa: PLR0913 -- source clock, factory mode and wire fixture parameters.
    date, seconds, adjustment, wall, fold, client_timezone, selected_system_timezone, monkeypatch
):
    selected_zone = selected_system_timezone
    ticks = (days_from_civil(*date) * 86400 + seconds) * 10**9 + adjustment
    context = native_context()
    context.settings = {**context.settings, "use_client_time_zone": client_timezone}
    context.server_info.get_timezone = lambda: "UTC" if client_timezone else selected_zone
    monkeypatch.setattr(datetimecolumn, "get_localzone_name_compat", lambda: selected_zone)
    member = "DateTime64(9)"
    wire = _native_json_wire(
        ("z", 0), ("marker", 0), dynamic_type=member, dynamic_payload=struct.pack("<q", ticks)
    )
    minimum, maximum = native_json_timestamp_domain(system=True)
    encoder_context = {
        "driver": "native",
        "native_json_naive_timezone": selected_zone,
        "native_json_naive_timezone_mode": "system",
        "native_json_timestamp_min_seconds": minimum,
        "native_json_timestamp_max_seconds": maximum,
        "json_paths": {("payload",): {"z": (member,), "marker": ("Int64",)}},
    }
    stored = {
        "z": StoredVariant(member, ExactTemporal(ticks, 9, selected_zone)),
        "marker": StoredVariant("Int64", 0),
    }
    if not hasattr(time, "tzset"):
        try:
            expected = dt.datetime.fromtimestamp(ticks / float(10**9))  # noqa: DTZ006 -- actual naive SDK/CRT oracle.
        except (OverflowError, OSError, ValueError):
            with pytest.raises((OverflowError, OSError, ValueError)):
                read_column(context, "JSON", 1, NativeJSONBuffer(wire))
            expression = native_text_expression("payload", "JSON", context=encoder_context)
            assert expression is not None
            with pytest.raises(ValueError, match="host decoder range"):
                NativeJsonTemporalEngine(stored).run(expression)
            return
        wall, fold = expected.isoformat(), expected.fold
    carrier = read_column(context, "JSON", 1, NativeJSONBuffer(wire))[0]
    assert carrier["z"].tzinfo is None
    assert carrier["z"].isoformat() == wall
    assert carrier["z"].fold == fold
    profile = ColumnProfile(native_type="JSON", source_backend="ch")
    profile.add(carrier)
    mapping = resolve_profile(
        profile, "ch", source_type="JSON", source_backend="ch", authoritative_type="String"
    )
    expression = native_text_expression("payload", "JSON", context=encoder_context)
    assert expression is not None
    assert NativeJsonTemporalEngine(stored).run(expression) == mapping.convert(
        dict(sorted(carrier.items()))
    )
