"""Owned stage and bounded control-query transport for generic creation tests."""

from __future__ import annotations

import datetime as dt
from dataclasses import astuple
from types import SimpleNamespace

import pytest
from analytics_toolkit.sql.backends.gp.creation_identity import RelationIdentity
from analytics_toolkit.sql.ddl.creation_resources import CreatedTableResource, configuration_digest
from sqlglot import exp, parse_one

from tests.sql._support.native_snapshot_protocol import is_snapshot_statement, snapshot_values


def table_name(value, backend):
    tree = parse_one(value, read="trino" if backend == "trino" else "postgres")
    return ".".join(part.name for part in tree.parts)


def acknowledge(state, backend, name, kwargs, *, stage=False):
    schema = kwargs.get("column_types") or kwargs["table_schema"]
    oid = len(state.tables) + 100
    certificate = (
        RelationIdentity("fixture", None, None, oid, oid, 10)
        if backend == "gp"
        else f"analytics-toolkit-owned-stage:{oid}"
        if stage
        else None
    )
    state.tables[name] = SimpleNamespace(rows=[], schema=dict(schema), certificate=certificate)
    kwargs["on_resource_created"](name)
    callback = kwargs.get("on_scoped_resource_created")
    if callback is not None:
        callback(
            CreatedTableResource(
                name,
                backend,
                connection_key=backend,
                configuration_digest=configuration_digest(backend),
                certificate=certificate,
            )
        )


def _control_rows(state, backend, statement, params):
    if "pg_catalog.to_regclass(%s)" in statement:
        target = state.tables.get(table_name(params[0], backend))
        return [astuple(target.certificate)] if target else []
    if statement.startswith("SHOW CREATE TABLE "):
        name = table_name(statement[len("SHOW CREATE TABLE ") :], backend)
        target = state.tables[name]
        return [(f"CREATE TABLE {name} (id BIGINT) COMMENT '{target.certificate}'",)]
    if is_snapshot_statement(statement):
        tree = parse_one(statement, read="trino" if backend == "trino" else "postgres")
        tables = [
            state.tables[name]
            for node in tree.find_all(exp.Table)
            if (name := ".".join(part.name for part in node.parts)) in state.tables
        ]
        assert len(tables) == 1
        target = tables[0]
        return [snapshot_values(backend, target.rows, target.schema)]
    if "$metadata_log_entries" in statement:
        assert backend == "trino"
        return [("fixture-created-metadata.json",)]
    pytest.fail(f"Unexpected metadata query: {statement}")


def metadata_connection(state, backend):
    class MetadataCursor:
        string_types = None
        tzinfo_factory = dt.timezone

        def execute(self, statement, params=None):
            self.rows = _control_rows(state, backend, statement, params)

        def fetchone(self):
            assert self.rows is not None, "Decoder inspection must not fetch source values"
            return self.rows[0] if self.rows else None

        def fetchmany(self, _size=None):
            pytest.fail("Decoder inspection must not fetch source values")

        def fetchall(self):
            assert self.rows is not None, "Decoder inspection must not fetch source values"
            return list(self.rows)

        def close(self):
            state.metadata_closed += 1

    def cursor():
        state.metadata_opened += 1
        return MetadataCursor()

    return SimpleNamespace(
        close=lambda: None,
        rollback=lambda: None,
        cursor=cursor,
        string_types=None,
        catalog="iceberg",
        schema="sandbox",
    )
