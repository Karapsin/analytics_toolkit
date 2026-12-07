"""Native view/facade dependencies at stateful query-creation boundaries."""

from __future__ import annotations

import json
from contextlib import contextmanager
from copy import deepcopy
from pathlib import Path

import pandas as pd
from analytics_toolkit.general import set_connections_path
from analytics_toolkit.sql.backends import get_backend_adapter
from analytics_toolkit.sql.backends.ch.dialect import ClickHouseDialect
from analytics_toolkit.sql.backends.ch.outage_client import OutageClient
from analytics_toolkit.sql.backends.ch.outage_context import INTERNAL_IO
from analytics_toolkit.sql.backends.ch.reconfigure_ddl import parse_create_table
from analytics_toolkit.sql.execution.observation import observed_connection
from sqlglot import exp, parse_one

from tests.sql._support.assertions import strip_query_label
from tests.sql._support.ch_drop_scope import install_drop_scope
from tests.sql._support.ch_lifecycle import LifecycleConnection
from tests.sql._support.ch_transfer_replacement import _Result
from tests.sql._support.native_snapshot_protocol import is_snapshot_statement, snapshot_values
from tests.sql._support.query_replay_options import (
    ReplayTrinoConnection,
    ReplayTrinoCursor,
    ReplayTrinoDatabase,
    _connections,
)
from tests.sql._support.trino_parameters import DriverParameterCursor
from tests.sql.backends.ch._support.exact_transport import native_context
from tests.sql.backends.ch._support.network_transport import encode_normalized


class IndirectChConnection(LifecycleConnection):
    def __init__(self, state, host, *, native):
        super().__init__(state, host, native=native)
        self.context = native_context()

    def query(self, statement, settings=None, **kwargs):
        body = strip_query_label(statement)
        if body.startswith("DESCRIBE TABLE ("):
            self.state.queries.append(statement)
            return _Result([("id", "Int64", "")], ["name", "type", "default_type"])
        if body.startswith("SELECT toTypeName(defaultValueOfTypeName("):
            declarations = [
                item.this for item in parse_one(body, read=ClickHouseDialect).find_all(exp.Literal)
            ]
            return _Result([tuple(declarations)], ["type"] * len(declarations))
        return super().query(statement, settings=settings, **kwargs)

    @contextmanager
    def query_df_stream(self, statement, **kwargs):
        self.state.source_stream_settings = deepcopy(kwargs.get("settings"))
        result = self._select(parse_one(strip_query_label(statement), read=ClickHouseDialect))
        self.state.source_scans.append((statement, deepcopy(result.result_rows)))
        assert len(self.state.source_scans) == 1, "Indirect source was queried after certification."
        self.state.source_events.append("scan")
        frame = pd.DataFrame(
            {"id": pd.Series([row[0] for row in result.result_rows], dtype=object)}
        )

        def blocks():
            yield frame
            self.state.source_events.append("input_complete")

        yield blocks()

    def _select(self, select):
        result = super()._select(select)
        source = select.args.get("from_") if isinstance(select, exp.Select) else None
        if (
            source is not None
            and isinstance(source.this, exp.Table)
            and source.this.name == "events_alias"
        ):
            self.state.native_server_snapshots.append(deepcopy(result.result_rows))
            self.state.source_events.append("input_complete")
        return result

    def command(self, statement, settings=None):
        body = strip_query_label(statement)
        if body.startswith(("DROP TABLE", "CREATE TABLE")):
            tree = parse_one(body, read=ClickHouseDialect)
            targets = tree.args.get("tables") or [tree.this]
            for item in targets:
                target = item.this if isinstance(item, exp.Schema) else item
                if target is not None and target.name in {"events", "events_shard"}:
                    self.state.source_events.append("mutation")
        return super().command(statement, settings=settings)

    def insert(self, table, data, column_names, **kwargs):
        rows = list(data)
        self.state.native_wire.append(
            encode_normalized("Int64", [row[0] for row in rows], "native")
        )
        return super().insert(table, rows, column_names, **kwargs)


