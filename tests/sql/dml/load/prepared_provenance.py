"""Private preparation proof avoids repeated special-column materialization."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pandas as pd
from analytics_toolkit.sql.backends import get_backend_adapter
from analytics_toolkit.sql.backends.trino.time_values import prepare_dataframe_payload
from analytics_toolkit.sql.core.owned_frames import freeze_dataframe_values
from analytics_toolkit.sql.core.prepared_frames import prepared_frame_scope
from analytics_toolkit.sql.dml.load.json_values import prepare_json_dataframe
from psycopg2.extras import Json


def test_exact_owned_payload_reuses_preparation_without_repeating_user_serialization(monkeypatch):
    serializer_calls = []

    def dumps(value):
        serializer_calls.append(value)
        return json.dumps(value)

    frame = pd.DataFrame({"payload": [Json({"x": 1}, dumps=dumps)]})
    adapter = get_backend_adapter("gp")
    prepare = adapter.prepare_dataframe_payload
    preparations = []

    def tracked(values, schema):
        preparations.append(id(values))
        return prepare(values, schema)

    monkeypatch.setattr(adapter, "prepare_dataframe_payload", tracked)
    with prepared_frame_scope():
        prepared = prepare_json_dataframe(frame, {"payload": "JSONB"}, "gp")
        owned = freeze_dataframe_values(prepared)
        assert prepare_json_dataframe(owned, {"payload": "JSONB"}, "gp") is owned
        assert len(preparations) == 1
        assert serializer_calls == [{"x": 1}]
        # Scope-local proof cannot leak into a nested independent operation.
        with prepared_frame_scope():
            assert prepare_json_dataframe(owned, {"payload": "JSONB"}, "gp") is not owned
        assert len(preparations) == 2
        assert serializer_calls == [{"x": 1}]
    assert prepare_json_dataframe(owned, {"payload": "JSONB"}, "gp") is not owned
    assert len(preparations) == 3


def test_caller_dataframe_attributes_cannot_claim_preparation():
    frame = pd.DataFrame({"payload": [{"x": 1}]})
    frame.attrs["sql_prepared_frames"] = True
    with prepared_frame_scope():
        assert prepare_json_dataframe(frame, {"payload": "JSONB"}, "gp") is not frame


def test_nonclock_inference_does_not_collect_the_remaining_column():
    def values():
        yield None
        yield 1
        message = "Time-family inference must short-circuit without collecting the column"
        raise AssertionError(message)

    class Columns:
        def __getitem__(self, _key):
            return values()

    frame = SimpleNamespace(columns=["value"], iloc=Columns())
    assert prepare_dataframe_payload(None, frame, None) is None
