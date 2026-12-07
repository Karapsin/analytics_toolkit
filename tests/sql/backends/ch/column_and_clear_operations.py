"""Adapter column reads and clear plans preserve transport and role boundaries."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from analytics_toolkit.sql.backends import get_backend_adapter

from tests.sql._support.assertions import strip_query_label


def test_column_read_uses_columnar_transport_and_owns_returned_buffers():
    values = [[1, None], [b"\x00\xff", "表"]]
    calls = []

    class Connection:
        def query(self, statement, **kwargs):
            calls.append((statement, kwargs))
            return SimpleNamespace(
                column_names=["id", "payload"], result_columns=values, row_count=2
            )

    def dbapi_fallback(*_args):
        pytest.fail("ClickHouse column reads must use its columnar transport")

    printed = []
    result = get_backend_adapter("ch").read_columns(
        Connection(),
        "SELECT id, payload FROM source",
        print_queries=False,
        print_query=lambda *args: printed.append(args),
        read_dbapi_columns=dbapi_fallback,
    )

    assert calls == [("SELECT id, payload FROM source", {"column_oriented": True})]
    assert printed == [("SELECT id, payload FROM source", False)]
    assert result.column_names == ("id", "payload")
    assert result.row_count == 2
    assert result.columns == ([1, None], [b"\x00\xff", "表"])
    values[0][0] = 99
    assert result.columns[0] == [1, None]


@pytest.mark.parametrize(
    ("include_shard", "only_shard", "expected"),
    [
        (False, False, ["TRUNCATE TABLE IF EXISTS analytics.events"]),
        (True, True, ["TRUNCATE TABLE IF EXISTS analytics.events"]),
        (
            True,
            False,
            [
                "TRUNCATE TABLE IF EXISTS analytics.events_shard ON CLUSTER core",
                "TRUNCATE TABLE IF EXISTS analytics.events",
            ],
        ),
    ],
)
def test_clear_plan_targets_only_requested_table_roles(include_shard, only_shard, expected):
    statements = get_backend_adapter("ch").build_clear_target_sqls(
        "analytics.events",
        include_ch_shard=include_shard,
        ch_only_shard=only_shard,
        ch_cluster="core",
        query_label="clear-roles",
    )

    assert [strip_query_label(statement) for statement in statements] == expected
    assert all("clear-roles" in statement for statement in statements)
