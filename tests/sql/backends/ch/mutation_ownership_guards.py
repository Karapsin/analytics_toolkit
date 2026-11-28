"""No mutation may borrow a missing, foreign, or incomplete storage certificate."""

from types import SimpleNamespace
from uuid import UUID

import pytest
from analytics_toolkit.sql.backends.ch import (
    created_resources,
    drop_layout,
    reconfigure_facade_scope,
)
from analytics_toolkit.sql.backends.ch import replacement_cutover as cutover
from analytics_toolkit.sql.backends.ch import upsert_guard as upsert
from analytics_toolkit.sql.backends.ch.dialect import ClickHouseDialect
from analytics_toolkit.sql.connection.errors import InvalidSqlInputError
from analytics_toolkit.sql.ddl.creation_resources import (
    CreatedResourceChangedError,
    CreatedTableResource,
    CreationScope,
)
from sqlglot import exp, parse_one


@pytest.mark.parametrize("key", [None, "gp"])
def test_created_clickhouse_resource_cannot_use_a_missing_or_foreign_connection(key):
    with pytest.raises(CreatedResourceChangedError, match="Retaining acknowledged"):
        created_resources._configuration(CreatedTableResource("db.t", "ch", connection_key=key))


@pytest.mark.parametrize("identity", ["not-a-uuid", "00000000-0000-0000-0000-000000000000"])
def test_invalid_submitted_generation_never_becomes_a_cleanup_certificate(identity):
    create = parse_one(
        f"CREATE TABLE db.t UUID '{identity}' (id UInt8) ENGINE = Memory", read=ClickHouseDialect
    )
    assert created_resources._submitted_generation(create) is None


@pytest.mark.parametrize("rows", [[], [(0, 1)], [(2,)], [(0,), (1,)]])
def test_coordinator_mirror_requires_unambiguous_absence(monkeypatch, rows):
    monkeypatch.setattr(reconfigure_facade_scope, "read_rows", lambda *_args: rows)
    with pytest.raises(CreatedResourceChangedError, match="mirror absence"):
        created_resources.prepare_coordinator_mirror(
            object(), "CREATE TABLE IF NOT EXISTS db.t (id UInt8) ENGINE = Memory"
        )


def test_seeded_generation_is_added_even_when_create_has_no_properties(monkeypatch):
    monkeypatch.setattr(created_resources, "_atomic_database", lambda *_args: True)
    sql, resource = created_resources.prepare_created_table(
        object(), "CREATE TABLE db.t (id UInt8)", CreatedTableResource("db.t", "ch")
    )
    assert isinstance(resource.certificate, created_resources.SubmittedGeneration)
    assert resource.certificate.uuid.int
    assert str(resource.certificate.uuid) in sql


def test_host_cleanup_requires_an_endpoint_and_verified_generation():
    resource = CreatedTableResource("db.t", "ch", scope=CreationScope("host"))
    cleanup = created_resources._cleanup_connection(object(), resource)
    with pytest.raises(CreatedResourceChangedError, match="Retaining acknowledged"), cleanup:
        pytest.fail("Missing host endpoint must not yield a cleanup connection")
    with pytest.raises(CreatedResourceChangedError):
        created_resources.require_created_resource(object(), resource)
    with pytest.raises(CreatedResourceChangedError):
        created_resources.drop_created_resource(object(), object(), resource)
    with pytest.raises(CreatedResourceChangedError):
        created_resources.require_created_drop_plan(SimpleNamespace(resources=()), resource)


def test_post_ack_capture_failure_retains_the_table_without_adopting_a_homonym():
    resource = CreatedTableResource(
        "db.t", "ch", certificate=created_resources.SubmittedGeneration(UUID(int=1))
    )
    retained = created_resources.capture_created_resource(object(), resource)
    assert retained.name == resource.name
    assert retained.certificate is None


@pytest.mark.parametrize(
    "sql", ["SELECT 1", "DROP TABLE db.t", "RENAME TABLE db.a TO db.b, db.c TO db.d"]
)
def test_cutover_permission_requires_one_exact_transition(sql):
    with pytest.raises(InvalidSqlInputError, match="one static EXCHANGE or RENAME"):
        cutover._parse_transition(object(), sql)


