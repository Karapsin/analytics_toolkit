"""Keep legacy decoded replay distinct from newly required native checkpoints."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from analytics_toolkit.sql.backends.ch import policy_ctas
from analytics_toolkit.sql.backends.models import SourceColumn
from analytics_toolkit.sql.core import type_resolution
from analytics_toolkit.sql.dml import query_input
from analytics_toolkit.sql.dml import query_native_checkpoint as checkpoint


@pytest.mark.parametrize("entrypoint", ["generic", "policy_ctas"])
@pytest.mark.parametrize("overlap", [False, True])
def test_metadata_fit_json_route_follows_old_overlap_not_request_default(
    monkeypatch, entrypoint, overlap
):
    context = {"driver": "http", "registered_formats": {"int64": "string"}}
    prepared = SimpleNamespace(
        options=SimpleNamespace(to_db_backend="ch", to_db_key="ch", input_resolution={}),
        schema={"payload": "JSON"},
        state=SimpleNamespace(),
        frozen=False,
    )
    ref = {"connection": object()}
    observed = []
    monkeypatch.setattr(query_input, "bind_native_text_context", lambda *a, **kw: context)
    monkeypatch.setattr(type_resolution, "requires_adaptive_resolution", lambda *a: False)
    monkeypatch.setattr(query_input, "freeze_destination_timezone", lambda *a: None)
    monkeypatch.setattr(query_input, "prepare_native_checkpoint", lambda *a: observed.append(a))

    def prepare(request, *_args):
        # CH policy CTAS's historical default is True, but the old implementation
        # masked this with `and not native_sql_copy` before deciding to profile.
        assert request.source_values_in_python is (entrypoint == "policy_ctas")
        query_input._prepare_native_query_input(
            prepared, request, [SourceColumn("payload", "JSON")], ref, ref
        )
        return prepared

    query = "SELECT payload FROM db.events" if overlap else "SELECT payload FROM db.source"
    if entrypoint == "generic":
        monkeypatch.setattr(query_input, "prepare_query_input", prepare)
        options = SimpleNamespace(
            insert_data=True,
            drop_target_if_exists=overlap,
            source_sql=query,
            target_table="db.events",
            source_backend="ch",
            source_key="ch",
            target_key="ch",
            target_backend="ch",
            table_schema={"payload": "JSON"},
            query_label=None,
            setup_sqls=(),
            input_resolution={},
        )
        actual = query_input.prepare_generic_query_input(options, ref, [])
    else:
        monkeypatch.setattr(policy_ctas, "prepare_query_input", prepare)
        monkeypatch.setattr(
            policy_ctas,
            "inspect_existing_layout",
            lambda *a, **kw: SimpleNamespace(logical_table="db.events"),
        )
        monkeypatch.setattr(policy_ctas, "query_overlaps_layout", lambda *a: overlap)
        options = {
            "target_key": "ch",
            "target_table": "db.events",
            "drop_target_if_exists": overlap,
            "table_schema": {"payload": "JSON"},
            "query_label": None,
            "input_resolution": {},
        }
        actual = policy_ctas._prepare_population(
            ref, SimpleNamespace(distributed_on_cluster=None), options, query, exists=overlap
        )
    assert actual is prepared
    assert prepared.options.input_resolution["native_decoded_replay"] is overlap
    assert prepared.frozen is overlap
    assert observed == ([(prepared, ref)] if overlap else [])


def test_new_script_checkpoint_does_not_turn_raw_lane_into_decoded_replay(monkeypatch):
    prepared = SimpleNamespace(
        options=SimpleNamespace(to_db_backend="ch", to_db_key="ch", input_resolution={}),
        schema={"payload": "JSON"},
        state=SimpleNamespace(),
        frozen=False,
    )
    request = query_input.QueryInputRequest(
        "ch",
        "ch",
        "db.events",
        "SELECT payload FROM db.source",
        force_freeze=True,
        legacy_force_freeze=False,
    )
    monkeypatch.setattr(
        query_input, "bind_native_text_context", lambda *a, **kw: {"driver": "http"}
    )
    monkeypatch.setattr(type_resolution, "requires_adaptive_resolution", lambda *a: False)
    monkeypatch.setattr(query_input, "freeze_destination_timezone", lambda *a: None)
    checkpoints = []
    monkeypatch.setattr(query_input, "prepare_native_checkpoint", lambda *a: checkpoints.append(a))
    ref = {"connection": object()}
    query_input._prepare_native_query_input(
        prepared, request, [SourceColumn("payload", "JSON")], ref, ref
    )
    assert prepared.frozen
    assert not prepared.options.input_resolution["native_decoded_replay"]
    assert prepared.options.input_resolution["native_json_columns"] == set()
    assert checkpoints == [(prepared, ref)]


def test_same_type_json_replay_requires_a_normalized_typed_stage():
    prepared = SimpleNamespace(
        options=SimpleNamespace(
            input_resolution={
                "native_decoded_replay": True,
                "native_json_replay_columns": {"payload"},
            }
        ),
        schema={"payload": "JSON"},
    )
    assert checkpoint._needs_text_projection(SimpleNamespace(), {"payload": "JSON"}, prepared)
    prepared.options.input_resolution["native_decoded_replay"] = False
    assert not checkpoint._needs_text_projection(SimpleNamespace(), {"payload": "JSON"}, prepared)
