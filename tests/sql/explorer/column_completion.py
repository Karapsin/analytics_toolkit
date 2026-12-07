from __future__ import annotations

from types import SimpleNamespace

import pytest
import sqlglot
from analytics_toolkit.sql_explorer import column_completion, completion
from analytics_toolkit.sql_explorer.column_completion import (
    _source_columns,
    column_fragment,
    projection_context,
    projection_suggestions,
)
from analytics_toolkit.sql_explorer.completion import (
    CompletionCoordinator,
    parse_completion_context,
)
from analytics_toolkit.sql_explorer.metadata_listing import MetadataListing
from sqlglot import exp
from sqlglot.optimizer.scope import Scope

from tests.sql._support.completion import FakeProvider


@pytest.mark.parametrize("fallback", [False, True])
def test_projection_retains_certified_fallback_completeness_and_extraction_flags(fallback):
    def columns(table):
        if table == "sales.orders":
            return MetadataListing(("id",), complete=not fallback, extracted=not fallback)
        return ("name",)

    values = projection_suggestions(
        "SELECT __explorer_cursor_column__ FROM sales.orders a JOIN hr.users b ON a.id=b.id",
        "gp",
        columns,
    )
    assert tuple(values) == ("id", "name")
    assert values.complete is not fallback
    assert values.extracted is not fallback


@pytest.mark.parametrize(
    ("query", "expected"),
    [
        ("select i| from public.users", ("id", "name")),
        ("select na|me from public.users", ("id", "name")),
        ("select id|, name from public.users", ("id", "name")),
        ("select id from public.users having na|", ("id", "name")),
        ("select id from public.users qualify na|", ("id", "name")),
        ("select u.i| from public.users u", ("id", "name")),
        ("select u.| from public.users as u", ("id", "name")),
        ("select U.| from public.users as u", ("id", "name")),
        ("select * from public.users as u where u.|", ("id", "name")),
        ("select *\nfrom public.users\nwhere na|", ("id", "name")),
        ("select * from public.users where id > 0 and na|", ("id", "name")),
        ("select * from public.users where id = na|", ("id", "name")),
        ("select * from public.users where id > 0 or na|", ("id", "name")),
        ("select * from public.users where id in (select i| from orders)", ("amount", "id")),
        (
            "select * from public.users where exists (select * from orders where i| )",
            ("amount", "id"),
        ),
        ("select ( invalid; select i| from orders", ("amount", "id")),
        (
            "select i| from public.users u join orders o on u.id=o.id",
            ("amount", "name", "o.id", "u.id"),
        ),
        (
            "with c as (select id as user_id, name from public.users) select i| from c",
            ("name", "user_id"),
        ),
        ("with c as (select * from public.users) select i| from c", ("id", "name")),
        ("with c as (select * from public.users) select c.| from c", ("id", "name")),
        ("with c as (select * from public.users) select * from c t1 where t1.|", ("id", "name")),
        (
            "with c(x) as (select id from public.users), d as (select x from c) select d.| from d",
            ("x",),
        ),
        ("select i| from (select id as user_id from public.users) c", ("user_id",)),
        ("with c(user_id) as (select id from public.users) select i| from c", ("user_id",)),
        ("select id from public.users; select i| from orders", ("amount", "id")),
        ("select (select i| from orders) from public.users", ("amount", "id")),
        (
            "with c as (select id from public.users) select * from "
            "(with c as (select amount from orders) select * from c where c.| ) s",
            ("amount",),
        ),
    ],
)
def test_projection_scope(query: str, expected: tuple[str, ...]) -> None:
    cursor = query.index("|")
    text = query.replace("|", "")
    context = parse_completion_context(text, cursor, backend="gp", connection_key="warehouse")
    assert context.request.kind == "column"
    tables = {"public.users": ("id", "name"), "orders": ("id", "amount")}
    assert projection_suggestions(context.request.context, "gp", tables.__getitem__) == expected


@pytest.mark.parametrize(
    "query",
    [
        "select 'ab|c' from users",
        "select id from users where |",
        "select |",
        "select | from users",
        "select distinct| from users",
        "select id | from users",
        "select id\n| from users",
        "-- select i| from users",
    ],
)
def test_non_projection_does_not_fetch_columns(query: str) -> None:
    context = parse_completion_context(query.replace("|", ""), query.index("|"), backend="gp")
    assert context.request.kind != "column"


@pytest.mark.parametrize(
    ("backend", "query", "column"),
    [
        ("gp", 'select "Full N"| from users', "Full Name"),
        ("ch", "select `Full N`| from users", "Full Name"),
        ("trino", 'select "Full N"| from users', "Full Name"),
        ("gp", "select na| from users", "name"),
        ("gp", "select na|me from users", "name"),
        ("gp", "select id|, name from users", "id"),
    ],
)
def test_column_fragment_replaces_quotes_and_suffix(backend: str, query: str, column: str) -> None:
    text, cursor = query.replace("|", ""), query.index("|")
    context = parse_completion_context(text, cursor, backend=backend)
    assert context.request.kind == "column"
    options = projection_suggestions(context.request.context, backend, lambda _: (column,))
    completed = text[: context.replacement_start] + options[0] + text[context.replacement_end :]

    assert (
        sqlglot.parse_one(
            completed, read={"gp": "postgres", "ch": "clickhouse", "trino": "trino"}[backend]
        )
        .expressions[0]
        .name
        == column
    )


