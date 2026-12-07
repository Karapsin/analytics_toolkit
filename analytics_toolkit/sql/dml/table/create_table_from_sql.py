from __future__ import annotations

import warnings
from collections.abc import Sequence
from contextlib import suppress
from typing import TYPE_CHECKING, Any, cast

from analytics_toolkit.general import time_print

if TYPE_CHECKING:
    from collections.abc import Mapping

    from analytics_toolkit.sql.ddl.creation_resources import CreatedTableResource

from analytics_toolkit.sql.dml.ddl_options import (
    resolve_cluster_routed_source_staging_ch_policy,
    resolve_operation_ddl,
)
from analytics_toolkit.sql.dml.query_input import (
    cached_query_schema,
    direct_native_query_sql,
    mark_query_input_mutation,
    prepare_generic_query_input,
    query_input_scope,
    replay_query_input,
    validate_query_columns,
)

from ...backends import get_backend_adapter
from ...backends.source_script import commit_source_setup
from ...backends.stage_ownership import drop_owned_resource
from ...connection.config import get_connection_config
from ...connection.errors import (
    InvalidSqlInputError as _InvalidSqlInputError,
)
from ...connection.errors import (
    SqlOperationContext,
    annotate_sql_exception,
    sql_preview,
)
from ...connection.get_sql_connection import (
    get_sql_connection as get_sql_connection,  # noqa: PLC0414
)
from ...ddl.api import (
    _create_sql_table_with_connection,
)
from ...ddl.ownership import (
    CreationOwnership,
    acknowledge_created_resource,
    acknowledge_created_table_resource,
    capture_creation_ownership,
)
from ...ddl.schema import (
    normalize_table_schema,
    validate_table_schema_columns,
)
from ...execution.labels import apply_query_label
from ...execution.operation_runner import (
    run_retrying_operation,
    timed_public_sql_function,
    tracked_sql_operation,
    validate_retry_options,
)
from ...execution.plans import SqlOperationMetadata, SqlOperationResult, SqlPlan
from ...execution.validation import validate_optional_positive_int
from ..transfer.schema import inspect_source_query_schema, map_source_schema_to_target
from ._basic_ops import (
    insert_from_query,
)
from ._basic_ops import (
    table_exists as table_exists,  # noqa: PLC0414
)
from .create_dispatch import call_create_table_from_sql_fast_path as _dispatch_query_create
from .create_from_sql_plan import _build_create_table_from_sql_plan
from .create_ownership import (
    can_cleanup_created_target,
    query_cleanup_resources,
    record_target_recovery,
    require_created_target_acknowledgement,
    require_query_target_available,
)
from .create_skip import CONTINUE_CREATE
from .create_skip import skip_existing_query_target as _skip_existing_query_target
from .create_validation import normalize_single_query as _query_normalizer
from .create_validation import normalize_table_name as _normalize_table_name
from .models import CreateTableFromSqlOptions
from .models import (
    _UnsafeAttemptFailure as _UnsafeAttemptFailure,  # noqa: PLC0414 -- compatibility.
)
from .query_namespace import cached_query_target
from .source_script import (
    build_script_plan,
    execute_script_attempt,
    normalize_source_script,
    validate_script_staging,
)
from .table_validation import normalize_key_columns

InvalidSqlInputError = _InvalidSqlInputError
_normalize_single_query = _query_normalizer
skip_existing_query_target = _skip_existing_query_target
_call_create_table_from_sql_fast_path = _dispatch_query_create


def transfer_table(**kwargs: Any) -> int | SqlPlan | SqlOperationResult:
    from ..transfer.flow.api import transfer_table as _transfer_table

    return _transfer_table(**kwargs)


