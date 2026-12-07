"""Readiness compares native type structure without erasing string contents."""

import pytest
from analytics_toolkit.sql.backends.ch import wait
from analytics_toolkit.sql.backends.ch.wait import (
    _build_ch_expected_schema_condition,
    _normalize_ch_type_for_comparison,
)


def test_ch_wait_type_comparison_recognizes_sql_integer_aliases() -> None:
    assert _normalize_ch_type_for_comparison("BIGINT") == _normalize_ch_type_for_comparison("Int64")


def test_ch_wait_type_comparison_preserves_enum_label_whitespace() -> None:
    assert _normalize_ch_type_for_comparison(
        "Enum8('a b' = 1)"
    ) != _normalize_ch_type_for_comparison("Enum8('ab' = 1)")


def test_ch_wait_type_comparison_queries_canonical_types_without_erasing_literals() -> None:
    condition = _build_ch_expected_schema_condition(
        {"id": "BIGINT", "kind": "Enum8('a b' = 1)", "payload": "Object('json')"}
    )
    assert "type = 'Int64'" in condition
    assert "a b" in condition
    assert "Object(" in condition
    assert "replaceRegexpAll" not in condition


def test_ch_wait_type_comparison_preserves_clickhouse_date_spelling_recursively() -> None:
    assert _normalize_ch_type_for_comparison("DATE") == "Date"
    assert _normalize_ch_type_for_comparison("Array(Nullable(DATE))") == "Array(Nullable(Date))"
    condition = _build_ch_expected_schema_condition({"day": "DATE"})
    assert "type = 'Date'" in condition


def test_ch_wait_type_comparison_keeps_unrecognized_diagnostic_text_exact() -> None:
    assert _normalize_ch_type_for_comparison("Wrong") == "Wrong"
    assert _normalize_ch_type_for_comparison("Wrong('a b')") == "Wrong('a b')"


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        ("JSON(max_dynamic_paths = 0)", "JSON(max_dynamic_paths=0)"),
        (
            "JSON(max_dynamic_types = 16, max_dynamic_paths = 1)",
            "JSON(max_dynamic_types=16, max_dynamic_paths=1)",
        ),
        ("Array(JSON(max_dynamic_paths = 0))", "Array(JSON(max_dynamic_paths=0))"),
        (
            "Tuple(payload JSON(max_dynamic_paths = 0), label Enum8('a = b' = 1))",
            "Tuple(payload JSON(max_dynamic_paths=0), label Enum8('a = b' = 1))",
        ),
        (
            "JSON(max_dynamic_paths = 0, SKIP REGEXP 'a = b')",
            "JSON(max_dynamic_paths=0, SKIP REGEXP 'a = b')",
        ),
    ],
)
def test_json_properties_match_native_type_names_without_rewriting_literals(source, expected):
    assert _normalize_ch_type_for_comparison(source) == expected
    assert _normalize_ch_type_for_comparison(expected) == expected


def test_json_property_values_remain_distinct_in_readiness_comparisons():
    shared = _normalize_ch_type_for_comparison("JSON(max_dynamic_paths=0)")
    promoted = _normalize_ch_type_for_comparison("JSON(max_dynamic_paths=1)")
    assert shared != promoted
    condition = _build_ch_expected_schema_condition({"payload": shared})
    assert condition == "(name = 'payload' AND type = 'JSON(max_dynamic_paths=0)')"


def test_json_readiness_completes_on_exact_native_schema_without_another_poll(monkeypatch):
    connection = object()
    queries = []

    def hosts(selected, **options):
        assert selected is connection
        assert options["cluster_name"] == "integration_cluster"
        queries.append(options["remote_hosts_sql"])
        return 2

    def count(selected, sql):
        assert selected is connection
        assert "database = 'integration'" in sql
        assert "table = 'raw_0'" in sql
        assert "type = 'JSON(max_dynamic_paths=0)'" in sql
        queries.append(sql)
        return 2

    def unexpected_poll(_seconds):
        pytest.fail("An exact native JSON schema must not wait for another poll")

    monkeypatch.setattr(wait, "_query_ch_expected_cluster_hosts", hosts)
    monkeypatch.setattr(wait, "_query_ch_count", count)
    monkeypatch.setattr(wait.time, "sleep", unexpected_poll)
    wait._wait_for_ch_table_schema_on_cluster(
        connection,
        "integration.raw_0",
        expected_column_types={"payload": "JSON(max_dynamic_paths=0)"},
        ch_cluster="integration_cluster",
    )
    assert len(queries) == 2
