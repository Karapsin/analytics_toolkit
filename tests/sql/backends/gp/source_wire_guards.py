"""Exact GP source wire formats reject malformed or lossy representations."""

import datetime as dt
from types import SimpleNamespace

import pytest
from analytics_toolkit.sql.backends.gp import source_arrays as arrays
from analytics_toolkit.sql.backends.gp import source_codecs as codecs
from analytics_toolkit.sql.backends.gp import source_temporals as temporals
from analytics_toolkit.sql.backends.native_scalars import ExactArray, ExactInterval


@pytest.mark.parametrize(
    "text",
    [
        '{"unfinished}',
        '{"escape\\',
        "{,}",
        "{{1},{2,3}}",
        '{"1"x}',
        "[bad]={1}",
        "[1:1]",
        "[1:2]={1}",
        "{1} trailing",
        "{{{{{{{1}}}}}}}",
        "[1:1]" * 7 + "={1}",
        "[2147483648:2147483648]={1}",
    ],
)
def test_malformed_array_text_never_becomes_certified_source_input(text):
    with pytest.raises(arrays.SourceArrayError, match="exact native source array"):
        arrays.decode_array_text(text, str)


def test_array_roundtrip_preserves_nondefault_bounds_nulls_and_binary_tokens():
    value = ExactArray((None, b"\0\xff", True, dt.date(2024, 2, 29)), (2, 2), (-1, 3))
    text = arrays.array_transport(value)
    assert text == '[-1:0][3:4]={{NULL,"\\\\x00ff"},{"t","2024-02-29"}}'
    decoded = arrays.decode_array_text(text, str)
    assert decoded.dimensions == (2, 2)
    assert decoded.lower_bounds == (-1, 3)
    assert decoded.values == (None, "\\x00ff", "t", "2024-02-29")
    assert arrays.array_transport(ExactArray((), (), ())) == "{}"
    assert arrays.map_array_values(decoded, lambda item: item).lower_bounds == (-1, 3)


def test_array_transport_retains_interval_calendar_components():
    value = ExactArray((ExactInterval(1, -30, 17),), (1,), (0,))
    text = arrays.array_transport(value)
    assert text == '[0:0]={"+1 mons -30 days +17 microseconds"}'
    assert (
        arrays.decode_array_text(
            '[0:0]={"1 mon -30 days +00:00:00.000017"}',
            lambda token: temporals.decode_interval_text(token, None),
        )
        == value
    )
    with pytest.raises(ValueError, match="storage domain"):
        arrays.interval_transport(ExactInterval(2**31, 0, 0))


@pytest.mark.parametrize("text", ["not-a-clock", "00:60:00", "00:00:60", "25:00:00", "-01:00:00"])
def test_source_time_rejects_non_native_clock_values(text):
    with pytest.raises(temporals.SourceTemporalError, match="exact native source temporal"):
        temporals.decode_time_text(text, None)


@pytest.mark.parametrize(
    "text",
    [
        "",
        "P",
        "PT",
        "Pgarbage",
        "@ broken 1 day",
        "1.5 years",
        "1.5 months",
        "1.5 days",
        "1 2",
        "1-2 3-4",
        "2147483648 days",
    ],
)
def test_source_interval_rejects_ambiguous_or_overflowing_components(text):
    with pytest.raises(temporals.SourceTemporalError, match="exact native source temporal"):
        temporals.decode_interval_text(text, None)


def test_source_nulls_stay_null_and_invalid_microsecond_tokens_are_rejected():
    assert temporals.decode_time_text(None, None) is None
    assert temporals.decode_interval_text(None, None) is None
    assert codecs._numeric_value(None, None) is None
    assert codecs._float_value(None, None) is None
    assert codecs._array_decoder(23)(None, None) is None
    with pytest.raises(temporals.SourceTemporalError):
        temporals._micros("1.")
    with pytest.raises(arrays.SourceArrayError, match="Boolean"):
        codecs._boolean_value("true")
    with pytest.raises(arrays.SourceArrayError, match="driver cursor"):
        codecs._decode_scalar(999999, "opaque", SimpleNamespace())
    with pytest.raises(arrays.SourceArrayError, match="exact native source array"):
        codecs._array_decoder(23)("{not-an-integer}", None)


def test_native_zero_and_year_month_intervals_keep_their_calendar_coordinates():
    assert temporals.decode_interval_text("@ 0", None) == ExactInterval(0, 0, 0)
    assert temporals.decode_interval_text("1-2", None) == ExactInterval(14, 0, 0)