@timed_public_sql_function
def create_table_from_sql(
    source_db: str,
    table_name: str,
    sql: str,
    *,
    table_db: str | None = None,
    insert_data: bool = True,
    drop_target_if_exists: bool = False,
    if_not_exists: bool = False,
    gp_distributed_by_key: str | Sequence[str] | None = None,
    gp_partitions: Mapping[str, Any] | None = None,
    partition_by: Sequence[str] | str | None = None,
    order_by: Sequence[str] | str | None = None,
    ch_engine: str | None = None,
    ch_cluster: str | None = None,
    ch_sharding_key: str | None = None,
    ch_distributed_table: bool | None = None,
    ch_distributed_engine_template: str | None = None,
    ch_distributed_cluster: str | None = None,
    ch_shard_on_cluster: str | None = None,
    ch_distributed_on_cluster: str | None = None,
    ch_ddl_ready_timeout_seconds: float | None = None,
    ch_ddl_wait_policy: str | None = None,
    ch_only_shard: bool = False,
    ch_replace_table: bool = False,
    ch_retry_per_host_drops: bool = True,
    trino_insert_chunk_size: int | None = None,
    retry_cnt: int = 5,
    timeout_increment: float = 5,
    dry_run: bool = False,
    return_sql: bool = False,
    return_metadata: bool = False,
    query_label: str | None = None,
    table_schema: dict[str, str] | None = None,
) -> int | None | SqlPlan | SqlOperationResult:
    validate_retry_options(retry_cnt, timeout_increment)
    validate_optional_positive_int(
        trino_insert_chunk_size,
        "trino_insert_chunk_size",
    )
    target_table = _normalize_table_name(table_name)
    setup_sqls, source_sql = normalize_source_script(sql)
    source_config = get_connection_config(source_db)
    target_config = source_config if table_db is None else get_connection_config(table_db)
    target_adapter = get_backend_adapter(target_config.backend)
    if ch_replace_table and not target_adapter.supports_distributed_table_targets():
        message = "ch_replace_table requires a ClickHouse target."
        raise ValueError(message)
    validate_script_staging(source_config, setup_sqls, insert_data=insert_data)
    gp_distribution = normalize_key_columns(
        gp_distributed_by_key,
        "gp_distributed_by_key",
    )
    partition = target_adapter.normalize_ch_columns_or_expression(
        partition_by,
        "partition_by",
    )
    order = target_adapter.normalize_ch_columns_or_expression(order_by, "order_by")
    ch_only_shard = _normalize_only_shard(ch_only_shard)
    ddl = resolve_operation_ddl(
        target_config,
        ch_engine=ch_engine,
        ch_cluster=ch_cluster,
        ch_sharding_key=ch_sharding_key,
        ch_distributed_table=ch_distributed_table,
        ch_only_shard=ch_only_shard,
        ch_distributed_engine_template=ch_distributed_engine_template,
        ch_distributed_cluster=ch_distributed_cluster,
        ch_shard_on_cluster=ch_shard_on_cluster,
        ch_distributed_on_cluster=ch_distributed_on_cluster,
        ch_ddl_ready_timeout_seconds=ch_ddl_ready_timeout_seconds,
        ch_ddl_wait_policy=ch_ddl_wait_policy,
    )
    ch_policy = ddl.regular_ch_policy
    ch_engine_name = ch_policy.shard_engine if ch_policy else ch_engine or "ReplicatedMergeTree"
    ch_cluster_name = (
        ch_policy.distributed_cluster or ch_policy.shard_on_cluster or "{cluster}"
        if ch_policy
        else ch_cluster or "{cluster}"
    )
    ch_sharding_key = (
        ch_policy.sharding_key or "rand()" if ch_policy else ch_sharding_key or "rand()"
    )
    normalized_gp_partitions = target_adapter.normalize_gp_partitions_option(
        gp_partitions,
        partition_by=partition,
        option_owner="table_db",
    )

    _validate_backend_options(
        target_backend=target_config.backend,
        gp_distributed_by_key=gp_distribution,
        partition_by=partition,
        order_by=order,
        ch_engine=ch_engine_name,
        ch_cluster=ch_cluster_name,
        ch_sharding_key=ch_sharding_key,
        ch_only_shard=ch_only_shard,
        trino_insert_chunk_size=trino_insert_chunk_size,
    )
    retry_per_host_drops = target_adapter.resolve_ch_retry_per_host_drops(
        bool(ch_retry_per_host_drops)
    )
    options = CreateTableFromSqlOptions(
        source_key=source_config.connection_key,
        source_backend=source_config.backend,
        target_key=target_config.connection_key,
        target_backend=target_config.backend,
        target_table=target_table,
        source_sql=source_sql,
        setup_sqls=setup_sqls,
        source_staging_ch_policy=(
            resolve_cluster_routed_source_staging_ch_policy(source_config)
            if setup_sqls and insert_data
            else None
        ),
        table_schema=normalize_table_schema(table_schema),
        insert_data=insert_data,
        drop_target_if_exists=drop_target_if_exists,
        if_not_exists=if_not_exists,
        ch_replace_table=ch_replace_table,
        gp_distributed_by_key=gp_distribution,
        gp_partitions=normalized_gp_partitions,
        partition_by=partition,
        order_by=order,
        ch_engine=ch_engine_name,
        ch_cluster=ch_cluster_name,
        ch_sharding_key=ch_sharding_key,
        ch_only_shard=ch_only_shard,
        ch_retry_per_host_drops=retry_per_host_drops,
        trino_insert_chunk_size=trino_insert_chunk_size,
        dry_run=dry_run,
        return_sql=return_sql,
        return_metadata=return_metadata,
        query_label=query_label,
        ddl_properties=ddl.regular_properties,
        ch_creation_policy=ch_policy,
        input_resolution={
            "retry_cnt": retry_cnt,
            "timeout_increment": timeout_increment,
            "trino_insert_chunk_size": trino_insert_chunk_size,
        },
    )

    if options.dry_run or options.return_sql:
        if options.setup_sqls:
            return build_script_plan(options)
        fast_path_applied, fast_path_result = _call_create_table_from_sql_fast_path(
            target_adapter=target_adapter,
            options=options,
        )
        if fast_path_applied:
            if isinstance(fast_path_result, SqlPlan):
                fast_path_result.options["if_not_exists"] = options.if_not_exists
                fast_path_result.options["skip_population_if_target_exists"] = options.if_not_exists
            return cast("int | None | SqlPlan | SqlOperationResult", fast_path_result)
        plan = _build_create_table_from_sql_plan(
            source_key=options.source_key,
            source_backend=options.source_backend,
            target_key=options.target_key,
            target_backend=options.target_backend,
            target_table=options.target_table,
            source_sql=options.source_sql,
            table_schema=options.table_schema,
            insert_data=options.insert_data,
            drop_target_if_exists=options.drop_target_if_exists,
            gp_distributed_by_key=options.gp_distributed_by_key,
            gp_partitions=options.gp_partitions,
            partition_by=options.partition_by,
            order_by=options.order_by,
            ch_engine=options.ch_engine,
            ch_cluster=options.ch_cluster,
            ch_sharding_key=options.ch_sharding_key,
            ch_only_shard=options.ch_only_shard,
            query_label=options.query_label,
            ddl_properties=options.ddl_properties,
            ch_creation_policy=options.ch_creation_policy,
            ch_replace_table=options.ch_replace_table,
        )
        plan.options["if_not_exists"] = options.if_not_exists
        plan.options["skip_population_if_target_exists"] = options.if_not_exists
        return plan

    def execute_attempt(attempt: int) -> object:
        return _execute_create_table_from_sql_attempt(
            options=options,
            target_adapter=target_adapter,
            attempt=attempt,
        )

    with query_input_scope(options.input_resolution, [source_config, target_config]):
        result = run_retrying_operation(
            operation_name=(
                f"creating table {options.target_key}.{options.target_table} from query"
            ),
            retry_cnt=retry_cnt,
            timeout_increment=timeout_increment,
            operation=execute_attempt,
            context_factory=lambda attempt: SqlOperationContext(
                operation="create_table_from_sql",
                alias=options.target_key,
                backend=options.target_backend,
                phase="create_or_insert",
                target_table=options.target_table,
                retry_attempt=attempt,
                sql_preview=sql_preview(options.source_sql),
            ),
        )
        if isinstance(result, _UnsafeAttemptFailure):
            options.input_resolution["retain_checkpoint"] = True
            annotate_sql_exception(
                result.error,
                SqlOperationContext(
                    operation="create_table_from_sql",
                    alias=options.target_key,
                    backend=options.target_backend,
                    phase="create_or_insert",
                    target_table=options.target_table,
                    retry_attempt=result.attempt,
                    sql_preview=sql_preview(options.source_sql),
                ),
            )
            raise result.error
        return cast("int | None | SqlPlan | SqlOperationResult", result)


