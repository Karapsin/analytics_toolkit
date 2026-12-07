"""Native CTAS client, singleton scope and temporary connection setup."""

from __future__ import annotations

import importlib
import json
from contextlib import nullcontext
from copy import copy
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any

import pandas as pd
import pytest
from analytics_toolkit.general import set_connections_path
from analytics_toolkit.sql.backends.ch.reconfigure_ddl import parse_create_table
from sqlglot import exp

from tests.sql._support.assertions import strip_query_label as _strip_query_label
from tests.sql._support.ch_drop_scope import DropScopeState, _DropConnection
from tests.sql._support.ch_transfer_replacement import _Result
from tests.sql.backends.ch._support.native_text_engine import NativeTextEngine

ch_ctas_module = importlib.import_module("analytics_toolkit.sql.backends.ch.create_table_as")


TARGET_TABLE = "default.events_result"
TARGET_SHARD_TABLE = "default.events_result_shard"
QUERY = """
SELECT
    dt,
    id,
    amount
FROM default.events_source
WHERE amount > 0
""".strip()
CTE_JOIN_QUERY = """
WITH trigger_map AS (
    SELECT 1 AS id
)
SELECT
    events.id,
    trigger_map.kind
FROM default.events_source AS events
LEFT JOIN trigger_map AS trigger_map
    ON events.id = trigger_map.id
""".strip()


class FakeClickHouseResult:
    def __init__(
        self,
        result_rows: list[tuple[Any, ...]],
        column_names: tuple[str, ...] = (),
        column_types: tuple[Any, ...] = (),
    ) -> None:
        self.result_rows = result_rows
        self.column_names = column_names
        self.column_types = column_types


class FakeDatabaseError(Exception):
    pass


class _SingletonDropScopeState(DropScopeState):
    def insert_rows(self, host, table, rows):
        value = self.host_tables[host][table]
        if value.route is not None:
            cluster, physical = value.route
            hosts = self.clusters[cluster]
            if len(hosts) == 1:
                return super().insert_rows(hosts[0], physical, rows)
        return super().insert_rows(host, table, rows)


class _CtasEngine(NativeTextEngine):
    @staticmethod
    def _cast(value, native):
        if value is None:
            return None
        if native == "Float64":
            return float(value)
        if native == "String":
            return value if isinstance(value, bytes) else str(value)
        if native.startswith("Decimal"):
            return Decimal(str(value))
        return value

    def _case(self, node, environment):
        for branch in node.args["ifs"]:
            if self.evaluate(branch.this, environment):
                return self.evaluate(branch.args["true"], environment)
        default = node.args.get("default")
        return self.evaluate(default, environment) if default is not None else None

    def evaluate(self, node, environment):
        def evaluate(item):
            return self.evaluate(item, environment)

        if isinstance(node, exp.Cast):
            return self._cast(evaluate(node.this), node.args["to"].sql(dialect="clickhouse"))
        if isinstance(node, exp.Case):
            return self._case(node, environment)
        if isinstance(node, exp.Is):
            return evaluate(node.this) is evaluate(node.expression)
        if isinstance(node, exp.In):
            return evaluate(node.this) in [evaluate(item) for item in node.expressions]
        if isinstance(node, exp.Literal) and not node.is_string:
            return Decimal(node.this) if "." in node.this else int(node.this)
        return super().evaluate(node, environment)


class _CtasConnection(_DropConnection):
    def _metadata(self, name, hosts):
        records = super()._metadata(name, hosts)
        if name == "system.databases":
            records += [
                {"_shard_num": position, "name": "default", "engine": "Atomic"}
                for position, _host in enumerate(hosts, 1)
            ]
        return records

    def _select(self, select):
        if isinstance(select, exp.Subquery):
            return self._select(select.this)
        if (
            select.args.get("from_") is None
            or any(table.db == "system" for table in select.find_all(exp.Table))
            or any(
                item.name.lower() in {"serveruuid", "tcpport", "hostname"}
                for item in select.find_all(exp.Anonymous)
            )
        ):
            return super()._select(select)
        records, names = self._source(select)
        engine = _CtasEngine(None)
        where = select.args.get("where")
        if where is not None:
            records = [record for record in records if engine.evaluate(where.this, record)]
        expressions = select.expressions
        if len(expressions) == 1 and isinstance(expressions[0], exp.Count):
            return _Result([(len(records),)], [expressions[0].alias_or_name])
        projection = [
            column
            for item in expressions
            for column in (
                [exp.column(name) for name in names] if isinstance(item, exp.Star) else [item]
            )
        ]
        names = [item.alias_or_name for item in projection]
        rows = [tuple(engine.evaluate(item, record) for item in projection) for record in records]
        limit = select.args.get("limit")
        if limit is not None:
            rows = rows[: int(limit.expression.this)]
        return _Result(rows, names)


