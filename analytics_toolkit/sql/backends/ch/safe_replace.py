from __future__ import annotations

# ruff: noqa: BLE001, EM101, PLR0913, S608, TRY003, TRY301
from contextlib import nullcontext
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from sqlglot import parse_one

from analytics_toolkit.general import time_print
from analytics_toolkit.sql.backends.finalization_outcome import record_final_target_rows
from analytics_toolkit.sql.backends.models import StageFinalizationRequest, StageTargetTableRequest
from analytics_toolkit.sql.connection.ddl_defaults import legacy_clickhouse_scope
from analytics_toolkit.sql.connection.errors import AmbiguousSqlReplaceError, SqlConfigError
from analytics_toolkit.sql.ddl.schema import (
    _build_column_definitions,
    build_table_schema_column_definitions,
)
from analytics_toolkit.sql.execution.backend_options import (
    backend_operation,
    current_backend_operation,
    preflight_sql_statements,
    preserve_recovery_artifacts,
)
from analytics_toolkit.sql.execution.labels import apply_query_label

from .creation_policy import (
    ClickHouseCreationPolicy,
    _render_distributed_engine,
    resolve_clickhouse_creation_policy,
)
from .ddl import _sql_string_literal, split_ch_table_name_for_distributed_engine
from .dialect import ClickHouseDialect
from .drop_layout import require_drop_resource
from .identifiers import quote_identifier
from .reconfigure_ddl import distributed_table_parts
from .reconfigure_execution import (
    SYNCHRONOUS_CLUSTER_COMMAND_SETTINGS,
    cluster_clause,
    execute_reconfiguration_sqls,
)
from .reconfigure_support import (
    cutover_sqls,
    database_engine,
    drop_table_sql,
    qualify_with_database,
    query_scalar,
    suffixed_table,
    supports_exchange,
    unquoted_table_name,
)
from .recovery_inventory import attach_recovery_details
from .replace_layout import prepare_replacement_layout
from .replacement_cutover import CutoverResources
from .replacement_identity import capture_replacement_identity, require_replacement_identity
from .replacement_resources import (
    ReplacementCreate,
    submit_replacement_create,
)
from .replacement_resources import (
    create_replacement_physical as _create_replacement_physical,
)
from .routing import connection_cluster_routing, local_sql, query_local, routed_connection_sql
from .wait import _resolve_ch_cluster_name_for_wait

if TYPE_CHECKING:
    from collections.abc import Sequence

    from .drop_layout import VerifiedDropResource

_CLUSTER_REPLICA_COLUMNS = 3


@dataclass(frozen=True)
class _ReplacementTargetObservation:
    expected_rows: int
    identities: tuple[VerifiedDropResource, ...]
    fingerprint: tuple[tuple[Any, ...], ...]
    physical_exchange: bool
    facade_exchange: bool


def finalize_stage_table(adapter: Any, request: StageFinalizationRequest) -> None:
    if request.write_mode == "upsert":
        _finalize_upsert(adapter, request)
        return
    if request.replace_target_table and request.target_exists:
        _replace_from_stage(adapter, request)
        return

    adapter.ensure_distributed_target_pair(
        request.connection,
        request.target_table,
        request.sample_batch,
        target_exists=request.target_exists,
        target_column_types=request.target_column_types,
        insert_column_types=request.insert_column_types,
        gp_distributed_by_key=request.gp_distributed_by_key,
        partition_by=request.partition_by,
        order_by=request.order_by,
        ch_engine=request.ch_engine,
        ch_cluster=request.ch_cluster,
        ch_sharding_key=request.ch_sharding_key,
        query_label=request.query_label,
        connection_key=request.connection_key,
        ch_replace_table=False,
        ch_only_shard=request.ch_only_shard,
        ch_creation_policy=request.ch_creation_policy,
    )
    adapter.insert_from_table(
        request.connection,
        request.target_table,
        request.stage_table,
        column_types=request.insert_column_types,
        query_label=request.query_label,
    )