def _execute_create_table_from_sql_attempt(
    *,
    options: CreateTableFromSqlOptions,
    target_adapter: Any,
    attempt: int,
) -> object:
    options = cached_query_target(options)
    if options.if_not_exists:
        skipped = skip_existing_query_target(
            options, get_sql_connection, table_exists, _close_connection_quietly, attempt=attempt
        )
        if skipped is not CONTINUE_CREATE:
            return skipped
    if options.setup_sqls:
        return execute_script_attempt(options, target_adapter, attempt)
    if target_adapter.uses_create_table_from_sql_fast_path(
        source_backend=options.source_backend,
        source_key=options.source_key,
        target_key=options.target_key,
    ):
        return _execute_create_table_from_sql_fast_path_attempt(
            options=options,
            target_adapter=target_adapter,
            attempt=attempt,
        )
    return _execute_generic_create_table_from_sql_attempt(
        options=options,
        target_adapter=target_adapter,
        attempt=attempt,
    )


def _execute_create_table_from_sql_fast_path_attempt(
    *,
    options: CreateTableFromSqlOptions,
    target_adapter: Any,
    attempt: int,
) -> object:
    target_existed = False
    if not options.drop_target_if_exists:
        probe_connection = get_sql_connection(options.target_key)
        try:
            target_existed = table_exists(
                options.target_backend,
                probe_connection,
                options.target_table,
                options.target_key,
            )
        finally:
            _close_connection_quietly(
                probe_connection,
                connection_key=options.target_key,
                backend=options.target_backend,
            )
    require_query_target_available(
        existed=target_existed, target=options.target_table, replace=options.ch_replace_table
    )
    ownership = CreationOwnership()
    options.input_resolution["native_population_retry"] = (
        ownership,
        options.input_resolution.get("retry_cnt", 1),
        options.input_resolution.get("timeout_increment", 0),
    )
    try:
        with capture_creation_ownership(ownership):
            fast_path_applied, fast_path_result = _call_create_table_from_sql_fast_path(
                target_adapter=target_adapter,
                options=options,
            )
        if not fast_path_applied:
            raise RuntimeError("Expected the ClickHouse create-table fast path to apply.")
        return fast_path_result
    except Exception as exc:
        if not ownership.submitted and options.ch_creation_policy is not None:
            raise
        if (
            not options.ch_replace_table
            and can_cleanup_created_target(ownership, exc)
            and _cleanup_attempt_target(
                options=options,
                target_adapter=target_adapter,
                target_connection=None,
                owned_resources=query_cleanup_resources(ownership, options.target_backend),
            )
        ):
            raise
        record_target_recovery(ownership, exc, options.target_table)
        return _UnsafeAttemptFailure(exc, attempt)


