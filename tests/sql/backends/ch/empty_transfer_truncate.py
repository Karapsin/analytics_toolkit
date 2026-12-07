"""Empty transfer truncation retains verified ClickHouse storage and full schemas."""

from __future__ import annotations

import warnings
from copy import deepcopy

import pytest
from analytics_toolkit import sql
from analytics_toolkit.sql.backends import get_backend_adapter
from analytics_toolkit.sql.backends.ch.reconfigure_ddl import parse_create_table
from analytics_toolkit.sql.backends.finalization_outcome import capture_finalization_outcome
from analytics_toolkit.sql.connection.errors import InvalidSqlInputError
from analytics_toolkit.sql.dml.transfer.flow import finalize
from analytics_toolkit.sql.dml.transfer.runtime.models import (
    TransferConnectionRefs,
    TransferStageState,
)

from tests.sql._support.ch_lifecycle import install_external_facade, install_lifecycle
from tests.sql._support.row_batches import make_progress_options


def _empty_transfer(  # noqa: PLR0913 -- independent target identity and existing-stage fixture axes.
    monkeypatch, connection, table, *, cluster, only_shard=False, staged=False
):
    options = make_progress_options(
        to_db_key="ch",
        to_db_backend="ch",
        target_table=table,
        write_mode="truncate_insert",
        replace_target_table=True,
        ch_cluster=cluster,
        ch_only_shard=only_shard,
        ch_retry_per_host_drops=False,
        query_label="empty-exact-target",
    )
    state = TransferStageState(
        target_exists=True,
        target_existed_at_start=True,
        source_columns=["id"],
        stage_column_types={"id": "UInt64"},
        stage_table="owned_empty_stage" if staged else None,
        stage_table_created=staged,
        stage_table_candidates=["owned_empty_stage"] if staged else [],
    )
    requests, roles = [], []
    adapter = get_backend_adapter("ch")
    actual = adapter.apply_target_write_mode

    def observe(request):
        requests.append(request)
        return actual(request)

    def forbidden(*_args, **_kwargs):
        pytest.fail("Empty truncate must not create a stage or replace the live target")

    monkeypatch.setitem(vars(adapter), "apply_target_write_mode", observe)
    monkeypatch.setattr(finalize, "create_stage_table", forbidden)
    monkeypatch.setattr(finalize, "_finalize_target_once", forbidden)

    def runner(role, operation):
        roles.append(role)
        return operation({"connection": connection})

    def invoke():
        finalize.finalize_empty_transfer(
            options, TransferConnectionRefs(), state, target_connection_runner=runner
        )

    return options, state, requests, roles, invoke


def _rich_layout(state, *, pair):
    columns = "id UInt64, defaulted UInt64 DEFAULT 7 COMMENT 'retained default'"
    physical = parse_create_table(
        f"CREATE TABLE analytics.events_shard ({columns}) ENGINE=MergeTree ORDER BY id",
        "analytics.events_shard",
    )
    local = parse_create_table(
        f"CREATE TABLE analytics.events ({columns}) ENGINE=MergeTree ORDER BY id",
        "analytics.events",
    )
    facade = parse_create_table(
        f"CREATE TABLE analytics.events ({columns}) "
        "ENGINE=Distributed('storage','analytics','events_shard',rand())",
        "analytics.events",
    )
    for host in (state.coordinator, state.remote):
        state.host_tables[host].pop("analytics.events", None)
        state.host_tables[host].pop("analytics.events_shard", None)
    state._create(state.coordinator, local, [(91, 7)])
    state._create(state.coordinator, physical, [(92, 7)])
    state._create(state.remote, physical, [(1, 7), (2, 7)])
    state._create(state.remote, facade if pair else local, [] if pair else [(93, 7)])
    state.created.clear()