def _finalize_upsert(adapter: Any, request: StageFinalizationRequest) -> None:
    if not request.target_exists:
        adapter.ensure_stage_target_table(
            StageTargetTableRequest(
                connection=request.connection,
                target_table=request.target_table,
                sample_batch=request.sample_batch,
                target_column_types=request.target_column_types,
                gp_distributed_by_key=request.gp_distributed_by_key,
                partition_by=request.partition_by,
                order_by=request.order_by,
                ch_engine=request.ch_engine,
                ch_cluster=request.ch_cluster,
                ch_sharding_key=request.ch_sharding_key,
                query_label=request.query_label,
                connection_key=request.connection_key,
                ch_only_shard=request.ch_only_shard,
                ch_creation_policy=request.ch_creation_policy,
            )
        )
        adapter.insert_from_table(
            request.connection,
            request.target_table,
            request.stage_table,
            column_types=request.insert_column_types,
            query_label=request.query_label,
        )
        return

    execution_options = adapter.resolve_upsert_execution_options(
        request.connection,
        request.target_table,
        ch_cluster=request.ch_cluster,
        ch_only_shard=request.ch_only_shard,
    )
    request = replace(request, **execution_options)
    adapter.ensure_distributed_target_pair(
        request.connection,
        request.target_table,
        request.sample_batch,
        target_exists=True,
        target_column_types=request.target_column_types,
        insert_column_types=request.insert_column_types,
        gp_distributed_by_key=request.gp_distributed_by_key,
        partition_by=request.partition_by,
        order_by=request.order_by,
        ch_engine=request.ch_engine,
        ch_cluster=request.ch_cluster,
        ch_sharding_key=request.ch_sharding_key,
        query_label=request.query_label,
        connection_key=request.connection_key,
        ch_replace_table=False,
        ch_only_shard=request.ch_only_shard,
        ch_creation_policy=request.ch_creation_policy,
    )
    if request.upsert_partition_column is None:
        raise ValueError("upsert_partition_column is required for ClickHouse write_mode='upsert'.")
    partition_values = adapter.fetch_upsert_partition_values(
        request.connection,
        request.stage_table,
        partition_column=request.upsert_partition_column,
        incoming_stage_tables=request.incoming_stage_tables,
    )
    sqls = adapter.build_upsert_stage_sqls(
        request.target_table,
        request.stage_table,
        columns=list(
            request.insert_column_types
            or request.target_column_types
            or request.sample_batch.columns
        ),
        key_columns=request.key_columns or [],
        column_types=request.insert_column_types,
        ch_cluster=request.ch_cluster,
        ch_only_shard=request.ch_only_shard,
        query_label=request.query_label,
        upsert_partition_column=request.upsert_partition_column,
        final_stage_table=request.final_upsert_stage_table,
        incoming_stage_tables=request.incoming_stage_tables,
        partition_values=partition_values,
    )
    for sql in adapter.resolve_upsert_execution_sqls(
        request.connection, request.target_table, sqls
    ):
        adapter.execute_upsert_command(request.connection, request.target_table, sql)


def _replacement_physical_target(adapter: Any, request: StageFinalizationRequest) -> str:
    physical_target = (
        request.target_table
        if request.ch_only_shard
        else adapter.companion_table_name(request.target_table)
    )
    if physical_target is None:
        raise RuntimeError("ClickHouse replacement could not resolve its physical shard table.")
    return physical_target


def _replace_from_stage(adapter: Any, request: StageFinalizationRequest) -> None:
    with backend_operation():
        _replace_from_stage_once(adapter, request)


