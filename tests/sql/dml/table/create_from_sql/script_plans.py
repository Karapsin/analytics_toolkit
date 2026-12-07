"""Script parsing and dry plans never open a database connection."""

from __future__ import annotations

import pytest
from analytics_toolkit import sql
from analytics_toolkit.sql.dml.table import source_script

from tests.sql._support.create_from_sql import create_module
from tests.sql.dml.table.create_from_sql.scripts import SCRIPT, ddl_api
from tests.sql.dml.table.create_from_sql.scripts import (
    script_connections as script_connections,  # noqa: PLC0414 -- register the shared pytest fixture.
)


@pytest.mark.parametrize("backend", ["gp", "trino", "ch"])
@pytest.mark.parametrize("mode", ["dry_run", "return_sql"])
@pytest.mark.parametrize("insert_data", [False, True])
def test_script_plans_are_ordered_and_open_no_connections(
    monkeypatch, script_connections, backend, mode, insert_data
):
    monkeypatch.setattr(
        create_module, "get_sql_connection", lambda *_: pytest.fail("plan opened a connection")
    )
    plan = sql.create_table(
        backend,
        "sandbox.created",
        sql=SCRIPT,
        insert_data=insert_data,
        drop_if_exists=True,
        query_label="script-plan",
        **{mode: True},
    )
    phases = [statement.phase for statement in plan.statements]
    assert phases[0] == "setup"
    if backend == "ch":
        assert plan.options["pending_existing_layout_verification"] is True
        assert plan.options["pending_resource_scope_resolution"] is True
        assert plan.metadata.statement_count is None
        assert "drop_target" not in phases
        assert all(
            "DROP TABLE" not in statement.sql
            for statement in plan.statements
            if statement.phase != "cleanup_source_stage"
        )
    else:
        assert phases.index("inspect_source_schema") < phases.index("drop_target")
    assert phases.index("inspect_source_schema") < phases.index("create_target")
    assert phases.count("setup") == 1
    assert phases.count("inspect_source_schema") == 1
    assert phases.count("create_target") == 1
    if insert_data:
        assert phases[1] == "materialize_source"
        assert phases[-1] == "cleanup_source_stage"
        assert "insert_data" in phases
        assert phases.count("insert_data") == 1
        assert phases.index("create_target") < phases.index("insert_data")
        assert (
            sum("AS SELECT id FROM prepared" in statement.sql for statement in plan.statements) == 1
        )
    else:
        assert "materialize_source" not in phases
        assert "insert_data" not in phases
    assert all("script-plan" in statement.sql for statement in plan.statements)
    assert not script_connections


@pytest.mark.parametrize("query", ["", "-- only a comment", "; ;", "SELECT 1; DELETE FROM x"])
def test_invalid_scripts_fail_before_setup(monkeypatch, query):
    monkeypatch.setattr(
        create_module, "get_sql_connection", lambda *_: pytest.fail("opened connection")
    )
    with pytest.raises(create_module.InvalidSqlInputError):
        create_module.create_table_from_sql("gp", "sandbox.created", query, insert_data=False)


def test_script_parser_handles_ctes_comments_and_quoted_semicolons():
    setup, query = source_script.normalize_source_script(
        "CREATE TEMP TABLE prepared AS SELECT ';' AS value; "
        "WITH selected_rows AS (SELECT * FROM prepared) SELECT * FROM selected_rows; -- finished"
    )
    assert setup == ("CREATE TEMP TABLE prepared AS SELECT ';' AS value",)
    assert query.startswith("WITH selected_rows AS")


def test_missing_staging_schema_fails_before_setup(monkeypatch):
    monkeypatch.setattr(
        create_module, "get_sql_connection", lambda *_: pytest.fail("opened connection")
    )
    with pytest.raises(create_module.InvalidSqlInputError, match="transfer_staging_schema"):
        create_module.create_table_from_sql("gp", "sandbox.created", SCRIPT)


def test_generated_string_rejects_scripts_before_connections(monkeypatch):
    monkeypatch.setattr(ddl_api, "get_sql_connection", lambda *_: pytest.fail("opened connection"))
    with pytest.raises(create_module.InvalidSqlInputError, match="only_generate_sql"):
        sql.create_table("gp", "sandbox.created", sql=SCRIPT, only_generate_sql=True)


def test_script_input_requires_text():
    with pytest.raises(TypeError, match="string"):
        source_script.normalize_source_script(None)


def test_legacy_single_query_normalizer_stays_strict():
    for query in ("", "SELECT 1; SELECT 2"):
        with pytest.raises(create_module.InvalidSqlInputError):
            create_module._normalize_single_query(query)


def test_existing_options_positional_arguments_remain_compatible():
    options = create_module.CreateTableFromSqlOptions(
        "gp", "gp", "gp", "gp", "sandbox.created", "SELECT 1", {"id": "INTEGER"}, False
    )
    assert options.table_schema == {"id": "INTEGER"}
    assert options.insert_data is False
    assert options.setup_sqls == ()
