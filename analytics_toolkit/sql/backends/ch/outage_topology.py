"""Bounded, initiator-side topology probes for ClickHouse outage policies."""

from __future__ import annotations

import sys
import warnings
from contextlib import suppress
from dataclasses import dataclass
from html import escape
from importlib import import_module
from typing import Any
from uuid import UUID

from analytics_toolkit.general.logging import _diagnostics_are_private
from analytics_toolkit.sql.connection.errors import (
    ClickHouseClusterTopologyError,
    ClickHouseClusterUnavailableError,
    ClickHouseDegradedClusterWarning,
)
from analytics_toolkit.sql.execution.backend_options import (
    BackendOperationState,
    current_backend_query_label,
)
from analytics_toolkit.sql.execution.labels import apply_query_label

from .availability import optional_cluster, warn_optional_availability
from .dialect import sql_string_literal
from .managed_routing import _ClusterObject, _normalized_definition, _resolve_cluster_name
from .metadata_values import decode_metadata_rows

_PROBE_FIELDS = 4
_HOST_FIELDS = 4
_TABLE_FIELDS = 5
_MAX_TCP_PORT = 65535
_NO_REMOTE_SHARD_AVAILABLE = 519

PROBE_SETTINGS = {
    "skip_unavailable_shards": 1,
    "connect_timeout_with_failover_ms": 1000,
    "connections_with_failover_max_tries": 1,
    "max_execution_time": 5,
    "send_timeout": 5,
    "receive_timeout": 5,
}
EXECUTION_SETTINGS = (
    "distributed_foreground_insert",
    "async_insert",
    "insert_shard_id",
    "parallel_distributed_insert_select",
    "optimize_skip_unused_shards",
    "optimize_distributed_group_by_sharding_key",
    "distributed_ddl_task_timeout",
    "distributed_ddl_output_mode",
)


@dataclass(frozen=True)
class Host:
    position: int
    shard: int
    replica: int
    name: str
    port: int
    is_local: bool = False

    @property
    def identity(self) -> str:
        return f"{self.name}:{self.port} (shard {self.shard}, replica {self.replica})"


@dataclass(frozen=True)
class TableObject:
    host: Host
    engine: str
    engine_full: str
    create_sql: str
    uuid: str


def query_rows(
    client: Any,
    sql: str,
    *,
    settings: dict[str, Any] | None = None,
    text_columns: tuple[int, ...] = (),
) -> list[Any]:
    sql = apply_query_label(sql, current_backend_query_label())
    result = client.query(sql, **({"settings": settings} if settings is not None else {}))
    return decode_metadata_rows(list(result.result_rows), text_columns)


def _probe_hosts(client: Any, cluster_literal: str, settings: dict[str, Any]) -> list[Any]:
    try:
        return query_rows(
            client,
            "SELECT _shard_num, hostName(), toString(serverUUID()), tcpPort() "  # noqa: S608 - escaped literals or parsed SQL identifiers
            f"FROM clusterAllReplicas({cluster_literal}, system, one)",
            settings=settings,
            text_columns=(1, 2),
        )
    except Exception as exc:
        http_exceptions = sys.modules.get("clickhouse_connect.driver.exceptions")
        if isinstance(exc, getattr(http_exceptions, "DatabaseError", ())):
            message = str(exc)
            unavailable = (
                f"Code: {_NO_REMOTE_SHARD_AVAILABLE}." in message.partition("\n")[0]
                and "(NO_REMOTE_SHARD_AVAILABLE)" in message
            )
        else:
            unavailable = (
                type(exc).__module__ == "clickhouse_driver.errors"
                and type(exc).__name__ == "ServerException"
                and getattr(exc, "code", None) == _NO_REMOTE_SHARD_AVAILABLE
            )
        if not unavailable:
            raise
        # The server may fail to infer the probe's schema when every host is down.
        return []


def _probe_settings(client: Any) -> tuple[dict[str, Any], dict[str, tuple[str, bool]]]:
    """Negotiate internal timeouts without relaxing required shard semantics."""
    mode = "skip_unavailable_shards_mode"
    names = ", ".join(
        sql_string_literal(name) for name in [*PROBE_SETTINGS, *EXECUTION_SETTINGS, mode]
    )
    rows = query_rows(
        client,
        f"SELECT name, value, readonly FROM system.settings WHERE name IN ({names})",  # noqa: S608 - fixed setting names escaped as SQL literals
        text_columns=(0, 1),
    )
    available = {str(name): (str(value), bool(int(readonly))) for name, value, readonly in rows}
    required: dict[str, Any] = {"skip_unavailable_shards": 1}
    if mode in available:
        required[mode] = "unavailable_or_table_missing"
    settings: dict[str, Any] = {}
    for name, desired in {**PROBE_SETTINGS, **required}.items():
        current = available.get(name)
        if name in required:
            if current is None or (current[1] and current[0] != str(desired)):
                msg = (
                    f"Cluster probes require setting {name!r}={desired!r}; "
                    "the server profile forbids it."
                )
                raise ClickHouseClusterTopologyError(msg)
            # Inherit matching immutable values: older HTTP drivers reject even
            # redundant readonly overrides.
            if not current[1]:
                settings[name] = desired
        elif current is not None and not current[1]:
            settings[name] = desired
    return settings, available


