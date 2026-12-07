"""Certify common live replication state through cross-peer Keeper visibility."""

from __future__ import annotations

from numbers import Integral
from typing import TYPE_CHECKING, Any, NoReturn
from uuid import UUID

from analytics_toolkit.sql.connection.errors import ClickHouseClusterTopologyError

from .dialect import sql_string_literal
from .metadata_values import metadata_text
from .outage_hosts import host_connection
from .outage_topology import query_rows
from .retry import classify_error

if TYPE_CHECKING:
    from .outage_topology import ClusterScope, Host

_LEASE_FIELDS = 2
_MIN_PEERS = 2
_REPLICA_FIELDS = 6
_IDENTIFIED_REPLICA_FIELDS = 8
_ROUTED_LEASE_FIELDS = 5
_DIRECT_LEASE_FIELDS = 4
_MAX_TCP_PORT = 65535
_ROUTED_PROOF_UNAVAILABLE = {
    46,
    47,
    48,
    60,
    62,
    80,
    291,
    497,
    "FEATURE_NOT_SUPPORTED",
    "INSUFFICIENT_PRIVILEGE",
    "FUNCTION_NOT_FOUND",
}


def _server_identity(server: Any, port: Any) -> tuple[str, int]:
    message = "Malformed observed Keeper server instance identity."
    if isinstance(port, bool) or not isinstance(port, (Integral, str)):
        raise ClickHouseClusterTopologyError(message)
    try:
        identity = UUID(metadata_text(server))
        native_port = int(port)
    except (TypeError, ValueError) as exc:
        raise ClickHouseClusterTopologyError(message) from exc
    if not identity.int or not 0 < native_port <= _MAX_TCP_PORT:
        raise ClickHouseClusterTopologyError(message)
    return str(identity), native_port


def _known_instances(scope: ClusterScope) -> dict[tuple[str, int], int]:
    instances = {
        _server_identity(*identity): position
        for position, identity in scope.observed_instances.items()
    }
    if len(instances) != len(scope.observed_instances):
        message = "Duplicate expected Keeper server instance identities."
        raise ClickHouseClusterTopologyError(message)
    return instances


def replica_metadata(
    scope: ClusterScope, database: str, relation: str, *, selected: list[Host] | None = None
) -> dict[int, Any]:
    """Associate replica metadata with the initial instance snapshot, not query ordinals."""
    inner = (
        "SELECT zookeeper_path, replica_name, is_readonly, is_session_expired, "  # noqa: S608 - metadata identifiers rendered as escaped literals.
        "zookeeper_name, toString(serverUUID()) AS replica_server_uuid, "
        "tcpPort() AS replica_server_port FROM system.replicas "
        f"WHERE database = {sql_string_literal(database)} "
        f"AND table = {sql_string_literal(relation)}"
    )
    statement = (
        "SELECT _shard_num, zookeeper_path, replica_name, is_readonly, is_session_expired, "  # noqa: S608 - escaped cluster name and metadata literals.
        "zookeeper_name, replica_server_uuid, replica_server_port "
        f"FROM clusterAllReplicas({sql_string_literal(scope.cluster)}, view({inner}))"
    )
    rows = _routed_rows(scope, statement, text_columns=(1, 2, 5, 6))
    if rows is None:
        return _direct_replica_metadata(scope, inner, selected)
    known = _known_instances(scope)
    result: dict[int, Any] = {}
    for row in rows:
        if len(row) != _IDENTIFIED_REPLICA_FIELDS:
            message = "Incomplete identified replica metadata."
            raise ClickHouseClusterTopologyError(message)
        identity = _server_identity(row[6], row[7])
        position = known.get(identity)
        if position is None or position in result:
            message = "Unknown or duplicate replica server instance identity."
            raise ClickHouseClusterTopologyError(message)
        result[position] = (position, *row[1:])
    return result


def _routed_rows(
    scope: ClusterScope, statement: str, *, text_columns: tuple[int, ...]
) -> list[Any] | None:
    try:
        return query_rows(
            scope.client, statement, settings=scope.probe_settings, text_columns=text_columns
        )
    except ClickHouseClusterTopologyError:
        # Malformed evidence is not a capability failure.
        raise
    except Exception as exc:
        decision = classify_error(exc)
        if decision is not None:
            if decision[1] == "clickhouse_access" or decision[2] in _ROUTED_PROOF_UNAVAILABLE:
                return None
        elif isinstance(exc, PermissionError) or (
            type(exc).__name__ == "ProgrammingError" and "denied" in str(exc).lower()
        ):
            return None
        raise


def _require_observer(scope: ClusterScope, observer: Host, server: Any, port: Any) -> None:
    expected = _server_identity(*scope.observed_instances[observer.position])
    if _server_identity(server, port) != expected:
        message = "Direct Keeper probe reached an unexpected observer identity."
        raise ClickHouseClusterTopologyError(message)