def test_columns_cache_and_ddl_invalidation(monkeypatch: pytest.MonkeyPatch) -> None:

    calls = []

    def metadata(db_key: str, table: str) -> tuple[str, ...]:
        calls.append((db_key, table))
        return ("id", "name")

    monkeypatch.setattr(completion, "table_column_names", metadata)
    coordinator = CompletionCoordinator("warehouse", "gp", provider=FakeProvider())
    try:
        request = parse_completion_context("select i from users", 8, backend="gp").request
        assert coordinator._run(request) == ("id", "name")
        assert coordinator._run(request) == ("id", "name")
        assert calls == [("warehouse", "users")]
        coordinator.invalidate_tables()
        coordinator._run(request)
        assert len(calls) == 2
    finally:
        coordinator.stop()


@pytest.mark.parametrize(
    "statement",
    [
        "select x from t",
        "select __explorer_cursor_column__ from (select 1 + 1 from t) c",
        "select __explorer_cursor_column__ from (select t.* from t join u on t.id=u.id) c",
        "with c as (select id from t union all select id from u) "
        "select __explorer_cursor_column__ from c",
    ],
)
def test_derived_projection_outputs(statement: str) -> None:
    options = projection_suggestions(statement, "gp", lambda _: ("id",))
    assert options == (() if statement.startswith("select x") or "1 + 1" in statement else ("id",))


def test_malformed_or_non_projection_context_is_ignored() -> None:

    assert column_fragment("select 'unclosed", 10, "gp") is None
    assert projection_context("select na", 7, 9, "gp") is None
    assert projection_context("update t set id = na", 18, 20, "gp") is None


def test_recursive_source_terminates_without_metadata_recursion() -> None:

    def fetch(_: str) -> tuple[str, ...]:
        return ("id",)

    assert _source_columns(exp.Literal.number(1), frozenset(), "postgres", fetch) == ()
    scope = Scope(exp.select("id"))
    assert _source_columns(scope, frozenset({id(scope)}), "postgres", fetch) == ()
    assert _source_columns(Scope(exp.Union()), frozenset(), "postgres", fetch) == ()


@pytest.mark.parametrize("backend", ["gp", "ch", "trino"])
def test_where_cte_star_fetches_only_the_physical_source(backend: str) -> None:
    query = "with c as (select * from public.users) select * from c as t1 where t1."
    context = parse_completion_context(query, len(query), backend=backend)
    calls = []

    def fetch(table: str) -> tuple[str, ...]:
        calls.append(table)
        return ("id", "name")

    assert context.request.kind == "column"
    assert projection_suggestions(context.request.context, backend, fetch) == ("id", "name")
    assert calls == ["public.users"]


def test_column_cache_filters_qualified_names_and_ignores_stale_generation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    coordinator = CompletionCoordinator("warehouse", "gp", provider=FakeProvider())
    try:
        request = parse_completion_context("select i from users", 8, backend="gp").request
        coordinator._store_result(request, ("u.id", "name", "id_number"))
        assert coordinator.cached(request) == ("u.id", "id_number")
        coordinator._store_result(request, ("stale",), generation=-1)
        assert coordinator.cached(request) == ("u.id", "id_number")

        def metadata(*args: object, **kwargs: object) -> tuple[str, ...]:
            coordinator.invalidate_tables()
            return ("fresh",)

        monkeypatch.setattr(completion, "table_column_names", metadata)
        assert coordinator._columns_for_table("users") == ("fresh",)
        assert coordinator._table_columns == {}
    finally:
        coordinator.stop()


@pytest.mark.parametrize(
    ("query", "expected"),
    [
        ("select | from users", True),
        ("select\n|\nfrom users", True),
        ("select id, | from users", True),
        ("select |name from users", True),
        ("select |", False),
        ("select id from users where |", True),
    ],
)
def test_explicit_empty_column_completion_keeps_other_context_guards(
    query: str, expected: bool
) -> None:
    context = parse_completion_context(
        query.replace("|", ""), query.index("|"), backend="gp", allow_empty_column_prefix=True
    )
    assert (context.request.kind == "column") is expected


@pytest.mark.parametrize("operator", ["UNION ALL", "INTERSECT", "EXCEPT"])
@pytest.mark.parametrize("backend", ["gp", "trino", "ch"])
def test_set_operations_use_left_projection_names(operator: str, backend: str) -> None:
    statement = (
        f"WITH c AS (SELECT id AS left_id FROM t {operator} "
        "SELECT id AS right_id FROM u) SELECT __explorer_cursor_column__ FROM c"
    )
    assert projection_suggestions(statement, backend, lambda _: ("id",)) == ("left_id",)


@pytest.mark.parametrize("attribute", ["union_scopes", "set_operation_scopes"])
@pytest.mark.parametrize("empty", [False, True])
def test_set_operation_scope_api_compatibility(
    monkeypatch: pytest.MonkeyPatch, attribute: str, empty: bool
) -> None:
    # Model both APIs even when the installed SQLGlot exposes only one of them.
    monkeypatch.setattr(column_completion, "Scope", SimpleNamespace)
    left = SimpleNamespace(expression=exp.select("id"), outer_columns=[])
    right = SimpleNamespace(expression=exp.select("other"), outer_columns=[])
    source = SimpleNamespace(
        expression=exp.Union(),
        outer_columns=[],
        **{attribute: [] if empty else [left, right]},
    )
    assert _source_columns(source, frozenset(), "postgres", lambda _: ()) == (
        () if empty else ("id",)
    )