class FakeClickHouseClient:
    def __init__(self) -> None:
        self.commands: list[str] = []
        self.command_settings: list[dict[str, object] | None] = []
        self.queries: list[str] = []
        self.created_tables: set[str] = set()
        self.close_calls = 0
        self.insert_error: Exception | None = None
        self.schema_query_error: Exception | None = None
        self.table_ddls: dict[str, str] = {}
        self.data_inserts: list[tuple[str, list[str], list[tuple[Any, ...]]]] = []
        self.ownership_connection: _DropConnection | None = None
        self.native_sessions: list[FakeClickHouseClient] = []

    def enable_native_storage(self, state=None):
        state = state or _SingletonDropScopeState()
        state.clusters.update(core=(state.coordinator,), **{"{cluster}": (state.coordinator,)})
        source = parse_create_table(
            "CREATE TABLE default.events_source (dt Date, id UInt64, amount Decimal(18, 4)) "
            "ENGINE=MergeTree ORDER BY id",
            "default.events_source",
        )
        state._create(state.coordinator, source, [(date(2026, 1, 1), 1, Decimal("1.2500"))])
        self.ownership_connection = _CtasConnection(state, state.coordinator, native=False)
        self.native_sessions.append(self)
        path = Path(".connections")
        config = json.loads(path.read_text())
        config["ch"].update(host="coordinator", transfer_staging_schema="default")
        path.write_text(json.dumps(config))
        set_connections_path(path)
        return state

    def checkpoint_connection(self):
        assert self.ownership_connection is not None
        session = copy(self)
        session.close_calls = 0
        session.ownership_connection = _CtasConnection(
            self.ownership_connection.state, self.ownership_connection.host, native=False
        )
        self.native_sessions.append(session)
        return session

    def command(
        self,
        sql: str,
        settings: dict[str, object] | None = None,
    ) -> None:
        self.commands.append(sql)
        self.command_settings.append(settings)
        self._track_table_ddl(sql)
        body = _strip_query_label(sql)
        if self.ownership_connection is not None and body.startswith(
            ("CREATE TABLE", "DROP TABLE", "INSERT INTO")
        ):
            self.ownership_connection.command(sql, settings=settings)
        if self.insert_error is not None and sql.startswith("INSERT INTO"):
            raise self.insert_error

    def query(self, sql: str, **_kwargs: Any) -> FakeClickHouseResult:
        self.queries.append(sql)
        body = _strip_query_label(sql)
        if body.startswith("SELECT getMacro("):
            return FakeClickHouseResult([("core",)])
        if body.startswith("SELECT *\nFROM (\n"):
            if self.schema_query_error is not None:
                raise self.schema_query_error
            return FakeClickHouseResult(
                [],
                column_names=("dt", "id", "amount"),
                column_types=(
                    type("FakeType", (), {"name": "Date"})(),
                    type("FakeType", (), {"name": "UInt64"})(),
                    type("FakeType", (), {"name": "Decimal(18, 4)"})(),
                ),
            )
        if body.startswith("DESCRIBE TABLE ("):
            if self.schema_query_error is not None:
                raise self.schema_query_error
            return FakeClickHouseResult(
                [("dt", "Date"), ("id", "UInt64"), ("amount", "Decimal(18, 4)")]
            )
        if self.ownership_connection is not None:
            result = self.ownership_connection.query(sql, **_kwargs)
            return FakeClickHouseResult(
                result.result_rows,
                column_names=result.column_names,
                column_types=result.column_types,
            )
        return self._legacy_query(body)

    def _legacy_query(self, body: str) -> FakeClickHouseResult:
        if body.startswith("SHOW CREATE TABLE "):
            name = body.removeprefix("SHOW CREATE TABLE ").replace("`", "")
            return FakeClickHouseResult([(self.table_ddls[name],)])
        if body.startswith("SELECT create_table_query FROM clusterAllReplicas("):
            return FakeClickHouseResult([(self.table_ddls[TARGET_SHARD_TABLE],)])
        return self._metadata_result(body)

    def _metadata_result(self, sql: str) -> FakeClickHouseResult:
        if "clusterAllReplicas" in sql and "system, one" in sql:
            return FakeClickHouseResult([(1,)])
        if "FROM system.clusters" in sql:
            return FakeClickHouseResult([(1,)])
        if "clusterAllReplicas" in sql and "system, tables" in sql:
            return FakeClickHouseResult([(self._cluster_table_count(sql),)])
        if "clusterAllReplicas" in sql and "system, columns" in sql:
            return FakeClickHouseResult([(sql.count("name = ") or 1,)])
        if "clusterAllReplicas" in sql:
            return FakeClickHouseResult([(1,)])
        if sql.startswith("EXISTS TABLE "):
            table_name = sql.removeprefix("EXISTS TABLE ").strip().replace("`", "")
            return FakeClickHouseResult([(int(table_name in self.created_tables),)])
        message = f"Unexpected query: {sql}"
        raise AssertionError(message)

    def query_df_stream(self, query: str) -> Any:
        assert not self.native_sessions, "Native SQL copy must not read source payloads"
        self.queries.append(query)
        frame = pd.DataFrame({"dt": [date(2026, 1, 1)], "id": [1], "amount": [Decimal("1.2500")]})
        return nullcontext(iter([frame]))

    def insert_df(self, table: str, df: pd.DataFrame, column_names: list[str]) -> None:
        self.data_inserts.append((table, column_names, list(df.itertuples(index=False, name=None))))
        if self.insert_error is not None:
            raise self.insert_error
        if self.ownership_connection is not None:
            self.ownership_connection.insert(table, self.data_inserts[-1][2], column_names)

    def insert(self, table: str, data: Any, column_names: list[str], **_kwargs: Any) -> None:
        self.data_inserts.append((table, column_names, [tuple(row) for row in data]))
        if self.insert_error is not None:
            raise self.insert_error
        if self.ownership_connection is not None:
            self.ownership_connection.insert(table, self.data_inserts[-1][2], column_names)

    def close(self) -> None:
        self.close_calls += 1
        if self.ownership_connection is not None:
            self.ownership_connection.close()

    def _track_table_ddl(self, sql: str) -> None:
        body = _strip_query_label(sql)
        for prefix in ("CREATE TABLE IF NOT EXISTS ", "CREATE OR REPLACE TABLE ", "CREATE TABLE "):
            if body.startswith(prefix):
                name = body[len(prefix) :].split()[0].replace("`", "")
                self.created_tables.add(name)
                self.table_ddls[name] = "CREATE TABLE " + body[len(prefix) :]
                return
        if body.startswith("DROP TABLE IF EXISTS "):
            name = body.removeprefix("DROP TABLE IF EXISTS ").split()[0].replace("`", "")
            self.created_tables.discard(name)
            self.table_ddls.pop(name, None)

    def _cluster_table_count(self, sql: str) -> int:
        marker = "AND name = '"
        if marker not in sql:
            return len(self.created_tables)
        relation_name = sql.split(marker, 1)[1].split("'", 1)[0]
        return sum(
            1
            for table_name in self.created_tables
            if table_name.rsplit(".", 1)[-1] == relation_name
        )


@pytest.fixture
def fake_client(monkeypatch: pytest.MonkeyPatch) -> FakeClickHouseClient:
    path = Path(".connections")
    config = json.loads(path.read_text())
    config["ch"]["transfer_staging_schema"] = None
    path.write_text(json.dumps(config))
    set_connections_path(path)
    client = FakeClickHouseClient()
    monkeypatch.setattr(
        ch_ctas_module,
        "get_sql_connection",
        lambda connection_key: client,
    )
    checkpoint = importlib.import_module("analytics_toolkit.sql.dml.query_native_checkpoint")
    monkeypatch.setattr(
        checkpoint,
        "get_sql_connection",
        lambda *_args, **_kwargs: client.checkpoint_connection(),
    )
    return client