def _replace_from_stage_once(  # noqa: PLR0915 - preflight, publication and recovery share state.
    adapter: Any, request: StageFinalizationRequest
) -> None:
    request = _replacement_request(request)
    prepare_replacement_layout(adapter, request)
    token = uuid4().hex[:12]
    physical_target = _replacement_physical_target(adapter, request)
    replacement_physical = suffixed_table(physical_target, f"__replace_guarded_{token}")
    replacement_facade = (
        None
        if request.ch_only_shard
        else suffixed_table(request.target_table, f"__replace_guarded_{token}")
    )
    backup_physical = suffixed_table(physical_target, f"__replace_guarded_backup_{token}")
    backup_facade = (
        None
        if request.ch_only_shard
        else suffixed_table(request.target_table, f"__replace_guarded_backup_{token}")
    )
    shard_cluster, facade_cluster, distributed_cluster = _clusters(request)
    data_cluster, data_function, replicated = _replacement_data_route(
        request, shard_cluster, distributed_cluster
    )
    physical_scopes = [(physical_target, scope) for scope in dict.fromkeys((shard_cluster, None))]
    _cleanup_orphan_replacements(
        adapter,
        request.connection,
        [*physical_scopes, (request.target_table, facade_cluster)],
    )
    observation = _observe_replacement_targets(
        adapter,
        request,
        physical_target,
        shard_cluster=shard_cluster,
        facade_cluster=facade_cluster,
    )
    cleanup_tables: list[tuple[str, str | None]] = []
    rollback_sql: list[str] = []
    cutover_steps: list[tuple[str, str]] = []
    owned_tables: list[VerifiedDropResource] = []
    cutover_resources: CutoverResources | None = None
    try:
        _create_replacement_physical(
            adapter,
            request,
            replacement_physical,
            on_resource_created=owned_tables.append,
        )
        if replacement_facade is not None:
            _create_replacement_facade(
                adapter,
                request,
                replacement_facade=replacement_facade,
                physical_target=physical_target,
                facade_cluster=facade_cluster,
                distributed_cluster=distributed_cluster,
                on_resource_created=owned_tables.append,
                original_ddl=observation.identities[-1].ddl,
            )
        owned_scopes = [(resource.table, resource.cluster) for resource in owned_tables]
        require_replacement_identity(request.connection, owned_tables, owned_scopes)
        _load_replacement(adapter, request, replacement_physical, data_cluster, data_function)
        _synchronize_replacement(request, replacement_physical, data_cluster, replicated=replicated)
        replacement_rows = _count_rows_on_scope(
            adapter,
            request.connection,
            replacement_physical,
            data_cluster,
            data_function=data_function,
            query_label=request.query_label,
        )
        if replacement_rows != observation.expected_rows:
            raise RuntimeError(
                "ClickHouse replacement row count does not match the staged row count."
            )
        require_replacement_identity(
            request.connection, (*observation.identities, *owned_tables), owned_scopes
        )
        if (
            _target_fingerprint(request.connection, physical_target, shard_cluster)
            != observation.fingerprint
        ):
            raise RuntimeError(
                "ClickHouse destination changed during replacement; pause writers and retry."
            )

        physical_cutover, physical_rollback, physical_cleanup = cutover_sqls(
            physical_target,
            replacement_physical,
            backup_physical,
            ch_cluster=shard_cluster,
            use_exchange=observation.physical_exchange,
        )
        cutover_steps = list(zip(physical_cutover, reversed(physical_rollback)))
        cleanup_tables.append((physical_cleanup, shard_cluster))
        if replacement_facade is not None and backup_facade is not None:
            facade_cutover, facade_rollback, facade_cleanup = cutover_sqls(
                request.target_table,
                replacement_facade,
                backup_facade,
                ch_cluster=facade_cluster,
                use_exchange=observation.facade_exchange,
            )
            cutover_steps.extend(zip(facade_cutover, reversed(facade_rollback)))
            cleanup_tables.append((facade_cleanup, facade_cluster))

        cutover_resources = CutoverResources(
            request.connection, observation.identities, owned_tables, cutover_steps
        )
        _execute_cutover_steps(
            adapter, request.connection, cutover_steps, rollback_sql, resources=cutover_resources
        )
        final_rows = _count_rows_on_scope(
            adapter,
            request.connection,
            physical_target,
            data_cluster,
            data_function=data_function,
            query_label=request.query_label,
        )
        if final_rows != observation.expected_rows:
            raise RuntimeError(
                "ClickHouse final target row count does not match the staged row count."
            )
    except Exception as exc:
        if isinstance(exc, AmbiguousSqlReplaceError) or preserve_recovery_artifacts():
            raise
        _rollback_completed_steps(
            adapter,
            request.connection,
            rollback_sql,
            exc,
            recovery_scopes=[
                *((resource.table, resource.cluster) for resource in owned_tables),
                *cleanup_tables,
            ],
            cutover_journal=[
                {"sql": statement, "inverse": inverse, "submitted": True, "acknowledged": True}
                for (statement, inverse), _completed in zip(cutover_steps, rollback_sql)
            ],
            resources=cutover_resources,
        )
        _best_effort_drop(
            adapter,
            request.connection,
            owned_tables,
        )
        raise

    record_final_target_rows(final_rows)
    _drop_completed_replacements(adapter, request.connection, cleanup_tables, cutover_resources)