def _direct_replica_metadata(
    scope: ClusterScope, statement: str, selected: list[Host] | None
) -> dict[int, Any]:
    observers = scope.reachable if selected is None else selected
    return {
        observer.position: _direct_replica_row(scope, statement, observer) for observer in observers
    }


def _direct_replica_row(scope: ClusterScope, statement: str, observer: Host) -> Any:
    try:
        with host_connection(scope, observer) as connection:
            rows = query_rows(
                connection, statement, settings=scope.probe_settings, text_columns=(0, 1, 4, 5)
            )
    except ClickHouseClusterTopologyError:
        raise
    except Exception as exc:  # noqa: BLE001 - classify only errors from the direct probe.
        _raise_probe_error(exc)
    if len(rows) != 1 or len(rows[0]) != _IDENTIFIED_REPLICA_FIELDS - 1:
        message = "Incomplete direct replica metadata."
        raise ClickHouseClusterTopologyError(message)
    _require_observer(scope, observer, *rows[0][-2:])
    return (observer.position, *rows[0])


def require_replica_layout(selected: list[Host], replica_rows: dict[int, Any], table: str) -> None:
    """Validate structural replica identities before comparing live leases."""
    paths: dict[str, int] = {}
    shard_paths: dict[int, str] = {}
    names: set[tuple[str, str]] = set()
    for host in selected:
        row = replica_rows.get(host.position)
        if row is None:
            message = f"Missing replica metadata for {table}."
            raise ClickHouseClusterTopologyError(message)
        path, replica = str(row[1]), str(row[2])
        if (
            (path in paths and paths[path] != host.shard)
            or (host.shard in shard_paths and shard_paths[host.shard] != path)
            or (path, replica) in names
        ):
            message = f"Unsafe replica identities for {table}."
            raise ClickHouseClusterTopologyError(message)
        paths[path] = host.shard
        shard_paths[host.shard] = path
        names.add((path, replica))


def _lease(rows: list[Any], expected_server: str) -> tuple[str, int]:
    if len(rows) != 1 or len(rows[0]) != _LEASE_FIELDS:
        message = "Incomplete Keeper replication lease metadata."
        raise ClickHouseClusterTopologyError(message)
    value, owner = rows[0]
    value = metadata_text(value)
    if not value.startswith("UUID_'") or not value.endswith("'"):
        message = "Cannot verify the Keeper replica's active server identity."
        raise ClickHouseClusterTopologyError(message)
    if isinstance(owner, bool) or not isinstance(owner, (Integral, str)):
        message = "Malformed Keeper replication lease session identity."
        raise ClickHouseClusterTopologyError(message)
    try:
        server = str(UUID(value[6:-1]))
        session = int(owner)
    except (TypeError, ValueError) as exc:
        message = "Malformed Keeper replication lease identity."
        raise ClickHouseClusterTopologyError(message) from exc
    if server != expected_server or session == 0:
        message = "Keeper replication lease does not belong to the observed server instance."
        raise ClickHouseClusterTopologyError(message)
    return server, session


def _raise_probe_error(exc: Exception) -> NoReturn:
    from analytics_toolkit.sql.dml.transfer.runtime.retry import (  # noqa: PLC0415 - backend initialization cycle.
        is_non_retryable_sql_error,
    )

    permission_failure = isinstance(exc, PermissionError) or "denied" in str(exc).lower()
    if not permission_failure and not is_non_retryable_sql_error(exc):
        # A transport failure remains eligible for the operation's ordinary
        # retry with a fresh coordinator and complete proof.
        raise exc
    message = (
        "Cannot certify shared Keeper replication identity. Ensure each selected "
        "host can read its actual replica namespace through system.zookeeper."
    )
    raise ClickHouseClusterTopologyError(message) from exc


def _certify_direct(
    scope: ClusterScope, selected: list[Host], replica_rows: dict[int, Any]
) -> None:
    """Require every selected peer to observe each actual replica's same live lease.

    ReplicatedMergeTree writes its server UUID into the ephemeral `is_active`
    node. A shared path string or auxiliary Keeper alias alone proves no common
    coordination domain. Single selected replicas need no deduplication proof.
    """
    groups: dict[int, list[Host]] = {}
    for host in selected:
        groups.setdefault(host.shard, []).append(host)
    for peers in groups.values():
        if len(peers) < _MIN_PEERS:
            continue
        reference: dict[int, tuple[str, int]] | None = None
        for observer in peers:
            row = replica_rows[observer.position]
            if len(row) < _REPLICA_FIELDS:
                message = "Cannot certify the replica's actual Keeper namespace."
                raise ClickHouseClusterTopologyError(message)
            keeper = metadata_text(row[5])
            observed: dict[int, tuple[str, int]] = {}
            try:
                with host_connection(scope, observer) as connection:
                    for member in peers:
                        replica = replica_rows[member.position]
                        rows = query_rows(
                            connection,
                            _keeper_lease_query(replica, keeper),
                            settings=scope.probe_settings,
                            text_columns=(0, 2),
                        )
                        observed[member.position] = _direct_lease(scope, observer, member, rows)
            except ClickHouseClusterTopologyError:
                raise
            except Exception as exc:  # noqa: BLE001 - classify backend errors while retaining transient replay.
                _raise_probe_error(exc)
            if reference is not None and observed != reference:
                message = "Selected replicas do not share the same live Keeper replication leases."
                raise ClickHouseClusterTopologyError(message)
            reference = observed


