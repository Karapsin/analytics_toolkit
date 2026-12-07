"""NativeV2 parser policy is scoped to owned normalization and its count probes."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from analytics_toolkit.sql.backends import native_copy_validation
from analytics_toolkit.sql.backends.native_copy_replay import append_native_replay_settings
from analytics_toolkit.sql.backends.native_copy_validation import (
    native_copy_query,
    validate_native_copy,
)
from sqlglot import exp, parse_one

_EXPECTED = {
    "input_format_json_infer_incomplete_types_as_strings": "1",
    "schema_inference_make_columns_nullable": "1",
    "input_format_try_infer_dates": "0",
    "input_format_try_infer_datetimes": "0",
    "input_format_json_try_infer_numbers_from_strings": "0",
    "input_format_try_infer_integers": "1",
    "json_type_escape_dots_in_keys": "0",
}
_REPLAY = {"native_decoded_replay": True, "json_writer_serializer": "native_v2"}


def _settings(tree):
    return {setting.this.name: setting.expression.this for setting in tree.args["settings"]}


def test_owned_replay_settings_are_exact_idempotent_and_keep_nested_and_other_settings():
    query = (
        "SELECT doc FROM (SELECT doc FROM owned_raw_snapshot "
        "SETTINGS input_format_try_infer_dates=1) AS nested "
        "SETTINGS max_threads=3,input_format_try_infer_dates=1"
    )
    adapter = SimpleNamespace(backend="ch")
    normalized = append_native_replay_settings(adapter, query, _REPLAY)
    tree = parse_one(normalized, read="clickhouse")
    assert _settings(tree) == {"max_threads": "3", **_EXPECTED}
    assert [setting.this.name for setting in tree.args["settings"]][-len(_EXPECTED) :] == list(
        _EXPECTED
    )
    nested = next(tree.find_all(exp.Subquery)).this
    assert _settings(nested) == {"input_format_try_infer_dates": "1"}
    assert append_native_replay_settings(adapter, normalized, _REPLAY) == normalized


@pytest.mark.parametrize(
    ("backend", "context"),
    [
        ("ch", None),
        ("ch", {"native_decoded_replay": False, "json_writer_serializer": "native_v2"}),
        ("ch", {"native_decoded_replay": True, "json_writer_serializer": "orjson"}),
        ("gp", _REPLAY),
        ("trino", _REPLAY),
    ],
)
def test_raw_and_other_writer_lanes_return_the_original_query_verbatim(backend, context):
    query = "select original_source /* retain source spelling */;\n"
    assert append_native_replay_settings(SimpleNamespace(backend=backend), query, context) == query


def test_normalization_and_count_queries_receive_policy_after_original_source_evaluation(
    monkeypatch,
):
    source_query = "SELECT CAST('[]' AS JSON) AS doc SETTINGS input_format_try_infer_dates=1"
    source_executions = [source_query]
    counts = []
    adapter = SimpleNamespace(
        backend="ch",
        quote_identifier=lambda name: f'"{name}"',
        count_source_rows=lambda connection, query, **kwargs: counts.append(query) or 0,
    )
    monkeypatch.setattr(
        native_copy_validation, "native_copy_condition", lambda *args, **kwargs: '"doc" IS NOT NULL'
    )
    monkeypatch.setattr(
        native_copy_validation, "native_copy_expression", lambda *args, **kwargs: '"doc"'
    )
    validate_native_copy(
        adapter, object(), "owned_raw_snapshot", {"doc": "JSON"}, {"doc": "JSON"}, context=_REPLAY
    )
    normalized = native_copy_query(
        adapter, "owned_raw_snapshot", {"doc": "JSON"}, {"doc": "JSON"}, context=_REPLAY
    )
    assert len(counts) == 1
    for query in [counts[0], normalized]:
        tree = parse_one(query, read="clickhouse")
        assert _settings(tree) == _EXPECTED
        assert {table.name for table in tree.find_all(exp.Table)} == {"owned_raw_snapshot"}
    assert source_executions == [
        "SELECT CAST('[]' AS JSON) AS doc SETTINGS input_format_try_infer_dates=1"
    ]
    assert "input_format_json_infer_incomplete_types_as_strings" not in source_executions[0]