def _observe_replacement_targets(
    adapter: Any,
    request: StageFinalizationRequest,
    physical_target: str,
    *,
    shard_cluster: str | None,
    facade_cluster: str | None,
) -> _ReplacementTargetObservation:
    database, _relation = distributed_table_parts(physical_target)
    physical_exchange = supports_exchange(
        _database_engine_on_scope(request.connection, database, shard_cluster)
    )
    facade_exchange = (
        supports_exchange(_database_engine_on_scope(request.connection, database, facade_cluster))
        if not request.ch_only_shard
        else False
    )
    expected_rows = _count_rows_routed(adapter, request.connection, request.stage_table)
    original_targets = [(physical_target, shard_cluster)]
    if not request.ch_only_shard:
        original_targets.append((request.target_table, facade_cluster))
    identities = capture_replacement_identity(request.connection, original_targets)
    fingerprint = _target_fingerprint(request.connection, physical_target, shard_cluster)
    return _ReplacementTargetObservation(
        expected_rows, identities, fingerprint, physical_exchange, facade_exchange
    )


def _legacy_replacement_policy(request: StageFinalizationRequest) -> ClickHouseCreationPolicy:
    return resolve_clickhouse_creation_policy(
        legacy_clickhouse_scope(),
        ch_engine=request.ch_engine,
        ch_cluster=request.ch_cluster,
        ch_sharding_key=request.ch_sharding_key,
        ch_distributed_table=not request.ch_only_shard,
        ch_only_shard=request.ch_only_shard,
        ch_distributed_engine_template=None,
        ch_distributed_cluster=None,
        warn_ch_cluster=False,
    )


def _replacement_request(request: StageFinalizationRequest) -> StageFinalizationRequest:
    if request.ch_creation_policy is None:
        request = replace(request, ch_creation_policy=_legacy_replacement_policy(request))
    return _qualify_replacement_target(request)


def _drop_completed_replacements(
    adapter: Any,
    connection: Any,
    cleanup_tables: Sequence[tuple[str, str | None]],
    resources: CutoverResources,
) -> bool:
    disposable = []
    for table, cluster in cleanup_tables:
        finished = suffixed_table(table, "__discardable")
        statement = f"RENAME TABLE {table} TO {finished}{cluster_clause(cluster)}"
        try:
            cleanup = resources.prepare_cleanup(statement)
            with cleanup.step(statement), local_sql(connection):
                execute_reconfiguration_sqls(adapter, connection, [statement])
            cleanup.acknowledge(statement)
            disposable.append(cleanup.cleanup_resource(statement))
        except Exception as exc:
            time_print(
                "ClickHouse replacement completed; cleanup artifact could not be marked "
                f"discardable and was retained for reconciliation: {table}: {exc}"
            )
            continue
    _best_effort_drop(adapter, connection, disposable)
    return len(disposable) == len(cleanup_tables)


