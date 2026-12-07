"""Release regressions for timestamp key identity and stock HTTP provider selection."""

from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
from analytics_toolkit.sql.backends.ch import native_http_timezone as http
from analytics_toolkit.sql.backends.ch.native_text_encoding import _Encoder
from analytics_toolkit.sql.backends.ch.native_text_timestamps import (
    _dynamic_provider,
    native_json_key_timestamp,
)
from analytics_toolkit.sql.core.exact_values import ExactTemporal
from analytics_toolkit.sql.core.temporal_zones import canonical_named_zone

from tests.sql.backends.ch.native_json_temporal_source import NativeJsonTemporalEngine


@pytest.mark.parametrize("missing_module", [True, False])
def test_old_http_sdk_without_zone_resolver_keeps_pytz_semantics(monkeypatch, missing_module):
    def load(name):
        assert name == "clickhouse_connect.driver.tzutil"
        if missing_module:
            raise ModuleNotFoundError(name, name=name)
        return SimpleNamespace()

    monkeypatch.setattr(http, "import_module", load)
    zone = http.resolve_http_timezone("Europe/Berlin")
    assert zone.zone == "Europe/Berlin"
    assert http.timezone_provider(zone) == {"kind": "pytz"}
    assert http.timezone_provider(None) == {"kind": "naive"}


def test_http_resolver_does_not_hide_a_missing_transitive_dependency(monkeypatch):
    original = ModuleNotFoundError("missing dependency", name="unrelated_dependency")

    def load(_name):
        raise original

    monkeypatch.setattr(http, "import_module", load)
    with pytest.raises(ModuleNotFoundError) as caught:
        http.resolve_http_timezone("UTC")
    assert caught.value is original


def test_per_column_timezone_provider_precedes_schema_and_default():
    encoder = _Encoder(
        {
            "dynamic_column_timezones": {"payload": "Europe/Berlin"},
            "dynamic_column_timezone_providers": {"payload": {"kind": "pytz"}},
            "dynamic_schema_timezone_provider": {"kind": "zoneinfo"},
            "dynamic_default_timezone_provider": {"kind": "fixed", "seconds": 0},
        }
    )
    encoder.paths["value"] = ("payload", "array")
    assert _dynamic_provider("value", "DateTime('UTC')", "Europe/Berlin", encoder) == {
        "kind": "pytz"
    }


@pytest.mark.parametrize("native", ["DateTime('UTC')", "DateTime64(9, 'UTC')"])
def test_aware_native_json_key_identity_uses_rounded_source_instant(native):
    scale = 9 if "64" in native else 0
    ticks = 1729992600123456789 if scale else 1729992600
    rounded = round((ticks / float(10**scale) % 1) * 1_000_000)
    expected = (ticks // 10**scale) * 1_000_000 + rounded
    encoder = _Encoder({"driver": "native"})
    expression = native_json_key_timestamp("payload", native, encoder)
    actual = NativeJsonTemporalEngine(ExactTemporal(ticks, scale, "UTC")).run(
        encoder.finish(expression)
    )
    assert actual == f"datetime-aware:{expected}"


@pytest.mark.parametrize("mode", ["system", "pytz"])
def test_naive_native_json_key_identity_retains_wall_clock(mode):
    seconds = 1729992600
    encoder = _Encoder(
        {
            "driver": "native",
            "native_json_naive_timezone": "Europe/Berlin",
            "native_json_naive_timezone_mode": mode,
        }
    )
    expression = native_json_key_timestamp("payload", "DateTime", encoder)
    actual = NativeJsonTemporalEngine(ExactTemporal(seconds, 0, "UTC")).run(
        encoder.finish(expression)
    )
    wall = datetime.fromtimestamp(seconds, canonical_named_zone("Europe/Berlin"))
    wall_as_utc = wall.replace(tzinfo=timezone.utc)
    expected = (
        int((wall_as_utc - datetime(1970, 1, 1, tzinfo=timezone.utc)).total_seconds()) * 10**6
    )
    assert actual == f"datetime-naive:{expected}"


def test_unknown_naive_native_json_timezone_is_not_certified():
    encoder = _Encoder({"driver": "native"})
    assert native_json_key_timestamp("payload", "DateTime64(6)", encoder) is None