def _execute_generic_create_table_from_sql_attempt(
    *,
    options: CreateTableFromSqlOptions,
    target_adapter: Any,
    attempt: int,
    source_connection: Any | None = None,
) -> object:
    target_connection: Any | None = None
    inserted_rows: int | None = None
    delegate_transfer = False
    target_column_types: dict[str, str] = {}
    ownership = CreationOwnership()
    mutation_started = False
    query_connection_ref: dict[str, Any] | None = None
    target_query_ref: dict[str, Any] | None = None
    operation_metadata = SqlOperationMetadata(query_label=options.query_label)

    try:
        with tracked_sql_operation(
            metadata=operation_metadata,
            operation_name="create_table_from_sql",
            alias=options.target_key,
            backend=options.target_backend,
            phase="create_or_insert",
            retry_attempt=attempt,
            query_label=options.query_label,
            preview_sql=options.source_sql,
        ):
            if source_connection is None and (
                options.source_key == options.target_key
                or cached_query_schema(options.input_resolution) is None
            ):
                source_connection = get_sql_connection(options.source_key)
            target_connection = (
                source_connection
                if options.source_key == options.target_key
                else get_sql_connection(options.target_key)
            )

            time_print(
                "Inspecting source query schema",
                connection=options.source_key,
                backend=options.source_backend,
            )
            source_schema = (
                cached_query_schema(options.input_resolution)
                or options.input_resolution.get("script_source_schema")
                or inspect_source_query_schema(
                    options.source_backend,
                    source_connection,
                    apply_query_label(options.source_sql, options.query_label),
                )
            )
            if options.setup_sqls and not options.insert_data:
                commit_source_setup(get_backend_adapter(options.source_backend), source_connection)
            source_columns = validate_query_columns(
                options, source_schema, target_adapter, _validate_source_columns
            )

            if options.table_schema is None:
                target_column_types = map_source_schema_to_target(
                    source_schema,
                    options.target_backend,
                    source_backend=options.source_backend,
                )
            else:
                target_column_types = validate_table_schema_columns(
                    options.table_schema,
                    source_columns,
                )
            target_existed_before_attempt = (
                False
                if options.drop_target_if_exists
                else table_exists(
                    options.target_backend,
                    target_connection,
                    options.target_table,
                    options.target_key,
                )
            )
            require_query_target_available(
                existed=target_existed_before_attempt,
                target=options.target_table,
                replace=options.ch_replace_table,
            )
            query_connection_ref = {"connection": source_connection}
            target_query_ref = (
                query_connection_ref
                if options.source_key == options.target_key
                else {"connection": target_connection}
            )
            source_guard = options.input_resolution.get("script_source_guard")
            if source_guard is not None and cached_query_schema(options.input_resolution) is None:
                source_guard(source_connection)
            prepared = prepare_generic_query_input(
                options, query_connection_ref, source_schema, target_query_ref
            )
            source_connection = query_connection_ref["connection"]
            if options.source_key == options.target_key:
                target_connection = source_connection
            if prepared is not None:
                target_column_types = prepared.schema
            mutation_started = options.drop_target_if_exists
            if mutation_started:
                mark_query_input_mutation(options.input_resolution)
            target_exists_before_drop = target_adapter.prepare_existing_target_for_create_from_sql(
                target_connection,
                options.target_table,
                drop_target_if_exists=options.drop_target_if_exists,
                ch_cluster=options.ch_cluster,
                ch_only_shard=options.ch_only_shard,
                query_label=options.query_label,
                connection_key=options.target_key,
                ch_retry_per_host_drops=options.ch_retry_per_host_drops,
            )

            create_kwargs: dict[str, Any] = {
                "table_schema": target_column_types,
                "query_label": options.query_label,
                "ddl_properties": options.ddl_properties,
                "ch_creation_policy": options.ch_creation_policy,
            }
            create_kwargs.update(
                target_adapter.build_create_from_sql_target_create_kwargs(
                    gp_distributed_by_key=options.gp_distributed_by_key,
                    gp_partitions=options.gp_partitions,
                    partition_by=options.partition_by,
                    order_by=options.order_by,
                    ch_engine=options.ch_engine,
                    ch_cluster=options.ch_cluster,
                    ch_sharding_key=options.ch_sharding_key,
                    ch_only_shard=options.ch_only_shard,
                    drop_target_if_exists=options.drop_target_if_exists,
                    target_exists_before_drop=target_exists_before_drop,
                )
            )
            # Any authorized old-layout drop already happened above. A new
            # target must be acquired by plain CREATE, including replacement.
            create_kwargs["ch_replace_table"] = options.ch_replace_table
            create_kwargs["on_resource_created"] = acknowledge_created_resource
            create_kwargs["on_scoped_resource_created"] = acknowledge_created_table_resource

            mutation_started = True
            mark_query_input_mutation(options.input_resolution)
            with capture_creation_ownership(ownership):
                _create_sql_table_with_connection(
                    options.target_backend,
                    target_connection,
                    options.target_table,
                    None,
                    connection_key=options.target_key,
                    **create_kwargs,
                )
            require_created_target_acknowledgement(ownership, replace=options.ch_replace_table)

            if not options.insert_data:
                if options.return_metadata:
                    return SqlOperationResult(
                        rows=None,
                        metadata=operation_metadata,
                    )
                return None

            if prepared is not None and prepared.frozen:
                prepared.options.input_resolution["publication_ownership"] = ownership
                prepared.options.input_resolution["publication_empty_target"] = True
                prepared.options.input_resolution["publication_open_connection"] = (
                    get_sql_connection
                )
                inserted_rows = replay_query_input(prepared, target_query_ref, operation_metadata)
            elif target_adapter.should_insert_create_table_from_sql_directly(
                source_backend=options.source_backend,
                source_key=options.source_key,
                target_key=options.target_key,
            ):
                inserted_rows = insert_from_query(
                    options.target_backend,
                    target_connection,
                    options.target_table,
                    direct_native_query_sql(prepared)
                    if prepared is not None
                    else options.source_sql,
                    target_column_types,
                    query_label=options.query_label,
                )
            else:
                delegate_transfer = True
    except Exception as exc:
        if not mutation_started:
            if source_connection is not None:
                get_backend_adapter(options.source_backend).rollback_quietly(source_connection)
            raise
        if (
            not options.ch_replace_table
            and can_cleanup_created_target(ownership, exc)
            and _cleanup_attempt_target(
                options=options,
                target_adapter=target_adapter,
                target_connection=target_connection,
                owned_resources=query_cleanup_resources(ownership, options.target_backend),
            )
        ):
            raise
        record_target_recovery(ownership, exc, options.target_table)
        return _UnsafeAttemptFailure(exc, attempt)
    finally:
        if query_connection_ref is not None:
            source_connection = query_connection_ref["connection"]
        if target_query_ref is not None:
            target_connection = target_query_ref["connection"]
        _close_connections(
            source_connection=source_connection,
            source_key=options.source_key,
            source_backend=options.source_backend,
            target_connection=target_connection,
            target_key=options.target_key,
            target_backend=options.target_backend,
        )

    if delegate_transfer:
        transfer_kwargs: dict[str, object] = {
            "from_db": options.source_key,
            "to_db": options.target_key,
            "from_sql": options.source_sql,
            "to_table": options.target_table,
            "write_mode": "append",
            "gp_distributed_by_key": options.gp_distributed_by_key,
            "trino_insert_chunk_size": options.trino_insert_chunk_size,
            "partition_by": options.partition_by,
            "order_by": options.order_by,
            "ch_engine": options.ch_engine,
            "ch_sharding_key": options.ch_sharding_key,
            "retry_cnt": 1,
            "timeout_increment": 0,
            "full_retry_cnt": 1,
            "full_timeout_increment": 0,
        }
        if options.setup_sqls:
            transfer_kwargs["ignore_source_staging"] = True
        if options.ch_creation_policy is not None:
            transfer_kwargs.update(
                {
                    "ch_shard_on_cluster": options.ch_creation_policy.shard_on_cluster,
                    "ch_distributed_on_cluster": (
                        options.ch_creation_policy.distributed_on_cluster
                    ),
                    "ch_distributed_cluster": (options.ch_creation_policy.distributed_cluster),
                }
            )
        if options.ch_only_shard:
            transfer_kwargs["ch_only_shard"] = True
        if options.query_label is not None:
            transfer_kwargs["query_label"] = options.query_label
        if options.table_schema is not None:
            transfer_kwargs["table_schema"] = target_column_types
        if options.return_metadata:
            transfer_kwargs["return_metadata"] = options.return_metadata
        try:
            return transfer_table(**transfer_kwargs)
        except Exception as exc:
            if (
                not options.ch_replace_table
                and can_cleanup_created_target(ownership, exc)
                and _cleanup_attempt_target(
                    options=options,
                    target_adapter=target_adapter,
                    target_connection=None,
                    owned_resources=query_cleanup_resources(ownership, options.target_backend),
                )
            ):
                raise
            record_target_recovery(ownership, exc, options.target_table)
            return _UnsafeAttemptFailure(exc, attempt)
    if options.return_metadata:
        operation_metadata.source_rows = inserted_rows
        operation_metadata.inserted_rows = inserted_rows
        operation_metadata.affected_rows = inserted_rows
        return SqlOperationResult(
            rows=inserted_rows,
            metadata=operation_metadata,
        )
    return inserted_rows


