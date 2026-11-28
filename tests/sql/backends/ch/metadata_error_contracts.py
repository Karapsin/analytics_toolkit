"""Metadata parsers and driver classifiers must retain their safety boundaries."""

from types import SimpleNamespace

import pytest
from analytics_toolkit.sql.backends import calendar_ticks, retry_errors
from analytics_toolkit.sql.backends.ch import drop_definition, facade_read_route
from analytics_toolkit.sql.backends.ch.retry_errors import is_permission_error
from analytics_toolkit.sql.connection.errors import (
    ClickHouseClusterTopologyError,
    InvalidSqlInputError,
)
from clickhouse_connect.driver.exceptions import DatabaseError
from clickhouse_driver.errors import ServerException


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (ServerException("denied", code=497), True),
        (ServerException("unavailable", code=209), False),
        (DatabaseError("Received ClickHouse exception, code: 291. access denied"), True),
        (DatabaseError("Received ClickHouse exception, code: 209. timeout"), False),
        (DatabaseError("HTTP driver received HTTP status 403"), False),
        (
            DatabaseError(
                "HTTP driver received HTTP status 403, server response: "
                "Code: 497. DB::Exception: access denied"
            ),
            True,
        ),
        (DatabaseError("Code: 291. DB::Exception: denied"), True),
        (DatabaseError("Code: 209. DB::Exception: timeout"), False),
        (DatabaseError("DB::Exception without native code"), False),
        (DatabaseError("transport failure"), False),
    ],
)
def test_permission_codes_are_distinguished_from_transport_failures(error, expected):
    assert is_permission_error(error) is expected
    assert retry_errors.is_non_retryable_driver_error(error) is expected
    assert retry_errors.is_non_retryable_driver_error(ValueError(str(error))) is False


@pytest.mark.parametrize(
    "ddl",
    [
        "CREATE TABLE (",
        "SELECT 1",
        "CREATE TABLE db.t AS SELECT 1",
        "CREATE TABLE db.t (id)",
        "CREATE TABLE db.t () ENGINE = Memory",
    ],
)
def test_facade_read_routing_requires_a_complete_static_projection(ddl):
    with pytest.raises(ClickHouseClusterTopologyError, match=r"projection|schema|types"):
        facade_read_route._projection(ddl)


def test_facade_projection_ignores_constraints_but_preserves_column_types():
    source = "CREATE TABLE db.facade (id UInt8, CONSTRAINT positive CHECK id > 0) ENGINE = Memory"
    target = "CREATE TABLE db.storage (id UInt16) ENGINE = Memory"
    assert facade_read_route._projection(source) == (("id", "UInt8", ()),)
    with pytest.raises(ClickHouseClusterTopologyError, match="projections differ"):
        facade_read_route.verify_facade_projection(
            [SimpleNamespace(create_sql=source)], [SimpleNamespace(create_sql=target)]
        )


@pytest.mark.parametrize(
    "ddl", ["CREATE VIEW (", "SELECT 1", "CREATE DATABASE db", "CREATE VIEW db.other AS SELECT 1"]
)
def test_drop_definition_never_certifies_an_unrelated_or_incomplete_object(ddl):
    with pytest.raises(InvalidSqlInputError, match="selected ClickHouse"):
        drop_definition.parse_drop_definition(ddl, "db.expected")


def test_view_drop_certificate_retains_declared_schema_and_materialization():
    create = drop_definition.parse_drop_definition(
        "CREATE VIEW expected (id UInt8) AS SELECT 1 AS id", "db.expected"
    )
    assert create.this.this.db == "db"
    assert (
        drop_definition.drop_definition_engine(
            "CREATE MATERIALIZED VIEW db.expected ENGINE = Memory AS SELECT 1 id", "db.expected"
        )
        == "MaterializedView"
    )


@pytest.mark.parametrize("value", [True, 1.5, "1"])
def test_calendar_coordinates_reject_coercion(value):
    with pytest.raises(TypeError, match="integers"):
        calendar_ticks.days_from_civil(value, 1, 1)
    with pytest.raises(TypeError, match="integers"):
        calendar_ticks.civil_from_days(value)
