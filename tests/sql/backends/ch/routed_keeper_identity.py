"""Routed Keeper certification uses actual server identities across query permutations."""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any

import pytest
from analytics_toolkit import sql
from analytics_toolkit.sql.backends.ch import replication_identity as probe
from analytics_toolkit.sql.backends.ch.outage_topology import Host
from analytics_toolkit.sql.execution.backend_options import backend_operation

from tests._support.paths import REPO_ROOT
from tests.sql._support.outage import Client, ProgrammingError, Result


@pytest.fixture
def capture() -> Any:
    path = REPO_ROOT / "tests/sql/_support/keeper_observer_run200.json"
    return json.loads(path.read_text())["capture"]


def _scope(capture: Any) -> Any:
    return SimpleNamespace(
        cluster="core",
        client=None,
        probe_settings={},
        observed_instances={
            int(position): tuple(identity)
            for position, identity in capture["expected_identity_map"].items()
        },
    )


@pytest.mark.parametrize(
    ("server", "port"),
    [
        ("00000000-0000-0000-0000-000000000000", 9000),
        ("5663bda8-44bd-4659-9b09-c3e572998f79", 0),
        ("5663bda8-44bd-4659-9b09-c3e572998f79", 65536),
    ],
)
def test_observer_identity_requires_live_uuid_and_native_port(server, port):
    with pytest.raises(sql.ClickHouseClusterTopologyError, match="identity"):
        probe._server_identity(server, port)


def test_identified_replica_metadata_cannot_omit_identity_columns(capture, monkeypatch):
    monkeypatch.setattr(
        probe, "query_rows", lambda *_args, **_kwargs: [(1, "/path", "replica", 0, 0, "default")]
    )
    with pytest.raises(sql.ClickHouseClusterTopologyError, match="Incomplete identified"):
        probe.replica_metadata(_scope(capture), "db", "events")


@pytest.mark.parametrize(
    ("value", "owner"),
    [("UUID_'invalid'", 123), ("UUID_'5663bda8-44bd-4659-9b09-c3e572998f79'", "invalid")],
)
def test_active_lease_requires_parseable_uuid_and_session(value, owner):
    with pytest.raises(sql.ClickHouseClusterTopologyError, match="Malformed Keeper"):
        probe._lease([(value, owner)], "5663bda8-44bd-4659-9b09-c3e572998f79")


def test_direct_transport_failure_keeps_ordinary_retry_eligibility(capture, monkeypatch):
    failure = OSError("unavailable")

    def unavailable(*_args, **_kwargs):
        raise failure

    monkeypatch.setattr(probe, "host_connection", unavailable)
    peers = [Host(1, 1, 1, "a", 9440), Host(2, 1, 2, "b", 9440)]
    with pytest.raises(OSError, match="unavailable") as caught:
        probe._certify_direct(
            _scope(capture), peers, {1: capture["replica"], 2: capture["replica"]}
        )
    assert caught.value is failure
    probe._certify_direct(_scope(capture), peers[:1], {})


@pytest.mark.parametrize("direct", [False, True])
def test_keeper_namespace_is_required_for_every_selected_observer(capture, direct):
    peers = [Host(1, 1, 1, "a", 9440), Host(2, 1, 2, "b", 9440)]
    rows = {1: capture["replica"][:5], 2: capture["replica"][:5]}
    certify = probe._certify_direct if direct else probe._keeper_observers
    with pytest.raises(sql.ClickHouseClusterTopologyError, match="actual Keeper namespace"):
        certify(_scope(capture), peers, rows)


