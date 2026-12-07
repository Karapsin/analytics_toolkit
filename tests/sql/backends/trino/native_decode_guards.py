"""Exact protocol and temporal boundaries reject malformed or ambiguous inputs."""

import datetime as dt

import pandas as pd
import pytest
from analytics_toolkit.sql.backends.trino.exact_reads import _RowMapper
from analytics_toolkit.sql.backends.trino.exact_temporal_reads import _epoch_ticks, decode_timestamp
from analytics_toolkit.sql.backends.trino.timestamp_bounds import (
    timestamp_coordinates,
    validate_timestamp_profile,
)
from analytics_toolkit.sql.backends.value_profiles import ColumnProfile


def scalar(raw_type):
    return {"rawType": raw_type, "arguments": []}


def mapped(signature, value):
    return _RowMapper([{"typeSignature": signature}]).map([[value]])


@pytest.mark.parametrize("value", [{"secret": "value"}, [1], 123, b"{}"])
def test_native_json_requires_protocol_document_text_without_leaking_values(value):
    with pytest.raises(ValueError, match="requires an encoded document string") as caught:
        mapped(scalar("json"), value)
    assert "secret" not in str(caught.value)


def test_distinct_wire_map_keys_cannot_collapse_after_integer_decoding():
    signature = {
        "rawType": "map",
        "arguments": [
            {"kind": "TYPE", "value": scalar("bigint")},
            {"kind": "TYPE", "value": scalar("varchar")},
        ],
    }
    original = {"1": "first", "01": "second"}
    with pytest.raises(ValueError, match="keys collide after native decoding"):
        mapped(signature, original)
    assert original == {"1": "first", "01": "second"}


def test_nonstring_structural_map_key_is_rejected_when_decoding_makes_it_unhashable():
    array = {"rawType": "array", "arguments": [{"kind": "TYPE", "value": scalar("bigint")}]}
    signature = {
        "rawType": "map",
        "arguments": [
            {"kind": "TYPE", "value": array},
            {"kind": "TYPE", "value": scalar("varchar")},
        ],
    }
    with pytest.raises(ValueError, match="lossless, hashable Python representation"):
        mapped(signature, {(1, 2): "value"})


@pytest.mark.parametrize("zone", ["America/New_York", "Europe/Berlin"])
def test_expanded_calendar_rejects_named_timezone_without_inventing_an_offset(zone):
    wire = f"10000-01-01 00:00:00.123456789012 {zone}"
    with pytest.raises(
        ValueError, match="expanded-year timestamps require UTC or a fixed offset"
    ) as caught:
        decode_timestamp(wire, 12, with_timezone=True)
    assert wire not in str(caught.value)


@pytest.mark.parametrize(
    "wall",
    [
        dt.datetime(1, 1, 1, tzinfo=dt.timezone(dt.timedelta(hours=14))),
        dt.datetime(9999, 12, 31, 23, 59, 59, tzinfo=dt.timezone(-dt.timedelta(hours=14))),
    ],
)
def test_epoch_projection_rejects_real_utc_calendar_overflow(wall):
    with pytest.raises(ValueError, match="outside the supported exact calendar"):
        _epoch_ticks(wall, "123456789", 9)


def test_resolved_destination_timezone_supplies_exact_context_coordinates():
    zone = "America/New_York"
    profile = ColumnProfile(
        native_type="TIMESTAMP(9) WITH TIME ZONE", source_backend="trino", destination_timezone=zone
    )
    profile.add(pd.Timestamp("2024-07-01 12:00:00"))
    epoch = dt.datetime(1970, 1, 1, tzinfo=dt.timezone.utc)
    instant = dt.datetime(2024, 7, 1, 16, 0, tzinfo=dt.timezone.utc)
    delta = instant - epoch
    expected = (delta.days * 86400 + delta.seconds) * 10**9
    assert timestamp_coordinates(profile, aware=True, destination_timezone=zone) == (
        expected,
        expected,
    )
    validate_timestamp_profile(profile, "TIMESTAMP(9) WITH TIME ZONE", destination_timezone=zone)


def test_unrelated_column_family_does_not_enter_timestamp_range_validation():
    profile = ColumnProfile(native_type="BIGINT", source_backend="trino")
    profile.add(2**63 - 1)
    assert validate_timestamp_profile(profile, "BIGINT") is None