def _cleanup_attempt_target(
    *,
    options: CreateTableFromSqlOptions,
    target_adapter: Any,
    target_connection: Any | None,
    owned_resources: Sequence[str | CreatedTableResource] = (),
) -> bool:
    if not owned_resources:
        return False
    cleanup_error: Exception | None = None
    if target_connection is not None:
        try:
            target_adapter.rollback_quietly(target_connection)
            _drop_attempt_target(
                options=options,
                target_adapter=target_adapter,
                target_connection=target_connection,
                owned_resources=owned_resources,
            )
            return True
        except Exception as exc:
            cleanup_error = exc

    fresh_connection: Any | None = None
    try:
        fresh_connection = get_sql_connection(options.target_key)
        _drop_attempt_target(
            options=options,
            target_adapter=target_adapter,
            target_connection=fresh_connection,
            owned_resources=owned_resources,
        )
        cleanup_error = None
        return True
    except Exception as exc:
        cleanup_error = exc
        return False
    finally:
        if fresh_connection is not None:
            _close_connection_quietly(
                fresh_connection,
                connection_key=options.target_key,
                backend=options.target_backend,
            )
        if cleanup_error is not None:
            _warn_runtime_quietly(
                f"Could not remove partial target {options.target_table!r} after a "
                f"failed create-table attempt: {cleanup_error}",
                stacklevel=3,
            )


