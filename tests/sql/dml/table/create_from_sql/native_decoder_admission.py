"""Opaque assignments and direct CTAS share selected-source decoder admission."""

from __future__ import annotations

import importlib
from copy import deepcopy

import psycopg2.extensions
import pytest
from analytics_toolkit import sql
from analytics_toolkit.sql.connection.errors import InvalidSqlInputError

from tests.sql._support.query_native_assignment import create, install_query_native


@pytest.mark.parametrize("entrypoint", ["opaque-assignment", "direct-execute-create"])
def test_custom_source_decoder_is_rejected_before_any_stage_or_target_write(
    monkeypatch, entrypoint
):
    database, _aliases, connect = install_query_native(
        monkeypatch, [(1,), (2,)], native_type="BIGINT"
    )
    original = deepcopy(database.target.rows)
    custom = psycopg2.extensions.new_type(
        (20,), "CUSTOM_TOOLKIT_TEST", lambda value, _cursor: {"custom": value}
    )
    monkeypatch.setitem(psycopg2.extensions.string_types, 20, custom)
    execute = importlib.import_module("analytics_toolkit.sql.dml.io.execute_create")
    monkeypatch.setattr(execute, "get_sql_connection", connect)

    def run():
        if entrypoint == "opaque-assignment":
            create.create_table_from_sql(
                "gp",
                "sandbox.events",
                "SELECT payload FROM sandbox.events",
                table_schema={"payload": "CIDR"},
                drop_target_if_exists=True,
                retry_cnt=1,
                timeout_increment=0,
            )
        else:
            sql.execute_create(
                "gp",
                "sandbox.created",
                "SELECT payload FROM sandbox.source_rows",
                retry_cnt=1,
                timeout_increment=0,
            )

    with pytest.raises(InvalidSqlInputError, match=r"explicit.*SQL conversion"):
        run()

    assert database.target.rows == original
    assert database.snapshot_creates == database.live_mutations == []
    assert database.python_reads == database.bound_rows == []