def indirect_ch_pair(monkeypatch, write_sql_connections):
    state = install_drop_scope(monkeypatch, write_sql_connections, driver="native")
    path = Path(".connections")
    configurations = json.loads(path.read_text())
    configurations["ch"]["transfer_staging_schema"] = "analytics"
    path.write_text(json.dumps(configurations))
    set_connections_path(path)
    state.native_server_snapshots = []
    state.source_scans = []
    state.source_events = []
    state.native_wire = []
    physical = parse_create_table(
        "CREATE TABLE analytics.events_shard (id Int64) ENGINE=MergeTree ORDER BY id",
        "analytics.events_shard",
    )
    for host, rows in ((state.coordinator, state.foreign_rows), (state.remote, [(1,), (2,)])):
        state.host_tables[host].pop("analytics.events_shard")
        state._create(host, physical.copy(), rows)
    state.host_tables[state.coordinator].pop("analytics.events")
    for relation in ("events", "events_alias"):
        facade = parse_create_table(
            f"CREATE TABLE analytics.{relation} (id Int64) "
            "ENGINE=Distributed('storage', 'analytics', 'events_shard', rand())",
            f"analytics.{relation}",
        )
        state._create(state.coordinator, facade)
    state.created.clear()

    def connect(config, **_kwargs):
        matches = [
            host
            for host, (name, address, port) in state.host_endpoints.items()
            if config.host in {host, name, address} and config.port == port
        ]
        assert len(matches) == 1
        raw = IndirectChConnection(state, matches[0], native=True)
        state.opened.append(raw)
        state.opened_configs.append(config)
        if INTERNAL_IO.get():
            return raw
        wrapped = OutageClient(observed_connection(raw), config)
        state.wrappers.append(wrapped)
        return wrapped

    monkeypatch.setitem(vars(get_backend_adapter("ch")), "open_connection", connect)
    return state