def _drop_attempt_target(
    *,
    options: CreateTableFromSqlOptions,
    target_adapter: Any,
    target_connection: Any,
    owned_resources: Sequence[str | CreatedTableResource] = (),
) -> None:
    if not owned_resources:
        return
    time_print(
        f"Removing partial target table {options.target_table}",
        connection=options.target_key,
        backend=options.target_backend,
        phase="cleanup",
    )
    unique_resources: list[str | CreatedTableResource] = []
    for resource in owned_resources:
        if resource not in unique_resources:
            unique_resources.append(resource)
    for resource in reversed(unique_resources):
        drop_owned_resource(
            target_adapter,
            target_connection,
            resource,
            logical_stage=options.target_table,
            creation_policy=options.ch_creation_policy,
        )


def _validate_source_columns(columns: Sequence[str]) -> None:
    if not columns:
        raise ValueError("sql must return at least one column.")
    duplicates = [column for column in columns if columns.count(column) > 1]
    if duplicates:
        duplicated_columns = ", ".join(dict.fromkeys(duplicates))
        raise ValueError(f"sql must not return duplicate columns: {duplicated_columns}")


def _validate_backend_options(
    *,
    target_backend: str,
    gp_distributed_by_key: list[str] | None,
    partition_by: list[str] | str | None,
    order_by: list[str] | str | None,
    ch_engine: str,
    ch_cluster: str,
    ch_sharding_key: str,
    ch_only_shard: bool,
    trino_insert_chunk_size: int | None,
) -> None:
    target_adapter = get_backend_adapter(target_backend)
    target_adapter.validate_gp_distributed_by_key_option(
        gp_distributed_by_key,
        option_owner="table_db",
    )
    target_adapter.validate_trino_insert_chunk_size_option(
        trino_insert_chunk_size,
        option_owner="table_db",
    )
    target_adapter.validate_ch_create_table_options(
        option_owner="table_db",
        partition_by=partition_by,
        order_by=order_by,
        ch_engine=ch_engine,
        ch_cluster=ch_cluster,
        ch_sharding_key=ch_sharding_key,
        ch_only_shard=ch_only_shard,
    )


