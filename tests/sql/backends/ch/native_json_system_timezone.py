"""Native JSON's stock system-local datetime branch retains offset and fold."""

from __future__ import annotations

import datetime as dt
import struct
import time

import pytest
from analytics_toolkit.sql.backends.calendar_ticks import days_from_civil
from analytics_toolkit.sql.backends.ch.native_codec import read_column
from analytics_toolkit.sql.backends.ch.native_text_encoding import native_text_expression
from analytics_toolkit.sql.backends.type_resolution import resolve_profile
from analytics_toolkit.sql.backends.value_profiles import ColumnProfile
from analytics_toolkit.sql.core.exact_values import ExactTemporal
from analytics_toolkit.sql.core.temporal_zones import canonical_named_zone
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
    # POSIX exercises the actual process-local C datetime implementation. On
    # Windows, which has no tzset, inject its selected-zone clock boundary while
    # still executing the real SDK factory and Native JSON datatype readers.
    if not hasattr(time, "tzset"):

        class SelectedDatetime(dt.datetime):
            @classmethod
            def fromtimestamp(cls, timestamp, tz=None):
                if tz is None:
                    return dt.datetime.fromtimestamp(
                        timestamp, canonical_named_zone("Europe/Berlin")
                    ).replace(tzinfo=None)
                return dt.datetime.fromtimestamp(timestamp, tz)

        monkeypatch.setattr(datetimecolumn, "datetime", SelectedDatetime)
        yield
        return
    try:
        with monkeypatch.context() as patch:
            patch.setenv("TZ", "Europe/Berlin")
            time.tzset()
            yield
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
    del selected_system_timezone
    ticks = (days_from_civil(*date) * 86400 + seconds) * 10**9 + adjustment
    context = native_context()
    context.settings = {**context.settings, "use_client_time_zone": client_timezone}
    context.server_info.get_timezone = lambda: "UTC" if client_timezone else "Europe/Berlin"
    monkeypatch.setattr(datetimecolumn, "get_localzone_name_compat", lambda: "Europe/Berlin")
    member = "DateTime64(9)"
    wire = _native_json_wire(
        ("z", 0), ("marker", 0), dynamic_type=member, dynamic_payload=struct.pack("<q", ticks)
    )
    carrier = read_column(context, "JSON", 1, NativeJSONBuffer(wire))[0]
    assert carrier["z"].tzinfo is None
    assert carrier["z"].isoformat() == wall
    assert carrier["z"].fold == fold
    profile = ColumnProfile(native_type="JSON", source_backend="ch")
    profile.add(carrier)
    mapping = resolve_profile(
        profile, "ch", source_type="JSON", source_backend="ch", authoritative_type="String"
    )
    encoder_context = {
        "driver": "native",
        "native_json_naive_timezone": "Europe/Berlin",
        "native_json_naive_timezone_mode": "system",
        "json_paths": {("payload",): {"z": (member,), "marker": ("Int64",)}},
    }
    expression = native_text_expression("payload", "JSON", context=encoder_context)
    assert expression is not None
    stored = {
        "z": StoredVariant(member, ExactTemporal(ticks, 9, "Europe/Berlin")),
        "marker": StoredVariant("Int64", 0),
    }
    assert NativeJsonTemporalEngine(stored).run(expression) == mapping.convert(
        dict(sorted(carrier.items()))
    )
