"""Dynamic discovery returns schema names, never selected values."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from analytics_toolkit.sql.backends import get_backend_adapter
from analytics_toolkit.sql.backends.ch.native_dynamic_metadata import (
    collect_dynamic_types,
    dynamic_inventory_sql,
    pending_dynamic_columns,
)
from analytics_toolkit.sql.connection.errors import InvalidSqlInputError
from sqlglot import exp, parse_one


@pytest.mark.parametrize(
    ("backend", "context", "target", "expected"),
    [
        ("gp", {"driver": "http"}, "TEXT", set()),
        ("ch", None, "String", set()),
        ("ch", {"driver": "native"}, "String", set()),
        ("ch", {"driver": "http"}, "Dynamic", set()),
        ("ch", {"driver": "http"}, "String", {"value"}),
    ],
)
def test_dynamic_discovery_is_used_only_for_http_text_conversion(
    backend, context, target, expected
):
    assert (
        pending_dynamic_columns(
            get_backend_adapter(backend), {"value": "Array(Dynamic)"}, {"value": target}, context
        )
        == expected
    )


class MetadataConnection:
    def __init__(self, results):
        self.results = iter(results)
        self.queries = []

    def query(self, sql, **kwargs):
        assert "SELECT DISTINCT dynamicType(" in sql
        assert "checkpoint" in sql
        self.queries.append(sql)
        return SimpleNamespace(result_rows=next(self.results))


def test_dynamic_nested_member_inventory_is_frozen_by_path_with_only_type_strings():
    connection = MetadataConnection(
        [
            [(b"Array(Dynamic)",), (b"Int64",), (b"Int64",), (b"None",)],
            [(b"String",)],
        ]
    )
    inventory = collect_dynamic_types(
        get_backend_adapter("ch"),
        connection,
        "db.checkpoint",
        {"value": "Dynamic"},
        query_label="types-only",
    )
    assert inventory == {
        ("value",): ("Array(Dynamic)", "Int64"),
        ("value", "dynamic", "Array(Dynamic)", "array"): ("String",),
    }
    assert len(connection.queries) == 2
    assert all("types-only" in query for query in connection.queries)
    assert "dynamicElement" in connection.queries[1]


def test_dynamic_null_only_and_empty_paths_keep_empty_schema_inventory():
    connection = MetadataConnection([[("None",)]])
    inventory = collect_dynamic_types(
        get_backend_adapter("ch"), connection, "db.checkpoint", {"value": "Dynamic"}
    )
    assert inventory == {("value",): ()}


@pytest.mark.parametrize("rows", [[()], [("String", "extra")], [(1,)]])
def test_invalid_dynamic_type_metadata_fails_before_value_conversion(rows):
    with pytest.raises(InvalidSqlInputError, match="invalid type metadata"):
        collect_dynamic_types(
            get_backend_adapter("ch"),
            MetadataConnection([rows]),
            "db.checkpoint",
            {"value": "Dynamic"},
        )


def test_nested_array_join_metadata_is_lifted_into_separate_sql_scopes():
    sql = dynamic_inventory_sql("db.checkpoint", "arrayJoin(arrayJoin(`value`))")
    tree = parse_one(sql, read="clickhouse")
    joins = list(tree.find_all(exp.Explode))
    assert len(joins) == 2
    assert all(not list(join.find_all(exp.Explode))[1:] for join in joins)
    assert all(isinstance(join.parent, exp.Alias) for join in joins)


def test_generated_inventory_names_cannot_shadow_an_original_column():
    sql = dynamic_inventory_sql("db.checkpoint", "arrayJoin(`native_dynamic_item_0`)")
    assert "AS native_dynamic_item_1" in sql
    assert "SELECT * FROM db.checkpoint" in sql


def test_inventory_output_alias_cannot_shadow_the_source_expression():
    sql = dynamic_inventory_sql("db.checkpoint", "`native_dynamic_type`")
    assert "AS native_dynamic_type_" in sql