def execution_settings(
    scopes: Any, supplied: dict[str, Any], required: dict[str, Any]
) -> dict[str, Any]:
    """Reject immutable execution conflicts and inherit matching profile values."""
    result = dict(supplied)
    for scope in scopes:
        for name, desired in required.items():
            current = scope.setting_metadata.get(name)
            if current is None:
                msg = f"Operation requires unavailable setting {name!r}={desired!r}."
                raise ClickHouseClusterTopologyError(msg)
            if not current[1]:
                continue
            if current[0] != str(desired):
                msg = (
                    f"Operation requires setting {name!r}={desired!r}; "
                    f"the server profile locks it to {current[0]!r}."
                )
                raise ClickHouseClusterTopologyError(msg)
            result.pop(name, None)
    return result


def warn_degraded(
    state: BackendOperationState,
    config: Any,
    status: dict[str, Any],
    action: str,
) -> None:
    key = (
        config.connection_key,
        status["cluster"],
        status.get("table"),
        action,
        tuple(status["excluded_hosts"]),
    )
    with state.lock:
        if key in state.warned:
            return
        state.warned.add(key)
        state.observed_partial = True
        state.incomplete_aliases.add(config.connection_key)
        if _diagnostics_are_private():
            return
        state.resources.setdefault("completion_callbacks", {})[config.connection_key] = (
            lambda success: _completion_banner(state, config.connection_key, succeeded=success)
        )
    message = (
        "!!! CLICKHOUSE AD HOC / DEGRADED MODE !!!\n"
        f"Alias: {config.connection_key}; cluster: {status['cluster']}; action: {action}\n"
        f"Table: {status.get('table') or '(cluster)'}\n"
        f"Using {len(status['selected_hosts'])}/{len(status['expected_hosts'])} hosts. "
        f"Selected shards: {status['selected_shards']}; "
        f"selected hosts: {', '.join(status['selected_hosts']) or '(none)'}. "
        f"Excluded: {', '.join(status['excluded_hosts']) or '(none)'}\n"
        "READS MAY BE INCOMPLETE. WRITES USE ONLY THE SELECTED HEALTHY SHARDS.\n"
        "No historical data is moved. No DDL is queued for excluded hosts."
    )
    red = bool(getattr(sys.stderr, "isatty", lambda: False)())
    sys.stderr.write(("\033[1;31m" if red else "") + message + ("\033[0m" if red else "") + "\n")
    # Notebook presentation is optional; the stderr banner is always emitted.
    shell = sys.modules.get("IPython")
    get_shell = getattr(shell, "get_ipython", None)
    if get_shell is not None and get_shell() is not None:
        display = import_module("IPython.display")
        display.display(
            display.HTML(
                '<pre style="color:#c00;font-size:1.25em;font-weight:bold;'
                'border:4px solid #c00;padding:1em">' + escape(message) + "</pre>"
            )
        )
    warnings.warn(message, ClickHouseDegradedClusterWarning, stacklevel=3)


def _completion_banner(state: BackendOperationState, alias: str, *, succeeded: bool) -> None:
    entries = [item for item in state.statuses.values() if item["alias"] == alias]
    excluded = sorted({host for item in entries for host in item["excluded_hosts"]})
    message = (
        "!!! CLICKHOUSE AD HOC OPERATION " + ("FINISHED" if succeeded else "STOPPED") + " !!!\n"
        f"Alias: {alias}; excluded hosts observed: {', '.join(excluded) or '(none)'}\n"
        f"Complete operation coverage: {not state.partial}. "
        f"Recovery artifacts retained: {state.preserve_recovery}."
    )
    # Sink failures after an acknowledged write must not turn it into a retryable error.
    with suppress(OSError):
        red = bool(getattr(sys.stderr, "isatty", lambda: False)())
        sys.stderr.write(
            ("\033[1;31m" if red else "") + message + ("\033[0m" if red else "") + "\n"
        )