def _execute_cutover_steps(
    adapter: Any,
    connection: Any,
    steps: Sequence[tuple[str, str]],
    completed_rollbacks: list[str],
    *,
    resources: CutoverResources | None = None,
) -> None:
    for statement, inverse in steps:
        context = resources.step(statement) if resources is not None else nullcontext(None)
        with context as step, local_sql(connection):
            preflight_sql_statements(connection, [statement])
            try:
                execute_reconfiguration_sqls(adapter, connection, [statement])
            except Exception as exc:
                if step is not None and step.observed and not step.submitted:
                    raise
                _retain_structural_recovery()
                message = (
                    "ClickHouse cutover statement completion is uncertain; "
                    f"replacement artifacts were preserved for recovery. Statement: {statement}"
                )
                raise AmbiguousSqlReplaceError(message) from exc
        completed_rollbacks.append(inverse)
        if resources is not None:
            resources.acknowledge(statement)


def _rollback_completed_steps(
    adapter: Any,
    connection: Any,
    completed_rollbacks: Sequence[str],
    error: Exception,
    *,
    recovery_scopes: Sequence[tuple[str, str | None]] = (),
    cutover_journal: Sequence[dict[str, Any]] = (),
    resources: CutoverResources | None = None,
) -> None:
    if completed_rollbacks:
        journal = [dict(step) for step in cutover_journal] or [
            {"inverse": inverse, "acknowledged": True} for inverse in completed_rollbacks
        ]
        try:
            for step, inverse in zip(reversed(journal), reversed(completed_rollbacks)):
                context = resources.step(inverse) if resources is not None else nullcontext(None)
                with context as permit, local_sql(connection):
                    preflight_sql_statements(connection, [inverse])
                    try:
                        execute_reconfiguration_sqls(adapter, connection, [inverse])
                    except BaseException:
                        step["rollback_submitted"] = (
                            permit is None or not permit.observed or permit.submitted
                        )
                        raise
                step["rollback_submitted"] = True
                step["rollback_acknowledged"] = True
                if resources is not None:
                    resources.acknowledge(inverse)
        except Exception as rollback_exc:
            _retain_structural_recovery()
            failure = AmbiguousSqlReplaceError(
                "ClickHouse replacement and automatic rollback both failed; "
                f"replacement artifacts were preserved for recovery: {tuple(recovery_scopes)!r}. "
                f"Rollback: {rollback_exc}"
            )
            failure.rollback_error = rollback_exc
            attach_recovery_details(failure, scopes=recovery_scopes, cutover_journal=journal)
            raise failure from error
    if isinstance(error, AmbiguousSqlReplaceError):
        raise error


def _retain_structural_recovery() -> None:
    state = current_backend_operation()
    if state is not None:
        state.preserve_recovery = True
        state.structural_replay_blocked = True


def _replacement_data_route(
    request: StageFinalizationRequest, shard_cluster: str | None, distributed_cluster: str
) -> tuple[str | None, str, bool]:
    engine = (
        request.ch_creation_policy.shard_engine
        if request.ch_creation_policy is not None
        else request.ch_engine
    )
    replicated = (
        parse_one(engine, read=ClickHouseDialect).name.lower().startswith(("replicated", "shared"))
    )
    cluster = shard_cluster if request.ch_only_shard else distributed_cluster
    # A managed facade reads one replica per shard. Preserve that same cluster's
    # insertion semantics; all-replica striping is only valid for shard-only data.
    function = "clusterAllReplicas" if request.ch_only_shard and not replicated else "cluster"
    if not request.ch_only_shard and not replicated and cluster is not None:
        _validate_nonreplicated_facade_cluster(request.connection, cluster)
    return cluster, function, replicated


