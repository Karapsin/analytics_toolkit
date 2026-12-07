"""Result classification accepts query wrappers without admitting mutations."""

from __future__ import annotations

import pytest
from analytics_toolkit.sql.backends import pure_queries


@pytest.mark.parametrize(
    "statement",
    [
        "",
        "/* empty */ (( ",
        "((insert into target values (1)))",
        "((delete from target returning id))",
    ],
)
def test_nonquery_prefixes_never_parse_the_remaining_payload(monkeypatch, statement):
    monkeypatch.setattr(
        pure_queries.sqlglot, "parse", lambda *a, **k: pytest.fail("Parsed a nonquery payload")
    )
    assert pure_queries.is_pure_result_query(statement, "postgres") is False


@pytest.mark.parametrize(
    "statement",
    [
        "table",
        "table public.events; select 1",
        "table public.events; delete from target",
        "(select id into target from source)",
        "((with changes as (insert into target values (1) returning id) select * from changes))",
        "(with changes as (update target set id=1 returning id) select * from changes)",
        "(with changes as (delete from target returning id) select * from changes)",
    ],
)
def test_complete_query_ast_still_rejects_batches_mutations_and_invalid_table(statement):
    assert pure_queries.is_pure_result_query(statement, "postgres") is False
