"""Owned conversion buffers and preparation proof survive real load projections."""

from __future__ import annotations

from types import SimpleNamespace

import pandas as pd
import pytest
from analytics_toolkit import sql
from analytics_toolkit.sql.backends import get_backend_adapter
from analytics_toolkit.sql.core import exact_values
from analytics_toolkit.sql.core.owned_frames import freeze_dataframe_values
from analytics_toolkit.sql.core.prepared_frames import prepared_frame_scope
from analytics_toolkit.sql.core.type_resolution import ResolvedColumn
from analytics_toolkit.sql.dml.load import client_validation as load_client_validation
from analytics_toolkit.sql.dml.load.dataframe_views import ordered_column_view
from analytics_toolkit.sql.dml.load.json_values import prepare_json_dataframe
from analytics_toolkit.sql.dml.load.models import LoadOptions, LoadState
from analytics_toolkit.sql.dml.load.native_assignment import validated_local_profiles
from analytics_toolkit.sql.dml.load.profile_stream import profile_converted_dataframe
from analytics_toolkit.sql.dml.load.type_validation import convert_dataframe_schema

from tests.sql._support import trino_clock_engine
from tests.sql._support.load_table import load_df_module
from tests.sql._support.trino_time_values import native_time_target


def test_requested_conversion_is_retained_for_profiling_projection_and_publication(monkeypatch):
    calls = []
    original = ResolvedColumn.convert

    def convert(self, value):
        if self.target_type == "BIGINT":
            calls.append(value)
        return original(self, value)

    monkeypatch.setattr(ResolvedColumn, "convert", convert)
    with prepared_frame_scope():
        frame = freeze_dataframe_values(pd.DataFrame({"id": ["1", "2"], "other": [4, 5]}))
        requested = {"id": "BIGINT", "other": "BIGINT"}
        validated_local_profiles(frame, requested, "gp", retain_conversion=True)
        initial = len(calls)
        profiles = profile_converted_dataframe(frame, requested, requested, "gp")
        projected = ordered_column_view(frame, ["id"])
        converted, _ = convert_dataframe_schema(projected, {"id": "BIGINT"}, "gp")
        assert len(calls) == initial
        assert converted.id.tolist() == [1, 2]
        assert profiles["id"].count == 2


def test_existing_time_profile_prepares_requested_strings_for_physical_nested_clocks():
    frame = pd.DataFrame({"clock": ["12:30:45.123456"]})
    profiles = profile_converted_dataframe(
        frame, {"clock": "VARCHAR"}, {"clock": "TIME(6)"}, "trino"
    )
    assert profiles["clock"].count == 1
    assert "time" in profiles["clock"].families
    nested = pd.DataFrame({"clock": [["12:30:45.123456"]]})
    assert (
        profile_converted_dataframe(
            nested, {"clock": "ARRAY(VARCHAR)"}, {"clock": "ARRAY(TIME(6))"}, "trino"
        )["clock"].count
        == 1
    )


def test_prepared_payload_proof_covers_omitted_defaults_and_mixed_local_projection(monkeypatch):
    adapter = get_backend_adapter("gp")
    calls = []
    original = adapter.prepare_dataframe_payload

    def prepare(frame, schema):
        calls.append(tuple(frame.columns))
        return original(frame, schema)

    monkeypatch.setattr(adapter, "prepare_dataframe_payload", prepare)
    with prepared_frame_scope():
        frame = pd.DataFrame({"payload": [{"a": 1}], "network": ["192.0.2.1/24"]})
        schema = {"payload": "JSONB", "network": "CIDR", "omitted": "TEXT"}
        prepared = prepare_json_dataframe(frame, schema, "gp")
        owned = freeze_dataframe_values(prepared, opaque_columns=["network"])
        validated_local_profiles(owned, schema, "gp")
        known = ordered_column_view(owned, ["payload"])
        assert prepare_json_dataframe(known, {"payload": "JSONB"}, "gp") is known
        assert len(calls) == 1