def test_cutover_cannot_use_dynamic_clusters_or_unqualified_tables():
    with pytest.raises(InvalidSqlInputError, match="static execution cluster"):
        cutover._cluster(object(), "concat('co', 're')")
    with pytest.raises(InvalidSqlInputError, match="qualified table names"):
        cutover._table(exp.to_table("unqualified"), None)


def test_absent_replacement_or_occupied_destination_blocks_cutover(monkeypatch):
    monkeypatch.setattr(drop_layout, "inspect_resource", lambda *_args, **_kwargs: None)
    with pytest.raises(InvalidSqlInputError, match="replacement resource is absent"):
        cutover.CutoverResources(object(), [], [("db.stage", None)], [])
    owner = cutover.CutoverResources(
        object(), [], [], [("RENAME TABLE db.a TO db.b", "RENAME TABLE db.b TO db.a")]
    )
    unrelated_step = owner.step("RENAME TABLE db.c TO db.d")
    with pytest.raises(InvalidSqlInputError, match="outside the certified"), unrelated_step:
        pytest.fail("An unrelated transition must not enter the permission scope")
    with pytest.raises(InvalidSqlInputError, match="no complete generation transition"):
        owner.acknowledge("RENAME TABLE db.a TO db.b")
    monkeypatch.setattr(drop_layout, "inspect_resource", lambda *_args, **_kwargs: object())
    with pytest.raises(InvalidSqlInputError, match="no longer vacant"):
        owner.require()


def test_upsert_payload_cannot_change_the_prepared_target(monkeypatch):
    target = SimpleNamespace(
        layout=SimpleNamespace(logical_table="db.facade", physical_table="db.storage")
    )
    monkeypatch.setattr(upsert, "bound_upsert_target", lambda _connection: target)
    with pytest.raises(InvalidSqlInputError, match="different ClickHouse target"):
        upsert.require_upsert_target(object(), "another")
    with pytest.raises(InvalidSqlInputError, match="complete native database/table"):
        upsert._parts("unqualified")
    with pytest.raises(InvalidSqlInputError, match="live Keeper group"):
        upsert._require_logical_group(object(), target)


@pytest.mark.parametrize("state", [None, {}])
def test_partition_preparation_requires_run_binding_and_partition_column(monkeypatch, state):
    monkeypatch.setattr(upsert, "current_upsert_state", lambda _connection: state)
    with pytest.raises(
        InvalidSqlInputError, match=r"run-owned target binding|logical partition column"
    ):
        upsert.prepare_upsert_target(object(), object(), "db.t", partition_column=None)


@pytest.mark.parametrize("resource", [None, SimpleNamespace(table_identities=[(1, UUID(int=0))])])
def test_upsert_requires_an_independent_nonzero_native_table_generation(monkeypatch, resource):
    monkeypatch.setattr(drop_layout, "inspect_resource", lambda *_args, **_kwargs: resource)
    with pytest.raises(InvalidSqlInputError, match="native table generation"):
        upsert._resource(object(), "db.t", None, "physical")


@pytest.mark.parametrize(
    "rows", [[], [("invalid", 0, 0, 0, 0)], [(1, 0, 0, 0)], [(1, 1, 0, 0, 0)], [(2, 0, 0, 0, 0)]]
)
def test_replica_snapshot_requires_complete_empty_queues(monkeypatch, rows):
    monkeypatch.setattr(reconfigure_facade_scope, "read_rows", lambda *_args: rows)
    target = SimpleNamespace(
        layout=SimpleNamespace(physical_table="db.t", shard_on_cluster=None),
        physical=SimpleNamespace(scope=None),
    )
    with pytest.raises(InvalidSqlInputError, match="snapshot is incomplete"):
        upsert._require_empty_replica_queues(object(), target)


def test_unscoped_create_acknowledgement_does_not_claim_an_owned_resource():
    sql = "CREATE TABLE db.t (id UInt8) ENGINE = Memory"
    create = parse_one(sql, read=ClickHouseDialect)
    assert created_resources._submitted_generation(create) is None
    host = SimpleNamespace(name="peer", port=9440)
    assert created_resources.report_host_created(object(), sql, host) is False
