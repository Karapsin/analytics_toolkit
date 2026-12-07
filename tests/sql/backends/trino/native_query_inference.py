"""Inferred timestamps retain values that an explicit precision cast would narrow."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from analytics_toolkit.sql.backends.trino.native_query_inference import infer_native_query_schema


@pytest.mark.parametrize(
    ("source_type", "target_type", "resolved", "selector"),
    [
        ("TIMESTAMP(12)", "TIMESTAMP(6)", "VARCHAR", '"value"'),
        ("ARRAY(TIMESTAMP(12))", "ARRAY(TIMESTAMP(6))", "ARRAY(VARCHAR)", "any_match"),
        (
            "MAP(VARCHAR, TIMESTAMP(12) WITH TIME ZONE)",
            "MAP(VARCHAR, TIMESTAMP(6) WITH TIME ZONE)",
            "MAP(VARCHAR, VARCHAR)",
            "map_values",
        ),
        (
            "ROW(at TIMESTAMP(12), id BIGINT)",
            "ROW(at TIMESTAMP(6), id BIGINT)",
            'ROW("at" VARCHAR, "id" BIGINT)',
            "[1]",
        ),
    ],
)
def test_inference_checks_frozen_leaf_precision_without_downcasting_it(
    source_type, target_type, resolved, selector
):
    queries = []
    adapter = SimpleNamespace(
        quote_identifier=lambda name: f'"{name}"',
        count_source_rows=lambda _connection, query, **_kwargs: queries.append(query) or 1,
    )
    result = infer_native_query_schema(
        adapter, object(), "frozen_source", {"value": source_type}, {"value": target_type}
    )
    assert result == {"value": resolved}
    assert len(queries) == 1
    assert selector in queries[0]
    assert "TIMESTAMP(12)" in queries[0]
    assert "FROM frozen_source" in queries[0]


def test_exact_microsecond_values_keep_inferred_timestamp_type():
    adapter = SimpleNamespace(
        quote_identifier=lambda name: f'"{name}"',
        count_source_rows=lambda *_args, **_kwargs: 0,
    )
    assert infer_native_query_schema(
        adapter,
        object(),
        "frozen_source",
        {"value": "TIMESTAMP(12)"},
        {"value": "TIMESTAMP(6)"},
    ) == {"value": "TIMESTAMP(6)"}
