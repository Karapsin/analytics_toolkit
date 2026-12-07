"""Resolve physical routes and eligible insertion shards for one operation."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, cast

from sqlglot import exp, parse_one
from sqlglot.optimizer.scope import traverse_scope

from analytics_toolkit.sql.backends.transfer_stage import is_transfer_stage_identifier
from analytics_toolkit.sql.connection.ddl_defaults import _MISSING
from analytics_toolkit.sql.connection.errors import (
    ClickHouseClusterTopologyError,
    ClickHouseClusterUnavailableError,
)

from .cluster_functions import cluster_arguments
from .dialect import sql_string_literal
from .managed_routing import ManagedTableRoute
from .metadata import extract_clickhouse_distributed_shard_table, extract_clickhouse_function_args
from .outage_context import (
    INSERT_KEY,
    LOGICAL_STATISTICS,
    PUBLISHED_ROW_COUNT,
    STATISTICS_TARGETS,
    WRITING,
)
from .outage_ddl import provision_missing
from .outage_topology import ClusterScope, Host, TableObject, query_rows, warn_degraded
from .routing import ChClusterRouting, _RoutingClickHouse

if TYPE_CHECKING:
    from analytics_toolkit.sql.execution.backend_options import BackendOperationState


_DISTRIBUTED_KEY_ARGUMENTS = 4


def configured_cluster(config: Any) -> str | None:
    routing = getattr(config, "cluster_routing", None)
    if routing is not None:
        return str(routing.cluster)
    defaults = getattr(config, "ddl_defaults", None)
    regular = getattr(defaults, "regular", None)
    distributed = getattr(regular, "distributed", None)
    value = getattr(distributed, "cluster", None)
    return value if isinstance(value, str) and value else None


def private_table(name: str) -> bool:
    return is_transfer_stage_identifier(name) or "__replace_" in name or "__stage__" in name


def _native_tables(statement: exp.Expr) -> list[exp.Table]:
    if isinstance(statement, exp.Insert):
        target = statement.this.this if isinstance(statement.this, exp.Schema) else statement.this
        return [target] if isinstance(target, exp.Table) else []
    if isinstance(statement, exp.Query):
        return [
            table
            for scope in traverse_scope(statement) or []
            for table in scope.tables
            if table.db or table.name not in scope.cte_sources
        ]
    if isinstance(statement, exp.Describe):
        return list(statement.find_all(exp.Table))
    return []


class OutageSession:
    def __init__(
        self, client: Any, config: Any, state: BackendOperationState, base_policy: str | None = None
    ) -> None:
        self.client, self.config, self.state = client, config, state
        self.policy: str = str(
            state.ch_unavailable_shards
            or base_policy
            or getattr(config, "ch_unavailable_shards", "stop")
        )
        self.scopes: dict[str, ClusterScope] = {}
        self.insert_scope: ClusterScope | None = None
        self.insert_hosts: list[Host] = []
        self.insert_all_replicas = False
        self.insert_key = "rand()"

    def scope(self, cluster: str) -> ClusterScope:
        if cluster not in self.scopes:
            self.scopes[cluster] = ClusterScope(
                self.client, self.config, cluster, self.state, self.policy
            )
        return self.scopes[cluster]

    def invalidate(self) -> None:
        # Metadata is read afresh; only membership is scoped to the current operation.
        return None

    def native_table_exists(self, table_name: str, table: exp.Table) -> bool:
        rows = query_rows(self.client, f"EXISTS TABLE {table_name}")
        exists = bool(rows and rows[0][0])
        if exists:
            # DDL defaults do not define a read scope. Native Distributed facades
            # still preflight their actual engine destination, without rewriting SQL.
            self.infer_routing(exp.select("*").from_(table.copy()))
        return exists

    def _system_metadata_route(
        self, scope: ClusterScope, database: str, table: str, coverage_intent: str | None
    ) -> ManagedTableRoute:
        if LOGICAL_STATISTICS.get():
            # The aggregate certifies requested table coverage itself. Host
            # reachability alone cannot classify replicated/independent data.
            scope.record(
                scope.reachable,
                f"{database}.{table}",
                coverage_intent="logical_shards"
                if STATISTICS_TARGETS.get()
                else coverage_intent or "physical_hosts",
            )
            return ManagedTableRoute(database, table, "all_replicas")
        status = scope.record(scope.reachable, f"{database}.{table}")
        if self.policy == "stop":
            scope.require_all(scope.reachable, "System metadata")
        elif not status["complete"]:
            warn_degraded(self.state, self.config, status, "read metadata")
        return ManagedTableRoute(database, table, "all_replicas")

    def resolve(  # noqa: C901, PLR0912, PLR0915 - one verified route decision boundary
        self, *, cluster: str, database: str, table: str, coverage_intent: str | None = None
    ) -> ManagedTableRoute:
        from .outage_ownership import owned_local  # noqa: PLC0415 - session/ownership cycle.

        if owned_local(self, (database, table)):
            local = self.local_objects(database, table)
            if local and local[0].engine.casefold() != "distributed":
                return ManagedTableRoute(database, table, "local", local[0].engine)
        scope = self.scope(cluster)
        writing = WRITING.get()
        if database == "system":
            return self._system_metadata_route(scope, database, table, coverage_intent)
        objects = scope.objects(database, table)
        local_facade = False
        if not objects:
            objects = self.local_facade(database, table)
            local_facade = bool(objects)
        if not objects:
            msg = f"Table {database}.{table} has no usable schema."
            raise ClickHouseClusterUnavailableError(msg)
        logical_objects = objects
        from .outage_ownership import (  # noqa: PLC0415 - session/ownership cycle.
            owned_private as is_owned_private,
        )

        owned_private = is_owned_private(self, (database, table))
        effective_intent = coverage_intent or ("physical_hosts" if owned_private else None)
        sharding_key = getattr(
            getattr(self.config, "cluster_routing", None), "sharding_key", "rand()"
        )
        engine = objects[0].engine
        routed_table = table
        if engine.lower() == "distributed":
            shard = extract_clickhouse_distributed_shard_table(objects[0].engine_full, database)
            if shard is None or shard.database != database or shard.table != f"{table}_shard":
                if self.policy == "healthy_shards":
                    msg = "Ad hoc routing requires a standard managed table pair."
                    raise ClickHouseClusterTopologyError(msg)
                scope.require_available(scope.reachable, "Distributed facade")
                if shard is None:
                    msg = "Cannot verify the physical destination of this Distributed facade."
                    raise ClickHouseClusterTopologyError(msg)
                destination = self.scope(shard.cluster)
                physical = destination.objects(shard.database, shard.table)
                destination.usable(
                    physical,
                    f"{shard.database}.{shard.table}",
                    write=writing,
                    identity=(shard.database, shard.table),
                    coverage_intent=effective_intent,
                )
                if physical[0].engine.lower() == "distributed":
                    msg = "Nested Distributed destinations cannot be verified safely."
                    raise ClickHouseClusterTopologyError(msg)
                from .facade_read_route import independent_facade_read_route  # noqa: PLC0415

                return independent_facade_read_route(
                    self, logical_objects, physical, destination, shard, writing=writing
                ) or ManagedTableRoute(database, table, "local", engine)
            if self.scope(shard.cluster).cluster != scope.cluster:
                if self.policy == "healthy_shards":
                    msg = "Ad hoc routing requires the facade and data routing clusters to agree."
                    raise ClickHouseClusterTopologyError(msg)
                scope.require_available(scope.reachable, "Distributed facade")
                scope = self.scope(shard.cluster)
                local_facade = True
            args = extract_clickhouse_function_args(objects[0].engine_full, "Distributed")
            sharding_key = (
                args[3] if args is not None and len(args) >= _DISTRIBUTED_KEY_ARGUMENTS else ""
            )
            routed_table = shard.table
            objects = scope.objects(database, routed_table)
            if not objects:
                msg = f"Managed shard {database}.{routed_table} is absent."
                raise ClickHouseClusterUnavailableError(msg)
            if self.config.cluster_routing is not None:
                from .facade_read_route import verify_facade_projection  # noqa: PLC0415

                verify_facade_projection(logical_objects, objects)
            if writing and self.policy == "healthy_shards":
                objects = provision_missing(
                    scope, database, routed_table, objects, coverage_intent=effective_intent
                )
                defaults = getattr(self.config.ddl_defaults, "regular", None)
                facade = getattr(defaults, "distributed", None)
                facade_cluster = getattr(facade, "on_cluster", _MISSING)
                if facade_cluster is _MISSING:
                    facade_cluster = scope.cluster
                if (
                    isinstance(facade_cluster, str)
                    and self.scope(facade_cluster).cluster == scope.cluster
                    and not local_facade
                ):
                    provision_missing(
                        scope,
                        database,
                        table,
                        logical_objects,
                        coverage_intent=effective_intent
                        or (
                            "logical_shards"
                            if objects[0].engine.lower().startswith(("replicated", "shared"))
                            else "physical_hosts"
                        ),
                    )
            # Facades must agree where they are present, but reads use the
            # physical relation and do not require a facade on each replica.
            engine = objects[0].engine
        elif writing and self.policy == "healthy_shards":
            objects = provision_missing(
                scope, database, table, objects, coverage_intent=effective_intent
            )
        if engine.lower() in {"view", "materializedview", "liveview", "windowview"}:
            scope.require_all(scope.reachable, "View dependencies cannot be degraded safely")
            return ManagedTableRoute(database, table, "local", engine)
        hosts = scope.usable(
            objects,
            f"{database}.{routed_table}",
            write=writing,
            identity=(database, routed_table),
            coverage_intent=effective_intent,
        )
        if (
            self.policy == "healthy_shards"
            and writing
            and len(hosts) != len(scope.hosts)
            and not owned_private
            and not engine.lower().endswith("mergetree")
        ):
            msg = f"Unsupported ad hoc engine {engine!r}."
            raise ClickHouseClusterTopologyError(msg)
        replicated = engine.lower().startswith(("replicated", "shared"))
        multi_replica = any(
            sum(h.shard == host.shard for h in scope.hosts) > 1 for host in scope.hosts
        )
        all_replicas = (
            effective_intent == "physical_hosts"
            or owned_private
            or (not replicated and multi_replica)
        ) and not (replicated and PUBLISHED_ROW_COUNT.get())
        if writing:
            sharding_key = INSERT_KEY.get() or sharding_key
            self.insert_scope, self.insert_hosts = scope, hosts
            self.insert_all_replicas, self.insert_key = all_replicas, sharding_key
        if local_facade and not all_replicas:
            return ManagedTableRoute(database, table, "local", "Distributed")
        return ManagedTableRoute(
            database,
            routed_table,
            "all_replicas" if all_replicas else "cluster",
            engine,
            sharding_key=sharding_key if writing else None,
            cluster=scope.cluster,
        )

    def local_facade(self, database: str, table: str) -> list[Any]:
        # A facade may intentionally be deployed outside its physical routing cluster.
        objects = self.local_objects(database, table)
        return objects if objects and objects[0].engine.lower() == "distributed" else []

    def local_objects(self, database: str, table: str) -> list[Any]:
        rows = query_rows(
            self.client,
            "SELECT engine, engine_full, create_table_query, toString(uuid) FROM system.tables "  # noqa: S608 - escaped literals
            f"WHERE database = {sql_string_literal(database)} "
            f"AND name = {sql_string_literal(table)}",
            text_columns=(0, 1, 2, 3),
        )
        if not rows or len(rows[0]) != _DISTRIBUTED_KEY_ARGUMENTS:
            return []
        host = Host(0, 0, 0, self.config.host, self.config.port, is_local=True)
        return [TableObject(host, *(str(item) for item in rows[0]))]

    def insertion_settings(self) -> dict[str, Any]:
        settings: dict[str, Any] = {
            "distributed_foreground_insert": 1,
            "async_insert": 0,
            "skip_unavailable_shards": 0,
        }
        scope = self.insert_scope
        if scope is None or self.policy != "healthy_shards":
            return settings
        complete = (
            len(self.insert_hosts) == len(scope.hosts)
            if self.insert_all_replicas
            else {host.shard for host in self.insert_hosts} == {host.shard for host in scope.hosts}
        )
        if complete:
            return settings
        try:
            key = parse_one(self.insert_key, read=_RoutingClickHouse)
        except Exception as exc:
            msg = "Cannot verify the effective sharding key."
            raise ClickHouseClusterTopologyError(msg) from exc
        if not isinstance(key, exp.Anonymous) or key.name.lower() != "rand" or key.expressions:
            msg = "Degraded writes require the effective sharding key rand()."
            raise ClickHouseClusterUnavailableError(msg)
        candidates = sorted(
            {
                host.position if self.insert_all_replicas else host.shard
                for host in self.insert_hosts
            }
        )
        counter_key = ("ch_batches", self.config.connection_key, scope.cluster)
        with self.state.lock:
            counter = self.state.resources.get(counter_key, 0)
            self.state.resources[counter_key] = counter + 1
        settings.update(
            {
                "insert_shard_id": candidates[counter % len(candidates)],
                "parallel_distributed_insert_select": 0,
                "optimize_skip_unused_shards": 0,
                "optimize_distributed_group_by_sharding_key": 0,
            }
        )
        return settings

    def infer_routing(self, statement: exp.Expr) -> ChClusterRouting | None:
        if LOGICAL_STATISTICS.get():
            from .statistics_scope import preflight_statistics_targets  # noqa: PLC0415

            preflight_statistics_targets(self)
            for table in _native_tables(statement):
                if isinstance(table.this, exp.Anonymous):
                    self._preflight_function(table.this)
            return None
        configured = getattr(self.config, "cluster_routing", None)
        if configured is not None:
            return cast("ChClusterRouting", configured)
        self._infer_native_sources(statement)
        return None

    def _infer_native_sources(self, statement: exp.Expr) -> None:
        for table in _native_tables(statement):
            if isinstance(table.this, exp.Anonymous):
                self._preflight_function(table.this)
                continue
            if not isinstance(table.this, exp.Identifier) or table.db == "system":
                continue
            database = table.db or self.config.database
            if not database:
                continue
            rows = query_rows(
                self.client,
                "SELECT engine_full FROM system.tables "  # noqa: S608 - escaped literals or parsed SQL identifiers
                f"WHERE database = {sql_string_literal(database)} "
                f"AND name = {sql_string_literal(table.name)}",
                text_columns=(0,),
            )
            if rows:
                shard = extract_clickhouse_distributed_shard_table(str(rows[0][0]), database)
                if shard is not None:
                    self.resolve(cluster=shard.cluster, database=database, table=table.name)

    def _preflight_function(self, function: exp.Anonymous) -> None:
        if function.name.lower() not in {"cluster", "clusterallreplicas"}:
            return
        cluster, database, table, _trailing = cluster_arguments(function, self.config.database)
        self.resolve(
            cluster=cluster,
            database=database,
            table=table,
            coverage_intent="physical_hosts"
            if function.name.lower() == "clusterallreplicas"
            else None,
        )
