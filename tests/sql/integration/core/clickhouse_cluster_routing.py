from __future__ import annotations

import os
import uuid
from typing import TYPE_CHECKING

import pandas as pd
import pytest
from analytics_toolkit import sql
from analytics_toolkit.sql.dml.transfer.flow.stage_identity import (
    resolve_destination_identity,
)

from tests.sql.integration._support.identity import resource_name

if TYPE_CHECKING:
    from tests.sql.integration._support.resources import ResourceRegistry

pytestmark = [pytest.mark.integration, pytest.mark.integration_core]


def _table(suffix: str) -> str:
    run_id = os.environ.get("SQL_INTEGRATION_RUN_ID", uuid.uuid4().hex[:8])
    test_id = os.environ.get("SQL_INTEGRATION_TEST_ID", "manual")
    return f"integration.{resource_name(run_id, test_id, suffix)}"


@pytest.mark.sql_scenario("clickhouse.cluster_routing.transports")
def test_clickhouse_cluster_routing_http_and_native(
    resource_registry: ResourceRegistry,
) -> None:
    for alias in ("ch_routed", "ch_routed_native"):
        table = resource_registry.table(
            "ch",
            _table(alias),
            ch_cluster="integration_cluster",
        )
        assert (
            sql.load_df(
                alias,
                table,
                pd.DataFrame({"id": [3, 4]}),
                write_mode="replace",
                order_by="id",
                ch_only_shard=True,
            )
            == 2
        )
        sql.execute(alias, f"INSERT INTO {table} VALUES (1), (2)")

        rows = sql.read(alias, f"SELECT id FROM {table} ORDER BY id")
        assert rows["id"].tolist() == [1, 2, 3, 4]


@pytest.mark.sql_scenario("clickhouse.cluster_routing.transfer_replicas")
def test_clickhouse_cluster_routed_transfer_across_replicas(
    resource_registry: ResourceRegistry,
) -> None:
    source = resource_registry.table(
        "trino_values",
        f"iceberg.{_table('replica_source')}",
    )
    expected = pd.DataFrame(
        {
            "id": list(range(12)),
            "payload": [f"row-{index}" for index in range(12)],
        }
    )
    assert sql.load_df("trino_values", source, expected, write_mode="replace") == 12

    for alias in ("ch_routed_replicas", "ch_routed_replicas_native"):
        target = resource_registry.table(
            alias,
            _table(alias),
            ch_cluster="integration_replicated_cluster",
        )
        assert (
            sql.transfer(
                "trino_values",
                alias,
                from_table=source,
                to_table=target,
                write_mode="replace",
                batch_size=2,
                adaptive_batch_size=False,
                target_rows_per_second=False,
                concurrency=3,
                retry_cnt=1,
                full_retry_cnt=1,
                table_schema={"id": "Int64", "payload": "String"},
            )
            == 12
        )

        sql.execute(
            alias,
            f"INSERT INTO {target} (id, payload) VALUES (12, 'row-12'), (13, 'row-13')",
        )
        expected_with_insert = pd.concat(
            [
                expected,
                pd.DataFrame(
                    {
                        "id": [12, 13],
                        "payload": ["row-12", "row-13"],
                    }
                ),
            ],
            ignore_index=True,
        )

        actual = sql.read(alias, f"SELECT id, payload FROM {target} ORDER BY id")
        assert actual.to_dict("records") == expected_with_insert.to_dict("records")

        reverse_target = resource_registry.table(
            "trino_values",
            f"iceberg.{_table(f'{alias}_reverse')}",
        )
        assert (
            sql.transfer(
                alias,
                "trino_values",
                from_table=target,
                to_table=reverse_target,
                write_mode="replace",
                batch_size=2,
                adaptive_batch_size=False,
                target_rows_per_second=False,
                transfer_keys="id",
                transfer_key_values=list(range(14)),
                read_concurrency=3,
                write_concurrency=2,
                retry_cnt=1,
                full_retry_cnt=1,
            )
            == 14
        )
        reverse_actual = sql.read(
            "trino_values",
            f"SELECT id, payload FROM {reverse_target} ORDER BY id",
        )
        assert reverse_actual.to_dict("records") == expected_with_insert.to_dict("records")

        stage_prefix = resolve_destination_identity(target, "ch").hash_prefix
        source_stage_prefix = resolve_destination_identity(reverse_target, "trino").hash_prefix
        remaining = sql.read(
            alias,
            "SELECT count() AS stage_count "
            "FROM clusterAllReplicas("
            "'integration_replicated_cluster', system, tables) "
            "WHERE database = 'integration' "
            f"AND (name LIKE '{stage_prefix}__%' "
            f"OR name LIKE '{source_stage_prefix}__%')",
        )
        assert int(remaining.iloc[0, 0]) == 0