class ClusterScope:
    def __init__(
        self, client: Any, config: Any, cluster: str, state: BackendOperationState, policy: str
    ) -> None:
        self.client = client
        self.config = config
        self.state = state
        self.policy = policy
        self.cluster = _resolve_cluster_name(client, cluster)
        literal = sql_string_literal(self.cluster)
        rows = query_rows(
            client,
            "SELECT shard_num, replica_num, host_name, port, is_local FROM system.clusters "  # noqa: S608 - escaped literals or parsed SQL identifiers
            f"WHERE cluster = {literal} ORDER BY shard_num, replica_num",
            text_columns=(2,),
        )
        try:
            self.hosts = [
                Host(
                    i + 1,
                    int(row[0]),
                    int(row[1]),
                    str(row[2]),
                    int(row[3]),
                    bool(row[4]) if len(row) > _HOST_FIELDS else str(row[2]) == config.host,
                )
                for i, row in enumerate(rows)
            ]
        except (IndexError, TypeError, ValueError) as exc:
            msg = "Incomplete configured cluster membership."
            raise ClickHouseClusterTopologyError(msg) from exc
        identities = {(host.shard, host.replica) for host in self.hosts}
        endpoints = {(host.name, host.port) for host in self.hosts}
        if (
            not self.hosts
            or len(identities) != len(self.hosts)
            or len(endpoints) != len(self.hosts)
        ):
            msg = f"Cluster {self.cluster!r} has no unique hosts."
            raise ClickHouseClusterTopologyError(msg)
        self.probe_settings, self.setting_metadata = _probe_settings(client)
        reached = _probe_hosts(client, literal, self.probe_settings)
        try:
            positions = [int(row[0]) for row in reached]
            if any(len(row) < _PROBE_FIELDS or not row[1] for row in reached):
                msg = "Incomplete cluster reachability response."
                raise ClickHouseClusterTopologyError(msg)
            self.observed_instances = {
                int(row[0]): (str(UUID(str(row[2]))), int(row[3])) for row in reached
            }
            if any(
                not UUID(server).int or not 0 < port <= _MAX_TCP_PORT
                for server, port in self.observed_instances.values()
            ):
                msg = "Incomplete observed server instance identity."
                raise ClickHouseClusterTopologyError(msg)
        except (IndexError, TypeError, ValueError) as exc:
            msg = "Incomplete cluster reachability response."
            raise ClickHouseClusterTopologyError(msg) from exc
        if len(set(positions)) != len(positions) or any(
            position < 1 or position > len(self.hosts) for position in positions
        ):
            msg = "Unexpected cluster probe positions."
            raise ClickHouseClusterTopologyError(msg)
        if len(set(self.observed_instances.values())) != len(self.observed_instances):
            msg = "Configured cluster endpoints resolve to one server instance more than once."
            raise ClickHouseClusterTopologyError(msg)
        self.reachable = [host for host in self.hosts if host.position in positions]
        if not self.reachable and not self.availability_optional:
            msg = f"No hosts of {self.cluster!r} are reachable."
            raise ClickHouseClusterUnavailableError(msg)

    @property
    def availability_optional(self) -> bool:
        return optional_cluster(self)

    def record(
        self,
        selected: list[Host],
        table: str | None = None,
        *,
        coverage_intent: str = "physical_hosts",
    ) -> dict[str, Any]:
        chosen = {host.position for host in selected}
        status = {
            "alias": self.config.connection_key,
            "cluster": self.cluster,
            "table": table,
            "policy": self.policy,
            "coverage_intent": coverage_intent,
            "host_coverage_complete": len(selected) == len(self.hosts),
            "logical_coverage_complete": {host.shard for host in selected}
            == {host.shard for host in self.hosts},
            "complete": (
                {host.shard for host in selected} == {host.shard for host in self.hosts}
                if coverage_intent == "logical_shards"
                else len(selected) == len(self.hosts)
            ),
            "expected_hosts": [host.identity for host in self.hosts],
            "selected_hosts": [host.identity for host in selected],
            "excluded_hosts": [host.identity for host in self.hosts if host.position not in chosen],
            "expected_shards": sorted({host.shard for host in self.hosts}),
            "selected_shards": sorted({host.shard for host in selected}),
            "excluded_shards": sorted(
                {host.shard for host in self.hosts} - {host.shard for host in selected}
            ),
        }
        with self.state.lock:
            self.state.statuses[(self.config.connection_key, f"{self.cluster}:{table or ''}")] = (
                status
            )
        return status

    def require_all(self, selected: list[Host], reason: str) -> None:
        if len(selected) != len(self.hosts):
            missing = [host.identity for host in self.hosts if host not in selected]
            msg = (
                f"{reason}: cluster {self.cluster!r} is incomplete; "
                f"excluded: {', '.join(missing)}. "
                "Use ch_unavailable_shards='healthy_shards' only for explicit ad hoc work."
            )
            raise ClickHouseClusterUnavailableError(msg)

    def require_available(self, selected: list[Host], reason: str) -> None:
        """Deployment availability may be advisory; selected data coverage is not."""
        if self.availability_optional:
            warn_optional_availability(self, reason)
        else:
            self.require_all(selected, reason)

    def objects(self, database: str, table: str) -> list[TableObject]:
        if not self.reachable:
            return []
        sql = (
            "SELECT _shard_num, engine, engine_full, create_table_query, toString(uuid) "  # noqa: S608 - escaped literals or parsed SQL identifiers
            f"FROM clusterAllReplicas({sql_string_literal(self.cluster)}, system, tables) "
            f"WHERE database = {sql_string_literal(database)} "
            f"AND name = {sql_string_literal(table)}"
        )
        rows = query_rows(self.client, sql, settings=self.probe_settings, text_columns=(1, 2, 3, 4))
        objects: list[TableObject] = []
        for row in rows:
            if len(row) < _TABLE_FIELDS:
                msg = f"Incomplete metadata for {database}.{table}."
                raise ClickHouseClusterTopologyError(msg)
            position = int(row[0])
            if position < 1 or position > len(self.hosts):
                msg = "Unexpected table metadata position."
                raise ClickHouseClusterTopologyError(msg)
            objects.append(TableObject(self.hosts[position - 1], *(str(item) for item in row[1:5])))
        if len({item.host.position for item in objects}) != len(objects):
            msg = "Duplicate table metadata positions."
            raise ClickHouseClusterTopologyError(msg)
        definitions = {
            _normalized_definition(
                _ClusterObject(
                    item.host.identity,
                    item.engine,
                    item.engine_full,
                    item.create_sql,
                    item.uuid,
                )
            )
            for item in objects
        }
        if len(definitions) > 1:
            msg = f"Conflicting schema for {database}.{table}."
            raise ClickHouseClusterTopologyError(msg)
        return objects

    def _require_ready_replicas(self, selected: list[Host], table: str) -> None:
        ready_shards = {host.shard for host in selected}
        if all(host in selected or host.shard not in ready_shards for host in self.reachable):
            return
        status = self.record(selected, table)
        if self.policy == "healthy_shards":
            warn_degraded(self.state, self.config, status, "blocked table-missing replica")
        msg = (
            f"Reachable replicas are missing {table}; cluster routing cannot safely "
            "select only table-ready replicas. Reconcile their schemas before retrying."
        )
        raise ClickHouseClusterUnavailableError(msg)

    def usable(
        self,
        objects: list[TableObject],
        table: str,
        *,
        write: bool = False,
        identity: tuple[str, str] | None = None,
        coverage_intent: str | None = None,
    ) -> list[Host]:
        if not objects:
            msg = f"No table-ready hosts for {table}."
            raise ClickHouseClusterUnavailableError(msg)
        if identity is None:
            # Compatibility for exported internal callers. Internal paths pass components.
            from .routing import _parse_table_name  # noqa: PLC0415

            identifier = _parse_table_name(table)
            identity = (identifier.db, identifier.name)
        database, relation = identity
        selected = [item.host for item in objects if item.host in self.reachable]
        replicated = objects[0].engine.lower().startswith(("replicated", "shared"))
        if replicated:
            self._require_ready_replicas(selected, table)
            # Shared engines have different coordination metadata.
            if objects[0].engine.lower().startswith("replicated"):
                from .replication_identity import (  # noqa: PLC0415
                    replica_metadata,
                    require_replica_layout,
                )

                by_position = replica_metadata(self, database, relation, selected=selected)
                require_replica_layout(selected, by_position, table)
                usable = [
                    host
                    for host in selected
                    if not (
                        bool(by_position[host.position][4])
                        or (write and bool(by_position[host.position][3]))
                    )
                ]
                if usable != selected:
                    msg = (
                        f"No usable route for {table}: a reachable replica has unhealthy "
                        "replication metadata; cluster routing cannot exclude it safely."
                    )
                    raise ClickHouseClusterUnavailableError(msg)
                from .replication_identity import certify_replication_identity  # noqa: PLC0415

                certify_replication_identity(self, selected, by_position)
        if not selected:
            msg = f"No usable hosts for {table}."
            raise ClickHouseClusterUnavailableError(msg)
        intent = coverage_intent or ("logical_shards" if replicated else "physical_hosts")
        status = self.record(selected, table, coverage_intent=intent)
        if self.policy == "stop":
            expected_shards = {host.shard for host in self.hosts}
            if intent != "logical_shards" or {host.shard for host in selected} != expected_shards:
                self.require_all(selected, f"Table {table}")
        elif not status["complete"]:
            warn_degraded(self.state, self.config, status, "append" if write else "read")
        return selected