def test_actual_upsert_preparation_reuses_already_ordered_frame(monkeypatch):
    class PreparationStopError(Exception):
        pass

    frame = pd.DataFrame({"id": [1], "value": [2]})
    adapter = SimpleNamespace(
        get_writable_table_column_types=lambda *a, **k: {"id": "BIGINT", "value": "BIGINT"}
    )
    monkeypatch.setattr(load_df_module, "get_backend_adapter", lambda _: adapter)

    def prepared(values, *args):
        assert values is frame
        raise PreparationStopError

    monkeypatch.setattr(load_df_module, "prepare_json_dataframe", prepared)
    with pytest.raises(PreparationStopError):
        load_df_module._prepare_load_target(
            options=LoadOptions("gp", "gp", "public.target", write_mode="upsert"),
            state=LoadState(True, True),
            connection=object(),
            df=frame,
        )


def test_public_append_profiles_requested_varchar_against_existing_time(monkeypatch):
    conversions = []
    original_convert = ResolvedColumn.convert

    def convert(self, value):
        if self.target_type == "VARCHAR":
            conversions.append(value)
        return original_convert(self, value)

    monkeypatch.setattr(ResolvedColumn, "convert", convert)
    original_cast = trino_clock_engine._cast

    def cast(value, native, timezone):
        return value if native == "VARCHAR" else original_cast(value, native, timezone)

    monkeypatch.setattr(trino_clock_engine, "_cast", cast)
    database = native_time_target(monkeypatch, "TIME(6)")
    frame = pd.DataFrame({"payload": ["12:30:45.123456"]})
    assert (
        sql.load_df(
            "trino",
            "iceberg.sandbox.target",
            frame,
            write_mode="append",
            table_schema={"payload": "VARCHAR"},
            retry_cnt=1,
            timeout_increment=0,
        )
        == 1
    )
    assert database.rows[-1].isoformat() == "12:30:45.123456"
    assert frame.payload.tolist() == ["12:30:45.123456"]
    assert conversions == ["12:30:45.123456"]


def test_client_snapshot_fills_final_buffers_and_still_owns_nested_values(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("Client certification must not rebuild nested full-column lists")

    monkeypatch.setattr(exact_values, "dataframe_from_columns", forbidden)
    certificate = SimpleNamespace(
        require_complete=lambda count: None,
        validation_basis="test",
        driver="native",
        certified_input_count=1,
    )
    monkeypatch.setattr(
        load_client_validation, "validate_client_write_capabilities", lambda *a, **k: certificate
    )
    options = LoadOptions("ch", "ch", "db.target", table_schema={"value": "Array(Int64)"})
    state = LoadState(False, False)
    original = [1, 2]
    frame = pd.DataFrame({"value": [original]})
    load_client_validation.prepare_load_client_values(
        options,
        state,
        object(),
        frame,
        (
            lambda *args: (frame, [{"destination_type": "Array(Int64)"}]),
            lambda *args: {"value": "Array(Int64)"},
        ),
    )
    original.append(3)
    assert state.client_validated_dataframe.iloc[0, 0] == [1, 2]


def test_client_certification_reuses_already_owned_converted_buffers(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("Already owned converted columns must not be cloned again")

    certificate = SimpleNamespace(
        require_complete=lambda count: None,
        validation_basis="test",
        driver="native",
        certified_input_count=1,
    )
    monkeypatch.setattr(
        load_client_validation, "validate_client_write_capabilities", lambda *a, **k: certificate
    )
    options = LoadOptions("ch", "ch", "db.target", table_schema={"value": "Int64"})
    state = LoadState(False, False)
    with prepared_frame_scope():
        owned = freeze_dataframe_values(pd.DataFrame({"value": [7]}))
        converted, metadata = convert_dataframe_schema(owned, options.table_schema, "ch")
        monkeypatch.setattr(load_client_validation, "freeze_dataframe_values", forbidden)
        load_client_validation.prepare_load_client_values(
            options,
            state,
            object(),
            owned,
            (lambda *args: (converted, metadata), lambda *args: options.table_schema),
        )
        assert state.client_validated_dataframe is converted
