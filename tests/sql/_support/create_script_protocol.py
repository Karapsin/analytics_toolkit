"""Script sessions share a native catalog while retaining separate handles."""

from __future__ import annotations

from copy import deepcopy
from types import SimpleNamespace

from analytics_toolkit.sql.backends.ch.dialect import ClickHouseDialect
from sqlglot import exp, parse_one

from tests.sql._support.ch_execute_create_scope import _ExecuteCreateConnection
from tests.sql._support.ch_native_casts import native_cast
from tests.sql._support.create_from_sql_protocol import (
    CatalogConnection,
    CatalogCursor,
    empty_clickhouse_catalog,
)
from tests.sql._support.execute_create_retry import RetryCreateConnection
from tests.sql._support.query_snapshot_sql import from_clause


class ScriptCursor(CatalogCursor):
    def _selected_source(self, source):
        if source is None:
            return {}, [()]
        if isinstance(source.this, exp.Subquery):
            records, inputs = self._selected(source.this.this)
            return inputs, records
        table = self.connection.tables[self.connection.identity(source.this)]
        return table.schema, deepcopy(table.rows)

    def _statement(self, tree):
        if isinstance(tree, exp.Create):
            target = tree.this.this if isinstance(tree.this, exp.Schema) else tree.this
            if isinstance(tree.this, exp.Schema):
                schema = {
                    column.name: column.kind.sql(dialect="postgres")
                    for column in tree.this.expressions
                    if isinstance(column, exp.ColumnDef)
                }
                rows = []
            else:
                rows, schema = self._selected(tree.expression)
            self.connection.tables[self.connection.identity(target)] = SimpleNamespace(
                schema=schema, rows=deepcopy(rows), ddl=tree.sql(dialect="trino")
            )
            self.rows, self.description = [], None
            return None
        if isinstance(tree, exp.Insert):
            target = tree.this.this if isinstance(tree.this, exp.Schema) else tree.this
            rows, _schema = self._selected(tree.expression)
            table = self.connection.tables[self.connection.identity(target)]
            table.rows.extend(deepcopy(rows))
            self.rowcount = len(rows)
            self.rows, self.description = [], None
            return None
        return super()._statement(tree)

    def _selected(self, tree):
        if isinstance(tree, exp.Subquery):
            return self._selected(tree.this)
        assert isinstance(tree, exp.Select), tree
        inputs, records = self._selected_source(from_clause(tree))
        if tree.find(exp.Count) is not None:
            return [(len(records),)], {"count": "BIGINT"}
        projections = [
            expression
            for item in tree.expressions
            for expression in ([exp.column(name) for name in inputs] if item.is_star else [item])
        ]
        schema = {}
        for item in projections:
            value = item.unalias()
            schema[item.alias_or_name] = (
                value.args["to"].sql(dialect="postgres")
                if isinstance(value, exp.Cast)
                else inputs[value.name]
                if isinstance(value, exp.Column)
                else "INTEGER"
            )

        def value(expression, record):
            if isinstance(expression, (exp.Alias, exp.Paren)):
                return value(expression.this, record)
            if isinstance(expression, exp.Cast):
                return native_cast(value(expression.this, record), expression.args["to"].sql())
            if isinstance(expression, exp.Column):
                return record[expression.name]
            if isinstance(expression, exp.Literal):
                return expression.to_py()
            raise AssertionError(expression)

        rows = [
            tuple(value(item, dict(zip(inputs, row))) for item in projections) for row in records
        ]
        if tree.args.get("where") is not None or tree.args.get("limit") is not None:
            rows = []
        return rows, schema

    def _select(self, tree):
        self.rows, schema = self._selected(tree)
        self.description = [
            (name, 23 if native.upper() in {"INTEGER", "INT"} else 20, None, None, None, None)
            for name, native in schema.items()
        ]

    def fetchmany(self, size):
        if self.rows and self.description and any(item[0] == "id" for item in self.description):
            message = "Native script row payload crossed into a Python reader."
            raise AssertionError(message)
        return super().fetchmany(size)

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        self.close()


class ScriptConnection(CatalogConnection):
    def cursor(self):
        cursor = ScriptCursor(self)
        self.cursors.append(cursor)
        return cursor


class ScriptClickHouseClient(RetryCreateConnection):
    def __init__(self, state=None):
        state = state or empty_clickhouse_catalog()
        super().__init__(state, state.coordinator, native=False)
        prepared = parse_one(
            "CREATE TABLE sandbox.prepared (id UInt8) ENGINE=Memory", read=ClickHouseDialect
        )
        if "sandbox.prepared" not in state.host_tables[state.coordinator]:
            state._create(state.coordinator, prepared, [(7,)])

    def query_df_stream(self, *_args, **_kwargs):
        message = "Native script row payload crossed into a Python stream."
        raise AssertionError(message)

    @property
    def commands(self):
        return self.state.commands

    def command(self, statement, settings=None):
        if statement.lstrip().startswith("SET "):
            self.state.commands.append(statement)
            self.state.command_settings.append(deepcopy(settings))
            return None
        return _ExecuteCreateConnection.command(self, statement, settings=settings)

    def _metadata(self, name, hosts):
        records = super()._metadata(name, hosts)
        if name == "system.databases":
            records.extend({**row, "name": "sandbox"} for row in list(records))
        return records

    def _create_tables(self, tree, hosts):
        if tree.find(exp.TemporaryProperty) is not None and tree.find(exp.EngineProperty) is None:
            tree = tree.copy()
            properties = tree.args["properties"]
            engine = parse_one(
                "CREATE TABLE prepared (id UInt8) ENGINE=Memory", read=ClickHouseDialect
            ).find(exp.EngineProperty)
            properties.append("expressions", engine)
        return super()._create_tables(tree, hosts)