def test_run200_captured_rows_certify_actual_replica_owner(capture: Any, monkeypatch: Any) -> None:
    scope = _scope(capture)
    statements = []

    def rows(_client: Any, statement: str, **_kwargs: Any) -> Any:
        statements.append(statement)
        return capture["raw_rows"]

    monkeypatch.setattr(probe, "query_rows", rows)
    # Independently identified replica metadata belongs to B (canonical member 2).
    # Its actual captured lease is B on both observers; neither row is modified.
    result = probe._routed_leases(
        scope,
        Host(2, 1, 2, "peer-b", 9440),
        capture["replica"],
        capture["keeper"],
        set(scope.observed_instances.values()),
    )
    assert statements == [capture["sql"]]
    assert result == [(scope.observed_instances[2][0], capture["raw_rows"][0][4])] * 2
    assert capture["failure_kind"] == {
        "duplicate_position": False,
        "uuid_or_port_mismatch": True,
    }


@pytest.mark.parametrize("fault", ["duplicate", "unknown", "wrong_port", "bad_uuid", "bad_port"])
def test_routed_observer_identity_faults_fail_closed(
    capture: Any, monkeypatch: Any, fault: str
) -> None:
    scope = _scope(capture)
    rows = [list(row) for row in capture["raw_rows"]]
    if fault == "duplicate":
        rows[1][1:3] = rows[0][1:3]
    elif fault == "unknown":
        rows[0][1] = "00000000-0000-0000-0000-000000000001"
    elif fault == "wrong_port":
        rows[0][2] = 9440
    elif fault == "bad_uuid":
        rows[0][1] = "not-a-uuid"
    else:
        rows[0][2] = 9000.5
    monkeypatch.setattr(probe, "query_rows", lambda *_args, **_kwargs: rows)
    with pytest.raises(sql.ClickHouseClusterTopologyError, match="identity"):
        probe._routed_leases(
            scope,
            Host(2, 1, 2, "peer-b", 9440),
            capture["replica"],
            capture["keeper"],
            set(scope.observed_instances.values()),
        )


def test_missing_observer_requires_direct_proof(capture: Any, monkeypatch: Any) -> None:
    scope = _scope(capture)
    monkeypatch.setattr(probe, "query_rows", lambda *_args, **_kwargs: capture["raw_rows"][:1])
    assert (
        probe._routed_leases(
            scope,
            Host(2, 1, 2, "peer-b", 9440),
            capture["replica"],
            capture["keeper"],
            set(scope.observed_instances.values()),
        )
        is None
    )


def test_routed_proof_recovery_probe_does_not_mark_live_operation_for_retention(
    capture, monkeypatch
):
    def denied(*_args, **_kwargs):
        message = "Code: 497. DB::Exception: SELECT denied for routed view (ACCESS_DENIED)"
        raise ProgrammingError(message)

    monkeypatch.setattr(probe, "query_rows", denied)
    with backend_operation() as state:
        state.live_submitted = True
        assert probe._routed_rows(_scope(capture), "SELECT 1", text_columns=()) is None
        assert state.preserve_recovery is False


def test_query_ordinals_do_not_define_observer_uniqueness(capture: Any, monkeypatch: Any) -> None:
    scope = _scope(capture)
    rows = [(1, *row[1:]) for row in capture["raw_rows"]]
    monkeypatch.setattr(probe, "query_rows", lambda *_args, **_kwargs: rows)
    result = probe._routed_leases(
        scope,
        Host(2, 1, 2, "peer-b", 9440),
        capture["replica"],
        capture["keeper"],
        set(scope.observed_instances.values()),
    )
    assert result is not None
    assert len(result) == 2


def test_known_unselected_observers_are_not_counted_as_selected(
    capture: Any, monkeypatch: Any
) -> None:
    scope = _scope(capture)
    monkeypatch.setattr(probe, "query_rows", lambda *_args, **_kwargs: capture["raw_rows"])
    result = probe._routed_leases(
        scope,
        Host(2, 1, 2, "peer-b", 9440),
        capture["replica"],
        capture["keeper"],
        {scope.observed_instances[2]},
    )
    assert result == [(scope.observed_instances[2][0], capture["raw_rows"][0][4])]


