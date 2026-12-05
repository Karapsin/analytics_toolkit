"""Preparation keeps read-only views and scans complete conversions without a temporary frame."""

from __future__ import annotations

from types import SimpleNamespace

import pandas as pd
import pytest
from analytics_toolkit.sql.dml.load.dataframe_views import ordered_column_view
from analytics_toolkit.sql.dml.load.models import LoadOptions, LoadState
from analytics_toolkit.sql.dml.load.native_assignment import prepare_load_profiles
from analytics_toolkit.sql.dml.load.owned_payload import prepare_owned_load_dataframe
from analytics_toolkit.sql.dml.load.profile_stream import profile_converted_dataframe
from analytics_toolkit.sql.dml.load.type_validation import (
    _validated_dataframe_profiles,
    convert_dataframe_schema,
)


def test_full_order_projection_reuses_readonly_frame_and_reordering_preserves_values():
    frame = pd.DataFrame({"b": [1, 2], "a": [3, 4]}, index=["y", "x"])
    assert ordered_column_view(frame, ["b", "a"]) is frame
    reordered = ordered_column_view(frame, ["a", "b"])
    assert reordered.columns.tolist() == ["a", "b"]
    assert reordered.index.tolist() == ["y", "x"]
    assert reordered.to_dict("list") == {"a": [3, 4], "b": [1, 2]}
    assert frame.columns.tolist() == ["b", "a"]


def test_existing_schema_profile_stream_never_calls_full_frame_converter():
    frame = pd.DataFrame({"value": pd.Series([1, 2, 3], dtype=object)})
    state = LoadState(True, True, target_column_types={"value": "BIGINT"})

    def forbidden(*args, **kwargs):
        pytest.fail("Profile-only validation must not construct a full converted dataframe")

    options = LoadOptions("trino", "trino", "sandbox.target", table_schema={"value": "BIGINT"})
    assert (
        prepare_load_profiles(
            options,
            state,
            SimpleNamespace(),
            frame,
            (_validated_dataframe_profiles, forbidden),
            converted_profile_validator=profile_converted_dataframe,
        )
        == ()
    )


@pytest.mark.parametrize("backend", ["gp", "trino"])
def test_streamed_profiles_reject_late_target_overflow_and_keep_allowed_timestamp_truncation(
    backend,
):
    frame = pd.DataFrame({"value": [1, 2, 40000]})
    with pytest.raises(ValueError, match="authoritative integer"):
        profile_converted_dataframe(frame, {"value": "BIGINT"}, {"value": "SMALLINT"}, backend)
    timestamp = pd.DataFrame({"stamp": [pd.Timestamp("2026-01-01 01:02:03.123456")]})
    precision = 6 if backend == "gp" else 3
    native = f"TIMESTAMP({precision})"
    profiles = profile_converted_dataframe(timestamp, {"stamp": native}, {"stamp": native}, backend)
    assert profiles["stamp"].count == 1
    assert profiles["stamp"].temporal_scale <= precision


def test_owned_inference_does_not_build_a_separate_converted_frame():
    frame = pd.DataFrame({"value": ["1", "2"]})
    calls = []

    def convert(value):
        calls.append(value)
        return int(value)

    options = LoadOptions(
        "gp",
        "gp",
        "public.target",
        destination_context={
            "inferred_column_conversions": [SimpleNamespace(convert=convert)],
            "inferred_schema": {"value": "BIGINT"},
            "inferred_type_metadata": [{"column": "value"}],
        },
    )
    state = LoadState(False, False)
    owned = prepare_owned_load_dataframe(options, state, frame)
    assert calls == ["1", "2"]
    assert owned["value"].tolist() == [1, 2]
    assert prepare_owned_load_dataframe(options, state, frame) is owned
    assert calls == ["1", "2"]
    assert frame["value"].tolist() == ["1", "2"]


def test_exported_frame_converter_retains_full_output_contract():
    frame = pd.DataFrame({"value": ["01", "02"]}, index=["b", "a"])
    converted, metadata = convert_dataframe_schema(frame, {"value": "BIGINT"}, "gp")
    assert isinstance(converted, pd.DataFrame)
    assert converted.index.tolist() == ["b", "a"]
    assert converted["value"].tolist() == [1, 2]
    assert metadata[0]["column"] == "value"