def _direct_lease(
    scope: ClusterScope, observer: Host, member: Host, rows: list[Any]
) -> tuple[str, int]:
    if len(rows) != 1 or len(rows[0]) != _DIRECT_LEASE_FIELDS:
        message = "Incomplete Keeper replication lease metadata."
        raise ClickHouseClusterTopologyError(message)
    server, port, value, owner = rows[0]
    _require_observer(scope, observer, server, port)
    return _lease([(value, owner)], scope.observed_instances[member.position][0])


def _keeper_lease_query(replica: Any, keeper: str) -> str:
    path = f"{str(replica[1]).rstrip('/')}/replicas/{replica[2]}"
    return (
        "SELECT toString(serverUUID()) AS observer_uuid, tcpPort() AS observer_port, "  # noqa: S608 - metadata rendered as escaped literals.
        "value, ephemeralOwner FROM system.zookeeper "
        f"WHERE path = {sql_string_literal(path)} AND name = 'is_active' "
        f"AND zookeeperName = {sql_string_literal(keeper)}"
    )


def _routed_leases(
    scope: ClusterScope,
    member: Host,
    replica: Any,
    keeper: str,
    observers: set[tuple[str, int]],
) -> list[tuple[str, int]] | None:
    # The view evaluates observer identity and Keeper namespace on each remote.
    # Its _shard_num is diagnostic only; it can differ from earlier probes.
    inner = _keeper_lease_query(replica, keeper)
    statement = (
        "SELECT _shard_num, observer_uuid, observer_port, value, ephemeralOwner "  # noqa: S608 - escaped cluster name and metadata literals.
        f"FROM clusterAllReplicas({sql_string_literal(scope.cluster)}, view({inner}))"
    )
    rows = _routed_rows(scope, statement, text_columns=(1, 3))
    if rows is None:
        return None
    known = _known_instances(scope)
    if not observers <= known.keys():
        message = "Unknown expected Keeper observer identity."
        raise ClickHouseClusterTopologyError(message)
    leases: dict[tuple[str, int], tuple[str, int]] = {}
    for row in rows:
        if len(row) != _ROUTED_LEASE_FIELDS:
            message = "Incomplete routed Keeper observer metadata."
            raise ClickHouseClusterTopologyError(message)
        _ordinal, server, port, value, owner = row
        identity = _server_identity(server, port)
        if identity not in known:
            message = "Routed Keeper probe returned an unknown observer identity."
            raise ClickHouseClusterTopologyError(message)
        if identity not in observers:
            continue
        if identity in leases:
            message = "Routed Keeper probe returned a duplicate observer identity."
            raise ClickHouseClusterTopologyError(message)
        leases[identity] = _lease([(value, owner)], scope.observed_instances[member.position][0])
    return list(leases.values()) if leases.keys() == observers else None


def _keeper_observers(
    scope: ClusterScope, peers: list[Host], replica_rows: dict[int, Any]
) -> dict[str, set[tuple[str, int]]]:
    observers: dict[str, set[tuple[str, int]]] = {}
    for peer in peers:
        row = replica_rows[peer.position]
        if len(row) < _REPLICA_FIELDS:
            message = "Cannot certify the replica's actual Keeper namespace."
            raise ClickHouseClusterTopologyError(message)
        identity = _server_identity(*scope.observed_instances[peer.position])
        observers.setdefault(metadata_text(row[5]), set()).add(identity)
    return observers


def _certify_routed(scope: ClusterScope, peers: list[Host], replica_rows: dict[int, Any]) -> bool:
    observers = _keeper_observers(scope, peers, replica_rows)
    for member in peers:
        leases: list[tuple[str, int]] = []
        for keeper, identities in observers.items():
            result = _routed_leases(
                scope, member, replica_rows[member.position], keeper, identities
            )
            if result is None:
                return False
            leases.extend(result)
        if len(set(leases)) != 1:
            message = "Selected replicas do not share the same live Keeper replication leases."
            raise ClickHouseClusterTopologyError(message)
    return True


def certify_replication_identity(
    scope: ClusterScope, selected: list[Host], replica_rows: dict[int, Any]
) -> None:
    """Prove shared live leases through stable observer identities via the gateway."""
    groups: dict[int, list[Host]] = {}
    for host in selected:
        groups.setdefault(host.shard, []).append(host)
    for peers in groups.values():
        if len(peers) >= _MIN_PEERS and not _certify_routed(scope, peers, replica_rows):
            _certify_direct(scope, peers, replica_rows)