@pytest.mark.parametrize("driver", ["http", "native"])
@pytest.mark.parametrize("pair", [False, True], ids=["local", "remote-pair"])
@pytest.mark.parametrize("staged", [False, True], ids=["no-stage", "existing-stage"])
def test_empty_truncate_retains_full_defaulted_schema_and_unrelated_homonyms(
    monkeypatch, write_sql_connections, driver, pair, staged
):
    fixture = install_lifecycle(
        monkeypatch,
        write_sql_connections,
        driver=driver,
        cluster_routing={"cluster": "storage"} if pair else None,
    )
    _rich_layout(fixture, pair=pair)
    before = fixture.snapshot()
    connection = sql.get_sql_connection("ch")
    options, state, requests, roles, invoke = _empty_transfer(
        monkeypatch,
        connection,
        "analytics.events",
        cluster="storage",
        only_shard=not pair,
        staged=staged,
    )
    try:
        with capture_finalization_outcome() as outcome:
            invoke()
        assert options.final_target_rows == outcome.final_target_rows == 0
    finally:
        connection.close()
    expected = deepcopy(before)
    host = fixture.remote if pair else fixture.coordinator
    table = "analytics.events_shard" if pair else "analytics.events"
    expected[host][table]["rows"] = []
    assert fixture.snapshot() == expected
    assert fixture.rows(host, "analytics.events") == []
    assert fixture.created == []
    assert fixture.inserts == []
    assert roles == ["finalize_target"]
    assert len(requests) == 1
    request = requests[0]
    assert request.connection is connection
    assert request.connection_key == request.connection_label == "ch"
    assert request.ch_cluster == "storage"
    assert request.ch_only_shard is (not pair)
    assert request.query_label == "empty-exact-target"
    assert request.ch_retry_per_host_drops is False
    assert request.write_mode == "truncate_insert"
    assert request.target_exists is True
    assert state.stage_table_candidates == (["owned_empty_stage"] if staged else [])
    assert state.stage_table_created is staged
    assert state.first_non_empty_batch is None
    assert all("TRUNCATE TABLE" in statement for statement in fixture.commands)
    assert fixture.opened
    assert all(raw.close_calls == 1 for raw in fixture.opened)


@pytest.mark.parametrize("driver", ["http", "native"])
def test_empty_truncate_refuses_external_storage_without_mutation(
    monkeypatch, write_sql_connections, driver
):
    fixture = install_lifecycle(monkeypatch, write_sql_connections, driver=driver)
    install_external_facade(fixture)
    before = fixture.snapshot()
    connection = sql.get_sql_connection("ch")
    options, _state, _requests, _roles, invoke = _empty_transfer(
        monkeypatch, connection, "analytics.events", cluster="storage"
    )
    try:
        with capture_finalization_outcome() as outcome, pytest.raises(
            InvalidSqlInputError, match="externally owned"
        ):
            invoke()
        assert options.final_target_rows is None
        assert outcome.final_target_rows is None
    finally:
        connection.close()
    assert fixture.snapshot() == before
    assert fixture.commands == []
    assert fixture.created == []


@pytest.mark.parametrize("driver", ["http", "native"])
@pytest.mark.parametrize("policy", ["stop", "healthy_shards"])
def test_empty_truncate_refuses_unavailable_execution_host_before_mutation(
    monkeypatch, outage, driver, policy
):
    fixture, configure = outage
    configure(driver=driver, ch_unavailable_shards=policy)
    fixture.alive.remove("h2")
    before = deepcopy(fixture.tables)
    connection = sql.get_sql_connection("ch")
    options, _state, _requests, _roles, invoke = _empty_transfer(
        monkeypatch, connection, "db.events", cluster="core"
    )
    try:
        with warnings.catch_warnings(record=True) as reported:
            warnings.simplefilter("always", sql.ClickHouseDegradedClusterWarning)
            with capture_finalization_outcome() as outcome, pytest.raises(
                sql.ClickHouseClusterUnavailableError
            ):
                invoke()
        assert all(
            issubclass(item.category, sql.ClickHouseDegradedClusterWarning) for item in reported
        )
        assert options.final_target_rows is None
        assert outcome.final_target_rows is None
    finally:
        connection.close()
    assert fixture.tables == before
    assert fixture.commands == []
