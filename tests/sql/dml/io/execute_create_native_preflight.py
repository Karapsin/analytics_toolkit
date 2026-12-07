"""Native creation rejects missing checkpoint policy before committed script setup."""

from __future__ import annotations

import importlib
from copy import deepcopy

import pytest
from analytics_toolkit import sql
from analytics_toolkit.sql.connection.errors import InvalidSqlInputError

from tests.sql._support.query_native_assignment import install_query_native

execute = importlib.import_module("analytics_toolkit.sql.dml.io.execute_create")


def test_self_read_script_missing_staging_cannot_execute_setup(monkeypatch):
    database, _aliases, connect = install_query_native(
        monkeypatch, [(1,), (2,)], native_type="BIGINT", staging=False
    )
    monkeypatch.setattr(execute, "get_sql_connection", connect)
    before = deepcopy(database.target.rows)

    with pytest.raises(InvalidSqlInputError, match="transfer_staging_schema"):
        sql.execute_create(
            "gp",
            "sandbox.events",
            "UPDATE sandbox.events SET payload = 99; SELECT payload FROM sandbox.events",
            drop_if_exists=True,
            retry_cnt=1,
            timeout_increment=0,
        )

    assert database.target.rows == before
    assert database.live_mutations == []
    assert not any("UPDATE sandbox.events" in statement for statement in database.commands)
    assert all(connection in database.closed for connection in database.opened)