@pytest.mark.sql_scenario("clickhouse.cluster_routing.safe_replace_empty")
def test_clickhouse_cluster_routed_replace_rebuilds_schema_and_handles_empty_source(
    resource_registry: ResourceRegistry,
) -> None:
    source = resource_registry.table(
        "trino_values",
        f"iceberg.{_table('replace_source')}",
    )
    source_rows = pd.DataFrame(
        {
            "id": [10, 20],
            "payload": ["new-a", "new-b"],
            "offer_code": ["A", "B"],
        }
    )
    assert sql.load_df("trino_values", source, source_rows, write_mode="replace") == 2

    for alias in ("ch_routed_replicas", "ch_routed_replicas_native"):
        target = resource_registry.table(
            alias,
            _table(f"{alias}_replace"),
            ch_cluster="integration_replicated_cluster",
        )
        assert (
            sql.load_df(
                alias,
                target,
                pd.DataFrame({"id": [1], "legacy_value": ["old"]}),
                write_mode="replace",
                table_schema={"id": "Int64", "legacy_value": "String"},
                order_by="id",
            )
            == 1
        )
        assert (
            sql.load_df(
                alias,
                target,
                source_rows,
                write_mode="replace",
                table_schema={
                    "id": "Int64",
                    "payload": "String",
                    "offer_code": "String",
                },
                order_by="id",
            )
            == 2
        )
        actual = sql.read(
            alias,
            f"SELECT id, payload, offer_code FROM {target} ORDER BY id",
        )
        assert actual.to_dict("records") == source_rows.to_dict("records")

        assert (
            sql.transfer(
                "trino_values",
                alias,
                from_sql=(f"SELECT id, payload, offer_code FROM {source} WHERE 1 = 0"),
                to_table=target,
                table_schema={
                    "id": "Int64",
                    "payload": "String",
                    "offer_code": "String",
                },
                retry_cnt=1,
                full_retry_cnt=1,
            )
            == 0
        )
        empty = sql.read(alias, f"SELECT count() AS row_count FROM {target}")
        assert int(empty.iloc[0, 0]) == 0

        database, relation = target.split(".", maxsplit=1)
        artifacts = sql.read(
            alias,
            "SELECT count() AS artifact_count FROM clusterAllReplicas("
            "'integration_replicated_cluster', system, tables) "
            f"WHERE database = '{database}' "
            f"AND (startsWith(name, '{relation}__replace_') "
            f"OR startsWith(name, '{relation}__backup_') "
            f"OR startsWith(name, '{relation}_shard__replace_') "
            f"OR startsWith(name, '{relation}_shard__backup_'))",
        )
        assert int(artifacts.iloc[0, 0]) == 0

        # A zero-row truncate must retain the existing physical/facade pair,
        # including columns omitted from the incoming projection and their DDL.
        assert (
            sql.load_df(
                alias,
                target,
                source_rows,
                write_mode="replace",
                table_schema={"id": "Int64", "payload": "String", "offer_code": "String"},
                partition_by="id % 2",
                order_by="id",
            )
            == 2
        )
        _add_column_omitted_from_empty_transfer(target)
        metadata_query = (
            "SELECT hostName() AS host, name, toString(uuid) AS uuid, create_table_query "
            "FROM clusterAllReplicas('integration_replicated_cluster', system, tables) "
            f"WHERE database = '{database}' AND name IN ('{relation}', '{relation}_shard') "
            "ORDER BY host, name"
        )
        before = sql.read(alias, metadata_query).to_dict("records")
        assert len(before) == 4
        assert len({row["host"] for row in before}) == 2
        assert {row["name"] for row in before} == {relation, f"{relation}_shard"}
        assert all("retained_value" in row["create_table_query"] for row in before)
        assert all("DEFAULT 'retained'" in row["create_table_query"] for row in before)
        assert all(
            "preserve empty truncate column metadata" in row["create_table_query"] for row in before
        )
        assert all(
            "PARTITION BY" in row["create_table_query"]
            for row in before
            if row["name"].endswith("_shard")
        )
        assert (
            sql.transfer(
                "trino_values",
                alias,
                from_sql=f"SELECT id, payload, offer_code FROM {source} WHERE 1 = 0",
                to_table=target,
                write_mode="truncate_insert",
                table_schema={"id": "Int64", "payload": "String", "offer_code": "String"},
                retry_cnt=1,
                full_retry_cnt=1,
            )
            == 0
        )
        assert sql.read(alias, metadata_query).to_dict("records") == before
        info = sql.table_info(alias, target, include_row_count=True)
        assert info.exists
        assert info.row_count == 0
        assert info.columns["retained_value"] == "Nullable(String)"
        physical_rows = sql.read(
            alias,
            "SELECT count() FROM clusterAllReplicas("
            f"'integration_replicated_cluster', '{database}', '{relation}_shard')",
        )
        assert int(physical_rows.iloc[0, 0]) == 0