def _validate_nonreplicated_facade_cluster(connection: Any, cluster: str) -> None:
    name = _resolve_ch_cluster_name_for_wait(connection, cluster)
    rows = query_local(
        connection,
        "SELECT shard_num, replica_num, internal_replication FROM system.clusters "
        f"WHERE cluster = {_sql_string_literal(name)}",
    ).result_rows
    shards: dict[int, set[int]] = {}
    internally_replicated: set[int] = set()
    for row in rows or []:
        if len(row) < _CLUSTER_REPLICA_COLUMNS:
            raise SqlConfigError("ClickHouse replacement could not verify replica configuration.")
        shard = int(row[0])
        shards.setdefault(shard, set()).add(int(row[1]))
        if bool(row[2]):
            internally_replicated.add(shard)
    if not shards:
        raise SqlConfigError("ClickHouse replacement could not verify replica configuration.")
    multi_replica = {shard for shard, replicas in shards.items() if len(replicas) > 1}
    if multi_replica & internally_replicated:
        raise SqlConfigError(
            "Non-replicated Distributed replacements with multiple replicas require "
            "internal_replication=false; use a replicated engine or a compatible cluster."
        )
    if multi_replica and connection_cluster_routing(connection) is not None:
        raise SqlConfigError(
            "Non-replicated Distributed replacements on cluster-routed connections with "
            "multiple replicas are unsafe; use a replicated engine or a shard-only target."
        )


def _qualify_replacement_target(request: StageFinalizationRequest) -> StageFinalizationRequest:
    policy = request.ch_creation_policy
    if policy is not None and not policy.create_distributed_pair:
        request = replace(request, ch_only_shard=True)
    database, _relation = unquoted_table_name(request.target_table)
    if database is not None:
        return request
    with local_sql(request.connection):
        database = str(query_scalar(request.connection, "SELECT currentDatabase()"))
    return replace(request, target_table=qualify_with_database(request.target_table, database))


def _create_replacement_facade(
    adapter: Any,
    request: StageFinalizationRequest,
    *,
    replacement_facade: str,
    physical_target: str,
    facade_cluster: str | None,
    distributed_cluster: str,
    on_resource_created: Any = None,
    original_ddl: str | None = None,
) -> None:
    database_expression, target_relation = split_ch_table_name_for_distributed_engine(
        physical_target
    )
    # ON CLUSTER executes on facade hosts, which need not contain the physical
    # replacement. Use the same schema builders as physical-table creation.
    columns = (
        build_table_schema_column_definitions("ch", request.target_column_types)
        if request.target_column_types is not None
        else _build_column_definitions("ch", request.sample_batch, None)
    )
    policy = request.ch_creation_policy
    engine = (
        _render_distributed_engine(policy, physical_target)
        if policy is not None
        else f"Distributed({_sql_string_literal(distributed_cluster)}, {database_expression}, "
        f"{_sql_string_literal(target_relation)}, {request.ch_sharding_key})"
    )
    sql = (
        f"CREATE TABLE {replacement_facade}{cluster_clause(facade_cluster)} "
        f"({columns}) ENGINE = {engine}"
    )
    if original_ddl is not None:
        # Resolve existing facade properties only when needed.
        from .replacement_facade import preserve_facade_properties  # noqa: PLC0415

        sql = preserve_facade_properties(sql, original_ddl)
    submit_replacement_create(
        adapter,
        request,
        ReplacementCreate(
            apply_query_label(sql, request.query_label), replacement_facade, facade_cluster
        ),
        on_resource_created,
    )


def _clusters(request: StageFinalizationRequest) -> tuple[str | None, str | None, str]:
    policy = request.ch_creation_policy
    if policy is None:
        cluster = request.ch_cluster
        return cluster, cluster, cluster
    shard_cluster = policy.shard_on_cluster
    facade_cluster = policy.distributed_on_cluster
    distributed_cluster = policy.distributed_cluster or request.ch_cluster
    return shard_cluster, facade_cluster, distributed_cluster


