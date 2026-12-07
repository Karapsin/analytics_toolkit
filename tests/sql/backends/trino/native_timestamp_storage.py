"""Native timestamp checkpoints retain connector-specific range authority."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from analytics_toolkit.sql.backends import get_backend_adapter
from analytics_toolkit.sql.backends.trino.native_timestamp_storage import (
    native_timestamp_storage_unrestricted,
    require_native_timestamp_storage,
)
from analytics_toolkit.sql.execution.cancellation import (
    AsyncSqlCancelled,
    SqlCancellationScope,
    activate_cancellation_scope,
)
from sqlglot import exp, parse_one


class MetadataConnection:
    catalog = "alias"
    schema = "sandbox"

    def __init__(self, connector="memory", *, format_version=3):
        self.connector = connector
        self.format_version = format_version
        self.queries = []
        self.opened = 0
        self.closed = 0

    def cursor(self):
        self.opened += 1
        connection = self
        query = ""

        def execute(statement, parameters=None):
            nonlocal query
            query = statement
            connection.queries.append((statement, parameters))

        def fetchall():
            if "system.metadata.catalogs" in query:
                return [(connection.connector,)]
            assert query.startswith("SHOW CREATE TABLE")
            return [
                (
                    "CREATE TABLE alias.sandbox.target (value TIMESTAMP(9)) "
                    f"WITH (format_version = {connection.format_version})",
                )
            ]

        def forbidden(*_args):
            pytest.fail("Storage certification must not fetch source payloads")

        def close():
            connection.closed += 1

        return SimpleNamespace(
            execute=execute, fetchall=fetchall, fetchone=forbidden, fetchmany=forbidden, close=close
        )


def guard(schema, *, connection=None, wide=0, **storage_options):
    connection = connection or MetadataConnection()
    queries = []

    def count(_connection, query, **kwargs):
        assert _connection is connection
        queries.append((query, kwargs))
        parse_one(query, read="trino")
        return wide

    adapter = SimpleNamespace(
        quote_identifier=get_backend_adapter("trino").quote_identifier,
        count_source_rows=count,
    )
    options = {"cache": {}, "creating": True}
    options.update(storage_options)
    receipt = require_native_timestamp_storage(
        adapter,
        connection,
        'SELECT CAST("value" AS TIMESTAMP(9)) AS "value" FROM "owned_snapshot"',
        schema,
        table="target",
        query_label="storage-proof",
        **options,
    )
    assert connection.opened == connection.closed
    return receipt, queries, connection


@pytest.mark.parametrize("schema", [{"value": "BIGINT"}, {"value": "TIMESTAMP(6)"}])
def test_nonhighprecision_storage_needs_no_aggregate_or_connector_metadata(schema):
    receipt, queries, connection = guard(schema)
    assert receipt is None
    assert queries == connection.queries == []


@pytest.mark.parametrize("aware", [False, True])
def test_inrange_or_null_results_need_no_connector_discovery_and_keep_exact_edges(aware):
    native = "TIMESTAMP(9)" + (" WITH TIME ZONE" if aware else "")
    receipt, queries, connection = guard({"value": native}, creating=False)
    assert receipt is None
    assert connection.queries == []
    query, kwargs = queries[0]
    suffix = " UTC" if aware else ""
    assert f"TIMESTAMP '1677-09-21 00:12:43.145224192{suffix}'" in query
    assert f"TIMESTAMP '2262-04-11 23:47:16.854775807{suffix}'" in query
    assert " < TIMESTAMP" in query
    assert " > TIMESTAMP" in query
    assert "to_unixtime" not in query  # Float coordinates would lose nanosecond edges.
    assert query.count('FROM "owned_snapshot"') == 1
    assert kwargs == {"query_label": "storage-proof"}


def test_wide_memory_values_are_allowed_using_actual_connector_metadata():
    receipt, queries, connection = guard({"value": "TIMESTAMP(9)"}, wide=1)
    assert receipt == {
        "connector": "memory",
        "format_version": None,
        "timestamp_storage": "trino-native",
        "columns": ["value"],
    }
    assert len(queries) == 1
    assert connection.queries == [
        ("SELECT connector_name FROM system.metadata.catalogs WHERE catalog_name = ?", ["alias"])
    ]


@pytest.mark.parametrize("creating", [False, True])
def test_wide_iceberg_values_reuse_existing_signed64_guard_and_close_metadata(creating):
    connection = MetadataConnection("iceberg")
    with pytest.raises(ValueError, match="signed64 nanosecond timestamp storage range"):
        guard(
            {"value": "TIMESTAMP(9)"},
            connection=connection,
            wide=1,
            creating=creating,
            properties={"format_version": 3},
        )
    assert connection.opened == connection.closed
    assert (
        any("SHOW CREATE TABLE" in query for query, _params in connection.queries) is not creating
    )


def test_proposed_regular_table_uses_desired_properties_without_reading_old_table():
    connection = MetadataConnection("iceberg", format_version=3)
    with pytest.raises(ValueError, match="verified format-v3"):
        guard(
            {"value": "TIMESTAMP(9)"},
            connection=connection,
            wide=1,
            properties={"format_version": 2},
        )
    assert len(connection.queries) == 1
    assert connection.opened == connection.closed


@pytest.mark.parametrize("version", [2, 3])
def test_inrange_planned_iceberg_ddl_still_requires_supported_new_layout(version):
    connection = MetadataConnection("iceberg", format_version=3)
    if version == 2:
        with pytest.raises(ValueError, match="verified format-v3"):
            guard(
                {"value": "TIMESTAMP(9)"},
                connection=connection,
                properties={"format_version": version},
            )
    else:
        receipt, queries, _connection = guard(
            {"value": "TIMESTAMP(9)"},
            connection=connection,
            properties={"format_version": version},
        )
        assert receipt is None
        assert len(queries) == 1
    assert len(connection.queries) == 1
    assert connection.opened == connection.closed
    assert "SHOW CREATE TABLE" not in connection.queries[0][0]


def test_inrange_other_connector_is_not_rejected_by_wide_storage_metadata_policy():
    receipt, queries, connection = guard(
        {"value": "TIMESTAMP(9)"}, connection=MetadataConnection("hive")
    )
    assert receipt is None
    assert len(queries) == 1
    assert len(connection.queries) == 1


def test_filter_receipt_is_reused_for_planned_layout_and_value_guard():
    connection = MetadataConnection("iceberg")
    cache = {}
    assert not native_timestamp_storage_unrestricted(
        connection,
        {"value": "TIMESTAMP(9)"},
        table="target",
        cache=cache,
        properties={"format_version": 3},
    )
    guard(
        {"value": "TIMESTAMP(9)"},
        connection=connection,
        cache=cache,
        properties={"format_version": 3},
    )
    assert len(connection.queries) == 1


def test_wide_higher_precision_keeps_existing_iceberg_precision_policy():
    with pytest.raises(ValueError, match="precision nine"):
        guard(
            {"value": "TIMESTAMP(12)"},
            connection=MetadataConnection("iceberg"),
            wide=1,
            properties={"format_version": 3},
        )


def test_nested_array_map_row_guards_inspect_each_temporal_leaf_without_payloads():
    native = 'ARRAY(ROW("odd.field" MAP(TIMESTAMP(9), ARRAY(TIMESTAMP(12) WITH TIME ZONE))))'
    receipt, queries, connection = guard({"value": native}, creating=False)
    assert receipt is None
    assert len(queries) == 2
    assert 'any_match(CAST(native_storage."value" AS ARRAY(' in queries[0][0]
    assert "map_keys((_atk_storage_0)[1])" in queries[0][0]
    assert "map_values((_atk_storage_0)[1])" in queries[1][0]
    assert "any_match(_atk_storage_2" in queries[1][0]
    assert connection.queries == []


@pytest.mark.parametrize("native", ["TIMESTAMP(12)", "ARRAY(TIMESTAMP(12) WITH TIME ZONE)"])
def test_planned_iceberg_precision_is_checked_even_without_wide_values(native):
    with pytest.raises(ValueError, match="precision nine"):
        guard(
            {"value": native},
            connection=MetadataConnection("iceberg"),
            wide=0,
            properties={"format_version": 3},
        )


def test_planned_layout_metadata_failure_cannot_certify_replacement():
    class MissingMetadata(MetadataConnection):
        def cursor(self):
            message = "connector metadata denied"
            raise OSError(message)

    with pytest.raises(OSError, match="connector metadata denied"):
        guard({"value": "TIMESTAMP(9)"}, connection=MissingMetadata())


def test_storage_predicate_casts_the_source_to_the_actual_destination_type():
    _receipt, queries, _connection = guard({"value": "TIMESTAMP(9)"}, creating=False)
    predicate = parse_one(queries[0][0], read="trino").find(exp.LT)
    assert isinstance(predicate.this, exp.Cast)
    assert predicate.this.to.sql(dialect="trino") == "TIMESTAMP(9)"


def test_decoder_capability_cache_rechecks_storage_on_fresh_connections():
    cache = {}
    first = MetadataConnection("memory")
    guard({"value": "TIMESTAMP(9)"}, connection=first, wide=1, cache=cache)
    second = MetadataConnection("iceberg")
    with pytest.raises(ValueError, match="capabilities changed"):
        guard(
            {"value": "TIMESTAMP(9)"},
            connection=second,
            wide=1,
            cache=cache,
            properties={"format_version": 3},
        )
    assert first.opened == first.closed
    assert second.opened == second.closed


@pytest.mark.parametrize("native", ["BIGINT", "VARCHAR", "TIMESTAMP(6)", "ARRAY(TIMESTAMP(3))"])
def test_unrestricted_filter_skips_metadata_for_nonhighprecision_types(native):
    assert native_timestamp_storage_unrestricted(
        object(), {"value": native}, table="target", cache={}
    )


@pytest.mark.parametrize("connector", ["memory", "iceberg", "hive", "unrecognized"])
def test_unrestricted_filter_uses_actual_connector_and_never_reads_values(connector):
    connection = MetadataConnection(connector)
    result = native_timestamp_storage_unrestricted(
        connection,
        {"value": "ARRAY(TIMESTAMP(9) WITH TIME ZONE)"},
        table="target",
        cache={},
        properties={"format_version": 3},
    )
    assert result is (connector == "memory")
    assert len(connection.queries) == 1
    assert connection.queries[0][1] == ["alias"]
    assert connection.opened == connection.closed


def test_unrestricted_filter_rechecks_direct_retry_and_rejects_changed_proof():
    cache = {}
    first = MetadataConnection("memory")
    assert native_timestamp_storage_unrestricted(
        first, {"value": "TIMESTAMP(9)"}, table="target", cache=cache
    )
    assert native_timestamp_storage_unrestricted(
        first, {"value": "TIMESTAMP(9)"}, table="target", cache=cache
    )
    assert len(first.queries) == 1
    second = MetadataConnection("iceberg")
    assert not native_timestamp_storage_unrestricted(
        second,
        {"value": "TIMESTAMP(9)"},
        table="target",
        cache=cache,
        properties={"format_version": 3},
    )
    assert second.opened == second.closed


def test_unrestricted_metadata_failure_requires_checkpoint_and_preserves_cancellation():
    scope = SqlCancellationScope()

    class FailedMetadataConnection:
        catalog = "alias"
        schema = "sandbox"

        def cursor(self):
            message = "metadata unavailable"
            raise OSError(message)

    assert not native_timestamp_storage_unrestricted(
        FailedMetadataConnection(), {"value": "TIMESTAMP(9)"}, table="target", cache={}
    )

    class CancelledMetadataConnection:
        catalog = "alias"
        schema = "sandbox"

        def cursor(self):
            scope.request_cancel()
            message = "driver cancelled"
            raise OSError(message)

    with activate_cancellation_scope(scope), pytest.raises(AsyncSqlCancelled):
        native_timestamp_storage_unrestricted(
            CancelledMetadataConnection(), {"value": "TIMESTAMP(9)"}, table="target", cache={}
        )


def test_inrange_planned_metadata_failure_is_closed_and_preserves_cancellation():
    class FailedMetadataConnection(MetadataConnection):
        def cursor(self):
            message = "metadata unavailable"
            raise OSError(message)

    connection = FailedMetadataConnection()
    with pytest.raises(OSError, match="metadata unavailable"):
        guard({"value": "TIMESTAMP(9)"}, connection=connection)
    assert connection.queries == []
    scope = SqlCancellationScope()

    class CancelledMetadataConnection(MetadataConnection):
        def cursor(self):
            scope.request_cancel()
            message = "driver cancelled"
            raise OSError(message)

    with activate_cancellation_scope(scope), pytest.raises(AsyncSqlCancelled):
        guard({"value": "TIMESTAMP(9)"}, connection=CancelledMetadataConnection())
