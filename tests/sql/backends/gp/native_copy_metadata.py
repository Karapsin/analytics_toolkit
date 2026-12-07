"""Source OID declarations are resolved from catalog metadata, never source rows."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from analytics_toolkit.sql.backends.gp.native_copy_metadata import (
    source_checkpoint_declarations,
    source_checkpoint_query,
)
from analytics_toolkit.sql.connection.errors import InvalidSqlInputError


class MetadataConnection:
    def __init__(self, result):
        self.result = result
        self.calls = []
        self.closed = 0

    def cursor(self):
        connection = self

        class Cursor:
            def execute(self, query, parameters):
                assert query == "SELECT pg_catalog.format_type(%s, NULL)"
                connection.calls.append(parameters)

            def fetchone(self):
                return connection.result

            def close(self):
                connection.closed += 1

        return Cursor()


def test_spelled_source_declarations_do_not_open_metadata_cursor():
    assert source_checkpoint_declarations(
        object(), {"value": "public.domain", "id": "INTEGER"}
    ) == {
        "value": "public.domain",
        "id": "INTEGER",
    }


def test_numeric_source_oid_resolves_once_and_keeps_original_schema_unchanged():
    connection = MetadataConnection(('"custom schema"."custom domain"',))
    source = {"left": "90001", "right": "90001", "id": "INTEGER"}
    declarations = source_checkpoint_declarations(connection, source)
    assert declarations == {
        "left": '"custom schema"."custom domain"',
        "right": '"custom schema"."custom domain"',
        "id": "INTEGER",
    }
    assert source == {"left": "90001", "right": "90001", "id": "INTEGER"}
    assert connection.calls == [(90001,)]
    assert connection.closed == 2


@pytest.mark.parametrize("result", [None, (), (None,), (1,), ("-",), ("TEXT", "extra")])
def test_unresolved_source_oid_fails_before_data_queries_and_closes_metadata_cursor(result):
    connection = MetadataConnection(result)
    with pytest.raises(InvalidSqlInputError, match="SQL declaration"):
        source_checkpoint_declarations(connection, {"value": "90001"})
    assert connection.closed == 2


def test_driver_raw_carriers_freeze_as_text_without_creating_pseudo_type_columns():
    original = {"record": "2249", "id": "INTEGER"}
    context = {"gp_types": {"2249": {"raw_text": True}}}
    assert source_checkpoint_declarations(object(), original, context=context) == {
        "record": "TEXT",
        "id": "INTEGER",
    }
    adapter = SimpleNamespace(quote_identifier=lambda name: '"' + name + '"')
    query = source_checkpoint_query(
        adapter, "SELECT ROW(NULL,NULL) AS record, 7 AS id", original, context=context
    )
    assert 'pg_catalog.pg_column_size("record") IS NULL' in query
    assert "pg_catalog.format('%s'," in query
    assert 'AS "record"' in query
    assert '"id" AS "id"' in query
    assert query.endswith("FROM (SELECT ROW(NULL,NULL) AS record, 7 AS id) AS native_source")
    assert original == {"record": "2249", "id": "INTEGER"}


def test_plain_checkpoint_query_is_reused_without_rewriting_and_unknown_oid_is_text():
    query = "SELECT 'literal' AS value"
    assert source_checkpoint_query(object(), query, {"value": "TEXT"}) is query
    assert source_checkpoint_declarations(object(), {"value": "705"}) == {"value": "TEXT"}