def _database_engine_local(connection: Any, database: str) -> str:
    with local_sql(connection):
        return database_engine(connection, database)


def _database_engine_on_scope(connection: Any, database: str, cluster: str | None) -> str:
    if cluster is None:
        return _database_engine_local(connection, database)
    rows = query_local(
        connection,
        "SELECT DISTINCT engine FROM clusterAllReplicas("
        f"{_sql_string_literal(cluster)}, system, databases) "
        f"WHERE name = {_sql_string_literal(database)}",
    ).result_rows
    engines = {str(row[0]) for row in rows or [] if row}
    if len(engines) != 1:
        raise RuntimeError(
            "ClickHouse replacement requires consistent destination database engines."
        )
    return engines.pop()


def _physical_table_source(
    table: str,
    cluster: str | None,
    sharding_key: str | None = None,
    *,
    data_function: str = "cluster",
) -> str:
    if cluster is None:
        return table
    database, relation = split_ch_table_name_for_distributed_engine(table)
    sharding = f", {sharding_key}" if sharding_key is not None else ""
    return (
        f"{data_function}({_sql_string_literal(cluster)}, {database}, "
        f"{_sql_string_literal(relation)}{sharding})"
    )


def _load_replacement(
    adapter: Any,
    request: StageFinalizationRequest,
    replacement_physical: str,
    cluster: str | None,
    data_function: str,
) -> None:
    # Only the stage follows connection routing. It may live locally, on another
    # cluster, or across all replicas of a non-replicated transfer stage.
    source_sql = routed_connection_sql(request.connection, f"SELECT * FROM {request.stage_table}")
    target = _physical_table_source(
        replacement_physical, cluster, request.ch_sharding_key, data_function=data_function
    )
    if cluster is not None:
        target = f"FUNCTION {target}"
    sql = apply_query_label(
        adapter.build_insert_from_table_sql(
            target,
            f"({source_sql}) AS replacement_stage",
            request.insert_column_types,
        ),
        request.query_label,
    )
    with local_sql(request.connection):
        request.connection.command(sql, settings={"distributed_foreground_insert": 1})


def _synchronize_replacement(
    request: StageFinalizationRequest,
    table: str,
    cluster: str | None,
    *,
    replicated: bool,
) -> None:
    if cluster is None or not replicated:
        return
    # Foreground INSERT acknowledges the receiving replica, not every replica
    # cluster() may select. Synchronize the off-side table before either count
    # or cutover, waiting for every configured host rather than only active ones.
    sql = apply_query_label(
        f"SYSTEM SYNC REPLICA ON CLUSTER {quote_identifier(cluster)} {table}",
        request.query_label,
    )
    with local_sql(request.connection):
        request.connection.command(
            sql,
            settings={
                **SYNCHRONOUS_CLUSTER_COMMAND_SETTINGS,
                "distributed_ddl_output_mode": "throw",
                "receive_timeout": SYNCHRONOUS_CLUSTER_COMMAND_SETTINGS[
                    "distributed_ddl_task_timeout"
                ],
            },
        )


def _count_rows_on_scope(
    adapter: Any,
    connection: Any,
    table: str,
    cluster: str | None,
    *,
    data_function: str = "cluster",
    query_label: str | None = None,
) -> int:
    with local_sql(connection):
        return int(
            adapter.count_table_rows(
                connection,
                _physical_table_source(table, cluster, data_function=data_function),
                query_label=query_label,
            )
        )


def _count_rows_routed(adapter: Any, connection: Any, table: str) -> int:
    return int(adapter.count_table_rows(connection, table))