@pytest.mark.parametrize("fault", ["short_row", "duplicate_expected", "unknown_expected"])
def test_incomplete_or_ambiguous_observer_contract_fails_closed(
    capture: Any, monkeypatch: Any, fault: str
) -> None:
    scope = _scope(capture)
    observers = set(scope.observed_instances.values())
    rows = capture["raw_rows"]
    if fault == "short_row":
        rows = [rows[0][:-1]]
    elif fault == "duplicate_expected":
        scope.observed_instances[1] = scope.observed_instances[2]
    else:
        observers.add(("00000000-0000-0000-0000-000000000001", 9000))
    monkeypatch.setattr(probe, "query_rows", lambda *_args, **_kwargs: rows)
    with pytest.raises(sql.ClickHouseClusterTopologyError, match=r"identity|identities|metadata"):
        probe._routed_leases(
            scope,
            Host(2, 1, 2, "peer-b", 9440),
            capture["replica"],
            capture["keeper"],
            observers,
        )


@pytest.mark.parametrize("driver", ["http", "native"])
@pytest.mark.parametrize("operation", ["read", "async_execute"])
def test_public_operation_keeps_gateway_with_independently_permuted_probe_ordinals(
    outage: Any, monkeypatch: Any, driver: str, operation: str
) -> None:
    cluster, configure = outage
    configure(driver=driver)
    cluster.members = [(1, 1, "h1", 9000), (1, 2, "h2", 9000)]
    cluster.tables.clear()
    cluster.seed(replicated=True)
    for host in cluster.hosts:
        cluster.tables[(host, "db.events_shard")].rows = [(9,)]
    original = Client.query
    probes = []

    def query(client: Any, statement: str, **kwargs: Any) -> Any:
        result = original(client, statement, **kwargs)
        if "replica_server_uuid" in statement or "observer_uuid" in statement:
            probes.append(statement)
            rows = [tuple(row) for row in result.result_rows]
            # Change only query-local ordinals, never identities or lease payloads.
            # Replica and Keeper queries have independent permutations.
            if "replica_server_uuid" in statement or len(probes) % 2:
                rows = [(3 - row[0], *row[1:]) for row in rows]
            return Result(rows, result.column_names, result.column_types)
        return result

    def no_direct(*_args: Any, **_kwargs: Any) -> Any:
        pytest.fail("A complete routed proof must not open direct per-host HTTP/TCP probes")

    monkeypatch.setattr(Client, "query", query)
    monkeypatch.setattr(probe, "host_connection", no_direct)
    if operation == "read":
        assert sql.read("ch", "SELECT id FROM db.events", retry_cnt=1).id.tolist() == [9]
    else:
        sql.async_sql(
            [
                {
                    "name": "rebuild",
                    "type": "execute",
                    "db_key": "ch",
                    "query": "INSERT INTO db.events VALUES (10)",
                    "query_label": "keeper_regression",
                }
            ],
            concurrency=4,
        )
        assert any(
            (10,) in cluster.tables[(host, "db.events_shard")].rows for host in cluster.hosts
        )
    assert any("replica_server_uuid" in statement for statement in probes)
    assert any("observer_uuid" in statement for statement in probes)


@pytest.mark.parametrize("fault", ["duplicate", "unknown", "missing"])
def test_replica_metadata_identity_faults_block_before_data(
    outage: Any, monkeypatch: Any, fault: str
) -> None:
    cluster, _configure = outage
    cluster.members = [(1, 1, "h1", 9000), (1, 2, "h2", 9000)]
    cluster.tables.clear()
    cluster.seed(replicated=True)
    original = Client.query

    def query(client: Any, statement: str, **kwargs: Any) -> Any:
        result = original(client, statement, **kwargs)
        if "replica_server_uuid" not in statement:
            return result
        rows = [list(row) for row in result.result_rows]
        if fault == "duplicate":
            rows[1][-2:] = rows[0][-2:]
        elif fault == "unknown":
            rows[0][-2] = "00000000-0000-0000-0000-000000000001"
        else:
            rows.pop()
        return Result(rows, result.column_names, result.column_types)

    monkeypatch.setattr(Client, "query", query)
    with pytest.raises(sql.ClickHouseClusterTopologyError, match=r"identity|replica metadata"):
        sql.read("ch", "SELECT id FROM db.events", retry_cnt=1)
    assert not cluster.selected_reads