def _add_column_omitted_from_empty_transfer(target: str) -> None:
    # Fixture setup uses the direct alias while the two definitions are briefly
    # different. Routed operations on the seeded pair still verify both layouts.
    for table in (f"{target}_shard", target):
        sql.execute(
            "ch",
            f"ALTER TABLE {table} ON CLUSTER integration_replicated_cluster "
            "ADD COLUMN IF NOT EXISTS retained_value Nullable(String) DEFAULT 'retained' "
            "COMMENT 'preserve empty truncate column metadata'",
            retry_cnt=1,
        )


@pytest.mark.sql_scenario("clickhouse.cluster_routing.incomplete_pair_fallback")
def test_clickhouse_cluster_routing_falls_back_for_incomplete_managed_pair(
    resource_registry: ResourceRegistry,
) -> None:
    for alias in ("ch_routed_replicas", "ch_routed_replicas_native"):
        target = _table(f"{alias}_incomplete")
        database, relation = target.split(".", maxsplit=1)
        shard = f"{database}.{relation}_shard"
        resource_registry.table("ch", shard)
        resource_registry.table("ch", target)

        sql.execute(
            "ch",
            f"CREATE TABLE {shard} (id Int64) ENGINE = MergeTree ORDER BY id",
        )
        sql.execute(
            "ch",
            f"CREATE TABLE {target} (id Int64) "
            "ENGINE = Distributed("
            f"'integration_cluster', '{database}', '{relation}_shard', rand())",
        )

        coverage = sql.read(
            "ch",
            "SELECT count() AS replica_count "
            "FROM clusterAllReplicas("
            "'integration_replicated_cluster', system, tables) "
            f"WHERE database = '{database}' AND name = '{relation}_shard'",
        )
        assert int(coverage.iloc[0, 0]) == 1

        sql.execute(alias, f"INSERT INTO {target} (id) VALUES (1), (2)")
        assert (
            sql.load_df(
                alias,
                target,
                pd.DataFrame({"id": [3, 4]}),
                write_mode="append",
            )
            == 2
        )

        actual = sql.read(alias, f"SELECT id FROM {target} ORDER BY id")
        assert actual["id"].tolist() == [1, 2, 3, 4]
