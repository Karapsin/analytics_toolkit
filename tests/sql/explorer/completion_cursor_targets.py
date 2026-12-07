"""Cursor completion preserves existing token suffixes and SQL namespace rules."""

from __future__ import annotations

import asyncio
import logging

import pytest
import sqlglot
from analytics_toolkit.sql_explorer.app import SqlExplorerApp
from analytics_toolkit.sql_explorer.completion import parse_completion_context
from analytics_toolkit.sql_explorer.completion_candidates import automatic_keywords
from analytics_toolkit.sql_explorer.quiet_sql import quiet_parse, quiet_parse_one
from sqlglot import exp
from sqlglot.errors import ParseError

from tests.sql._support.completion import _install_stub
from tests.sql._support.explorer import FakeSession


@pytest.mark.parametrize(
    ("sql", "expected"),
    [
        ("SEL|ECT", "select "),
        ("SELECT * FROM public.|orders", "SELECT * FROM public.users "),
        ("SELECT us|er_name FROM public.accounts", "SELECT users FROM public.accounts"),
    ],
)
def test_completion_replaces_the_whole_existing_token(sql, expected):
    async def exercise():
        app = SqlExplorerApp(FakeSession())
        async with app.run_test():
            stub = _install_stub(app)
            stub.table_cache = ("users",)
            workspace = app.active_workspace
            workspace.editor.text = sql.replace("|", "")
            workspace.editor.cursor_location = (0, sql.index("|"))
            app._request_completion(workspace, automatic=True)
            app._accept_completion(workspace)
            assert workspace.editor.text == expected

    asyncio.run(exercise())


@pytest.mark.parametrize("backend", ["gp", "trino", "ch"])
@pytest.mark.parametrize(
    "query",
    [
        "SELECT u.|, u.name FROM public.users u",
        "SELECT * FROM public.users u JOIN public.orders o ON u.|",
        "SELECT * FROM public.users u ORDER BY u.|",
        "SELECT * FROM public.users u GROUP BY u.|",
    ],
)
def test_column_context_covers_qualified_expression_clauses(backend, query):
    context = parse_completion_context(query.replace("|", ""), query.index("|"), backend=backend)
    assert context.request.kind == "column"
    assert context.request.prefix == ""
    assert "u.__explorer_cursor_column__" in context.request.context


@pytest.mark.parametrize(
    ("backend", "query", "schema", "catalog"),
    [
        ("gp", "SELECT * FROM PUBLIC.", "public", None),
        ("gp", 'SELECT * FROM "PUBLIC".', "PUBLIC", None),
        ("trino", "SELECT * FROM ICEBERG.", None, "iceberg"),
        ("trino", "SELECT * FROM SALES.orders", "sales", None),
    ],
)
def test_unquoted_namespaces_use_dialect_identity_without_changing_quoted_names(
    backend, query, schema, catalog
):
    context = parse_completion_context(
        query, len(query), backend=backend, trino_catalogs=("iceberg",)
    )
    assert context.request.schema == schema
    assert context.request.catalog == catalog


@pytest.mark.parametrize("qualifier", ["ICEBERG", '"Iceberg"'])
def test_catalog_identity_uses_the_loaded_inventory_spelling(qualifier):
    query = f"SELECT * FROM {qualifier}."
    context = parse_completion_context(
        query, len(query), backend="trino", trino_catalogs=("Iceberg",)
    )
    assert context.request.catalog == "Iceberg"
    assert context.request.schema is None


@pytest.mark.parametrize("fragment", ["SELECT $tag$sel", "SELECT $$sel", "SELECT $long_name$sel"])
def test_unfinished_dollar_quoted_literals_never_offer_automatic_keywords(fragment):
    async def exercise():
        app = SqlExplorerApp(FakeSession())
        async with app.run_test():
            _install_stub(app)
            workspace = app.active_workspace
            workspace.editor.text = fragment
            workspace.editor.cursor_location = (0, len(fragment))
            assert not app._request_completion(workspace, automatic=True)
            assert not workspace.completion_menu.is_open
            assert workspace.editor.text == fragment

    asyncio.run(exercise())


def test_private_sql_parser_preserves_fallback_without_changing_global_logging(caplog):
    statement = "ALTER WIDGET private_literal"
    with caplog.at_level(logging.WARNING, logger="sqlglot"):
        assert isinstance(quiet_parse_one(statement, read="postgres"), exp.Command)
        assert caplog.records == []
        assert quiet_parse("SELECT 1; SELECT 2", read="postgres")
        assert quiet_parse_one("sales.orders", read="postgres", into=exp.Table).name == "orders"
        assert isinstance(quiet_parse_one("SELECT 1; SELECT 2", read="postgres"), exp.Block)
        with pytest.raises(ParseError):
            quiet_parse_one("", read="postgres")
        sqlglot.parse_one(statement, read="postgres")
        assert caplog.records


@pytest.mark.parametrize(
    ("query", "expected"),
    [
        ("SELECT ", set()),
        ("SELECT 1 ", {"from"}),
        ("SELECT * FROM t WHERE active ", {"group by", "order by", "limit"}),
        ("SELECT * FROM t GROUP BY id ", {"having", "order by", "limit"}),
        ("SELECT * FROM t GROUP BY id HAVING count(*) > 1 ", {"order by", "limit"}),
        ("SELECT * FROM t ORDER BY id ", {"limit"}),
        ("SELECT * FROM t LIMIT 2 ", set()),
        ("UPDATE t SET id = 1 ", set()),
    ],
)
def test_automatic_keyword_choices_follow_the_current_select_clause(query, expected):
    assert set(automatic_keywords(query, len(query), len(query), "gp")) == expected