def _target_fingerprint(
    connection: Any,
    table: str,
    cluster: str | None,
) -> tuple[tuple[Any, ...], ...]:
    database, relation = distributed_table_parts(table)
    if cluster is None:
        rows = query_local(
            connection,
            "SELECT count(), sum(rows), max(max_block_number), max(data_version) "
            "FROM system.parts "
            f"WHERE database = {_sql_string_literal(database)} "
            f"AND table = {_sql_string_literal(relation)} AND active",
        ).result_rows
        return tuple(tuple(row) for row in rows)
    rows = query_local(
        connection,
        "SELECT hostName(), count(), sum(rows), "
        "max(max_block_number), max(data_version) FROM clusterAllReplicas("
        f"{_sql_string_literal(cluster)}, system, parts) "
        f"WHERE database = {_sql_string_literal(database)} "
        f"AND table = {_sql_string_literal(relation)} AND active "
        "GROUP BY hostName() ORDER BY hostName()",
    ).result_rows
    return tuple(tuple(row) for row in rows)


def _best_effort_drop(
    adapter: Any,
    connection: Any,
    tables: Sequence[VerifiedDropResource],
) -> None:
    for resource in tables:
        _drop_replacement_resource(adapter, connection, resource)


def _drop_replacement_resource(
    adapter: Any, connection: Any, resource: VerifiedDropResource
) -> None:
    try:
        require_drop_resource(connection, resource, sqls=("SELECT 1",))
        with local_sql(connection):
            adapter.execute_command(connection, drop_table_sql(resource.table, resource.cluster))
    except Exception as exc:  # cleanup is recoverable on the next replacement.
        time_print(
            f"Could not remove ClickHouse replacement artifact {resource.table}: "
            f"{type(exc).__name__}",
            level="warning",
        )


def _cleanup_orphan_replacements(
    adapter: Any,
    connection: Any,
    targets: list[tuple[str, str | None]],
) -> None:
    del adapter
    unresolved: list[str] = []
    for target, cluster in targets:
        database, relation = distributed_table_parts(target)
        prefixes = (f"{relation}__replace_", f"{relation}__backup_")
        try:
            source = (
                "system.tables"
                if cluster is None
                else f"clusterAllReplicas({_sql_string_literal(cluster)}, system, tables)"
            )
            rows = query_local(
                connection,
                f"SELECT DISTINCT name FROM {source} "
                f"WHERE database = {_sql_string_literal(database)} "
                f"AND (startsWith(name, {_sql_string_literal(prefixes[0])}) "
                f"OR startsWith(name, {_sql_string_literal(prefixes[1])}))",
            ).result_rows
            for row in rows or []:
                name = str(row[0]) if row else ""
                if not name.startswith(prefixes):
                    continue
                orphan = f"{database}.{name}"
                active = _replacement_is_active(connection, orphan, cluster)
                unresolved.append(orphan + (" (active)" if active else ""))
                time_print(
                    f"Retaining ClickHouse recovery artifact {orphan}; "
                    "verify its contents and reconcile the target before explicitly removing it.",
                    level="warning",
                )
        except Exception as exc:
            msg = (
                f"Cannot verify recovery artifacts for {target}; "
                "reconcile the previous replacement before another destructive operation."
            )
            raise AmbiguousSqlReplaceError(msg) from exc
    if unresolved:
        raise AmbiguousSqlReplaceError(
            "Unreconciled ClickHouse replacement artifacts remain (unresolved artifact): "
            + ", ".join(sorted(set(unresolved)))
            + ". Inspect and reconcile all shards before explicitly removing them "
            "or replacing again."
        )


def _replacement_is_active(
    connection: Any,
    table: str,
    cluster: str | None,
) -> bool:
    source = (
        "system.processes"
        if cluster is None
        else f"clusterAllReplicas({_sql_string_literal(cluster)}, system, processes)"
    )
    rows = query_local(
        connection,
        f"SELECT count() FROM {source} WHERE position(query, {_sql_string_literal(table)}) > 0 "
        "AND query_id != currentQueryID() AND initial_query_id != initialQueryID()",
    ).result_rows
    return bool(rows and rows[0] and int(rows[0][0]))


__all__ = ["finalize_stage_table"]