@pytest.mark.parametrize("fault", ["missing", "denied", "metadata-denied"])
def test_incomplete_routed_proof_still_requires_complete_direct_proof(
    outage: Any, monkeypatch: Any, fault: str
) -> None:
    cluster, _configure = outage
    cluster.members = [(1, 1, "h1", 9000), (1, 2, "h2", 9000)]
    cluster.tables.clear()
    cluster.seed(replicated=True)
    original = Client.query

    def query(client: Any, statement: str, **kwargs: Any) -> Any:
        routed = "clusterAllReplicas" in statement
        if routed and "replica_server_uuid" in statement and fault == "metadata-denied":
            message = "SELECT denied for routed replica metadata"
            raise ProgrammingError(message)
        if routed and "observer_uuid" in statement:
            if fault != "missing":
                message = "SELECT denied for routed view"
                raise ProgrammingError(message)
            return Result([])
        return original(client, statement, **kwargs)

    monkeypatch.setattr(Client, "query", query)
    assert sql.read("ch", "SELECT id FROM db.events", retry_cnt=1).id.tolist() == [1]
    assert any("observer_uuid" in q and "clusterAllReplicas" not in q for q in cluster.queries)
    if fault == "metadata-denied":
        assert any(
            "replica_server_uuid" in q and "clusterAllReplicas" not in q for q in cluster.queries
        )


def test_misrouted_direct_keeper_observer_never_counts_as_another_peer(outage, monkeypatch):
    cluster, _configure = outage
    cluster.members = [(1, 1, "h1", 9000), (1, 2, "h2", 9000)]
    cluster.tables.clear()
    cluster.seed(replicated=True)
    original = Client.query
    first_identity = None

    def query(client, statement, **kwargs):
        nonlocal first_identity
        if "observer_uuid" not in statement:
            return original(client, statement, **kwargs)
        if "clusterAllReplicas" in statement:
            return Result([])
        result = original(client, statement, **kwargs)
        actual = result.result_rows[0]
        if client.host == "h2":
            # Keep the lease owner's proof, but return h1 as the responding server.
            assert first_identity is not None
            return Result([(*first_identity, *actual[2:])])
        first_identity = actual[:2]
        return result

    monkeypatch.setattr(Client, "query", query)
    with pytest.raises(sql.ClickHouseClusterTopologyError, match="unexpected observer identity"):
        sql.read("ch", "SELECT id FROM db.events", retry_cnt=1)
    assert not cluster.selected_reads


@pytest.mark.parametrize("fault", ["invalid-utf8", "cancelled"])
def test_invalid_routed_replication_evidence_never_falls_back(outage, monkeypatch, fault):
    cluster, _configure = outage
    cluster.members = [(1, 1, "h1", 9000), (1, 2, "h2", 9000)]
    cluster.tables.clear()
    cluster.seed(replicated=True)
    original = Client.query

    def query(client, statement, **kwargs):
        if "observer_uuid" not in statement:
            return original(client, statement, **kwargs)
        assert "clusterAllReplicas" in statement
        if fault == "cancelled":
            message = "Code: 394. DB::Exception: Query was cancelled (QUERY_WAS_CANCELLED)"
            raise ProgrammingError(message)
        result = original(client, statement, **kwargs)
        row = result.result_rows[0]
        return Result([(row[0], b"\xff", *row[2:])])

    monkeypatch.setattr(Client, "query", query)
    with pytest.raises((sql.ClickHouseClusterTopologyError, ProgrammingError)):
        sql.read("ch", "SELECT id FROM db.events", retry_cnt=1)
    assert not cluster.selected_reads
