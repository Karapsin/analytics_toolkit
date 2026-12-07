"""Release regressions for JSON metadata provenance and duplicate-read prevention."""

from __future__ import annotations

import importlib

from analytics_toolkit.sql.backends.ch import native_json_metadata as metadata

from tests.sql.backends.ch.native_json_metadata import Adapter, Connection


def test_absent_optional_http_dynamic_codec_does_not_claim_shared_dates(monkeypatch):
    original = importlib.import_module

    def load(name, *args):
        if name == "clickhouse_connect.datatypes.dynamic":
            raise ImportError(name)
        return original(name, *args)

    monkeypatch.setattr(importlib, "import_module", load)
    assert metadata.shared_json_date_supported() is False
    assert metadata.typed_json_paths("String") == {}


def test_logical_aggregate_json_retains_declared_paths_without_querying():
    native = "SimpleAggregateFunction(anyLast, JSON(day Date))"
    assert metadata.declared_json_paths({"payload": native}) == {("payload",): {"day": "DATE"}}


def test_logical_aggregate_variant_discovers_only_selected_typed_json():
    native = "SimpleAggregateFunction(anyLast, Variant(Int64, JSON(day Date)))"
    connection = Connection([("day", "Date"), ("unused", "None")])
    path = ("payload", "variant", "JSON(day Date)")
    result = metadata.collect_json_types(
        Adapter(), connection, "owned_stage", {"payload": native}, paths=(path,)
    )
    assert result == {path: {"day": ("DATE",)}}
    assert len(connection.queries) == 1
    assert "variantElement" in connection.queries[0]
    assert "owned_stage" in connection.queries[0]
    assert not connection.results
    metadata.require_stable_json_carriers(
        {
            "driver": "http",
            "json_paths": result,
            "json_declared_types": {path: {"day": "DATE"}},
        }
    )


def test_repeated_metadata_path_does_not_query_twice(monkeypatch):
    original = metadata._children

    def duplicated(expression, native, path):
        children = original(expression, native, path)
        return children + children

    monkeypatch.setattr(metadata, "_children", duplicated)
    connection = Connection([])
    result = metadata.collect_json_types(
        Adapter(), connection, "owned_stage", {"payload": "Array(JSON)"}
    )
    assert result == {("payload", "array"): {}}
    assert len(connection.queries) == 1
