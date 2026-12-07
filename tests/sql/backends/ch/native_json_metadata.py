"""JSON discovery reads path/type declarations and never source payloads."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from analytics_toolkit.sql.backends.ch.native_json_metadata import (
    collect_json_types,
    contains_json,
    json_inventory_sql,
    pending_json_columns,
    require_stable_json_carriers,
)
from analytics_toolkit.sql.connection.errors import InvalidSqlInputError
from sqlglot import exp, parse_one


class Adapter:
    backend = "ch"

    @staticmethod
    def quote_identifier(value):
        return "`" + value.replace("`", "``") + "`"


class Connection:
    def __init__(self, *results):
        self.results = list(results)
        self.queries = []

    def query(self, query, **kwargs):
        self.queries.append(query)
        return SimpleNamespace(result_rows=self.results.pop(0))


@pytest.mark.parametrize(
    ("native", "expected"),
    [
        ("JSON", True),
        ("Object('json')", True),
        ("Array(JSON)", True),
        ("Nullable(String)", False),
        ("Variant(Int64, JSON)", True),
        ("Map(String, Tuple(item JSON))", True),
        ("Point", False),
    ],
)
def test_json_presence_follows_declared_type_structure(native, expected):
    assert contains_json(native) is expected


def test_pending_json_columns_only_defer_text_targets_in_clickhouse():
    sources = {"yes": "Array(JSON)", "ordinary": "String", "native": "JSON"}
    targets = {"yes": "String", "ordinary": "String", "native": "JSON"}
    assert pending_json_columns(Adapter(), sources, targets, {}) == {"yes"}
    adapter = Adapter()
    adapter.backend = "trino"
    assert pending_json_columns(adapter, sources, targets, {}) == set()


def test_collector_discovers_nested_dynamic_metadata_without_reading_values():
    connection = Connection(
        [(b"z", b"Int64"), ("nested", "Array(Dynamic)"), ("z", "Int64")],
        [("Int64",), ("None",)],
    )
    dynamic = {}
    result = collect_json_types(
        Adapter(), connection, "owned_stage", {"payload": "JSON"}, dynamic_types=dynamic
    )
    assert result == {("payload",): {"nested": ("Array(Dynamic)",), "z": ("Int64",)}}
    assert dynamic == {
        ("payload", "json", "nested", "dynamic", "Array(Dynamic)", "array"): ("Int64",)
    }
    assert len(connection.queries) == 2
    assert "JSONAllPathsWithTypes" in connection.queries[0]
    assert "dynamicType" in connection.queries[1]
    assert "CAST(getSubcolumn(" in connection.queries[1]
    assert "AS Dynamic)" in connection.queries[1]
    assert not connection.results


def test_json_nested_in_dynamic_and_containers_is_discovered_recursively():
    connection = Connection([("JSON",)], [("nested", "Array(JSON)")], [("value", "String")])
    dynamic = {}
    result = collect_json_types(
        Adapter(), connection, "owned_stage", {"payload": "Dynamic"}, dynamic_types=dynamic
    )
    root = ("payload", "dynamic", "JSON")
    child = (*root, "json", "nested", "dynamic", "Array(JSON)", "array")
    assert result == {root: {"nested": ("Array(JSON)",)}, child: {"value": ("String",)}}
    assert dynamic == {("payload",): ("JSON",)}
    assert not connection.results


def test_cached_dynamic_members_and_empty_json_are_valid_metadata():
    connection = Connection([])
    dynamic = {("payload",): ("JSON",)}
    assert collect_json_types(
        Adapter(), connection, "owned_stage", {"payload": "Dynamic"}, dynamic_types=dynamic
    ) == {("payload", "dynamic", "JSON"): {}}
    assert len(connection.queries) == 1


@pytest.mark.parametrize(
    ("native", "rows"), [("JSON", [("path",)]), ("JSON", [("path", 7)]), ("Dynamic", [(7,)])]
)
def test_invalid_inventory_is_rejected_before_compilation(native, rows):
    with pytest.raises(InvalidSqlInputError, match="metadata"):
        collect_json_types(Adapter(), Connection(rows), "owned_stage", {"payload": native})


def test_nested_array_join_layers_are_separate_native_subqueries():
    query = json_inventory_sql("owned_stage", "arrayJoin(arrayJoin(`native_json_item_0`))")
    tree = parse_one(query, read="clickhouse")
    for node in tree.find_all(exp.Explode):
        assert not list(node.this.find_all(exp.Explode))
    assert "native_json_item_1" in query
    assert "arrayZip" in query
    assert "mapEntries" not in query


def test_all_static_container_paths_preserve_provenance():
    native = "Tuple(a Nullable(JSON), b Map(JSON, LowCardinality(JSON)))"
    connection = Connection([], [], [])
    result = collect_json_types(Adapter(), connection, "owned_stage", {"payload": native})
    assert result == {
        ("payload", "tuple", 1): {},
        ("payload", "tuple", 2, "mapkey"): {},
        ("payload", "tuple", 2, "mapvalue"): {},
    }


@pytest.mark.parametrize("member", ["Date", "Array(Int64)", "Map(String, Int64)"])
def test_http_rich_json_members_require_explicit_sql_even_in_nested_objects(member):
    context = {"driver": "http", "json_paths": {("payload",): {"a.b": (member,)}}}
    with pytest.raises(InvalidSqlInputError, match="explicit SQL conversion"):
        require_stable_json_carriers(context)


def test_native_rich_json_and_http_plain_json_keep_stable_carriers():
    require_stable_json_carriers(
        {
            "driver": "native",
            "json_paths": {("payload",): {"a.b": ("Date", "Tuple(Int64, String)")}},
        }
    )
    require_stable_json_carriers(
        {
            "driver": "http",
            "json_paths": {("payload",): {"a.b": ("Int64", "Float64", "String", "Bool")}},
        }
    )