def _normalize_only_shard(ch_only_shard: bool) -> bool:
    if not isinstance(ch_only_shard, bool):
        raise ValueError("ch_only_shard must be a boolean.")
    return ch_only_shard


def _close_connections(
    *,
    source_connection: Any | None,
    source_key: str,
    source_backend: str,
    target_connection: Any | None,
    target_key: str,
    target_backend: str,
) -> None:
    if target_connection is not None and target_connection is not source_connection:
        _close_connection_quietly(
            target_connection,
            connection_key=target_key,
            backend=target_backend,
        )
    if source_connection is not None:
        _close_connection_quietly(
            source_connection,
            connection_key=source_key,
            backend=source_backend,
        )


def _close_connection_quietly(
    connection: Any,
    *,
    connection_key: str,
    backend: str,
) -> None:
    try:
        time_print(
            "Closing connection",
            connection=connection_key,
            backend=backend,
            phase="close",
        )
        connection.close()
    except Exception as exc:
        _warn_runtime_quietly(
            f"Could not close SQL connection {connection_key!r}: {exc}",
            stacklevel=3,
        )


def _warn_runtime_quietly(message: str, *, stacklevel: int) -> None:
    with suppress(RuntimeWarning):
        warnings.warn(message, RuntimeWarning, stacklevel=stacklevel)