class IndirectTrinoCursor(ReplayTrinoCursor):
    def _metadata_select(self, tree, statement, values):
        table = tree.find(exp.Table)
        if not isinstance(tree, exp.Select) or table is None or table.db != "information_schema":
            return False
        database = self.connection.database
        if table.name == "views":
            DriverParameterCursor.execute(self, statement, values)
            record = {
                "table_catalog": "iceberg",
                "table_schema": "sandbox",
                "table_name": "events_view",
                "view_definition": database.view_definition,
            }
            self.rows = [tuple(record[item.alias_or_name] for item in tree.expressions)]
            self.description = [
                (item.alias_or_name, "VARCHAR", None, None, None, None, None)
                for item in tree.expressions
            ]
            database.view_metadata.append(statement)
            return True
        if table.name == "tables":
            DriverParameterCursor.execute(self, statement, values)
            requested = (
                values[-1]
                if values
                else next(
                    item.expression.this
                    for item in tree.find_all(exp.EQ)
                    if item.this.name == "table_name"
                )
            )
            found = database.exists if requested == "events" else requested in database.stages
            self.rows = [(1,)] if found else []
            self.description = None
            return True
        return False

    def _stage_ddl(self, tree, relation_name, statement, values):
        database = self.connection.database
        DriverParameterCursor.execute(self, statement, values)
        if isinstance(tree, exp.Create):
            assert relation_name not in database.stages
            database.stages[relation_name] = []
            database.stage_ddls[relation_name] = statement
            database.events.append("create_stage")
        elif relation_name == "events":
            database.rows = []
            database.exists = False
            database.events.append("drop")
        else:
            database.stages.pop(relation_name, None)
            database.stage_ddls.pop(relation_name, None)
            database.events.append("drop_stage")
        self.rows = []
        self.description = None

    def _control_metadata(self, statement, values):
        body = strip_query_label(statement)
        database = self.connection.database
        if "$metadata_log_entries" in body:
            DriverParameterCursor.execute(self, statement, values)
            self.rows = [("fixture-live-generation.json",)]
            self.description = [("file", "VARCHAR", None, None, None, None, None)]
            return True
        if body.upper().startswith("SHOW CREATE TABLE "):
            DriverParameterCursor.execute(self, statement, values)
            relation = parse_one(body[len("SHOW CREATE TABLE ") :], read="trino").name
            self.rows = [(database.stage_ddls[relation],)]
            self.description = [("Create Table", "VARCHAR", None, None, None, None, None)]
            return True
        if is_snapshot_statement(body):
            DriverParameterCursor.execute(self, statement, values)
            table = parse_one(body, read="trino").find(exp.Table)
            selected = database.rows if table.name == "events" else database.stages[table.name]
            self.rows = [snapshot_values("trino", selected, {"id": "BIGINT"})]
            self.description = [("snapshot", "VARCHAR", None, None, None, None, None)] * 2
            return True
        if body.upper().startswith("SHOW CREATE VIEW "):
            DriverParameterCursor.execute(self, statement, values)
            self.rows = [
                (
                    "CREATE VIEW iceberg.sandbox.events_view SECURITY DEFINER AS "
                    + database.view_definition,
                )
            ]
            self.description = [("Create View", "VARCHAR", None, None, None, None, None)]
            database.view_metadata.append(statement)
            return True
        return False

    def execute(self, statement, values=None):
        body = strip_query_label(statement)
        database = self.connection.database
        if self._control_metadata(statement, values):
            return self
        tree = parse_one(body, read="trino")
        table = tree.find(exp.Table)
        if self._metadata_select(tree, statement, values):
            return self
        relation_name = table.name if table is not None else None
        if isinstance(tree, exp.Drop) or (
            isinstance(tree, exp.Create) and relation_name != "events"
        ):
            self._stage_ddl(tree, relation_name, statement, values)
            return self
        if isinstance(tree, exp.Select) and tree.find(exp.Count) is not None:
            DriverParameterCursor.execute(self, statement, values)
            selected = (
                database.rows
                if table.name in {"events", "events_view"}
                else database.stages[table.name]
            )
            self.rows = [(len(selected),)]
            self.description = [("count", "BIGINT", None, None, None, None, None)]
            return self
        if isinstance(tree, exp.Insert) and isinstance(tree.expression, exp.Select):
            DriverParameterCursor.execute(self, statement, values)
            source = tree.expression.find(exp.Table)
            selected = (
                database.rows
                if source.name in {"events", "events_view"}
                else database.stages[source.name]
            )
            copied = deepcopy(selected)
            database.server_copies.append((source.name, relation_name, copied))
            if relation_name == "events":
                assert database.exists
                database.rows.extend(copied)
                database.events.append("server_copy")
            else:
                database.stages[relation_name].extend(copied)
                database.events.append("input_complete")
            self.rows = []
            self.description = None
            self.rowcount = len(copied)
            return self
        return super().execute(statement, values)


class IndirectTrinoConnection(ReplayTrinoConnection):
    def cursor(self):
        return IndirectTrinoCursor(self)


def indirect_trino_view(monkeypatch, write_sql_connections, tmp_path):
    _connections(monkeypatch, write_sql_connections, tmp_path)
    database = ReplayTrinoDatabase([(1,), (2,)], "BIGINT")
    database.view_definition = "SELECT id FROM iceberg.sandbox.events"
    database.view_metadata = []
    database.server_copies = []
    database.stages = {}
    database.stage_ddls = {}
    path = tmp_path / ".connections"
    configurations = json.loads(path.read_text())
    configurations["trino"]["transfer_staging_schema"] = "iceberg.scratch"
    path.write_text(json.dumps(configurations))
    set_connections_path(path)

    def connect(_config, **_kwargs):
        client = IndirectTrinoConnection(database)
        database.opened.append(client)
        return client

    monkeypatch.setitem(vars(get_backend_adapter("trino")), "open_connection", connect)
    return database
