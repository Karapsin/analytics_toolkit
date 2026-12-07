from __future__ import annotations

from analytics_toolkit.sql.execution.backend_options import (
    clear_data_replay_retention,
    preserve_recovery_artifacts,
    require_complete_operation,
)

# ruff: noqa: C901, E721, EM101, EM102, FBT001, I001, PLR0912, TID252, TRY003

from collections.abc import Sequence
from typing import TYPE_CHECKING, Any

import pandas as pd

from .dataframe_views import ordered_column_view

from analytics_toolkit.sql.backends.trino.storage import parquet_storage_options
from analytics_toolkit.sql.backends.stage_ownership import drop_owned_resource
from tqdm import tqdm

from analytics_toolkit.general import time_print

if TYPE_CHECKING:
    from collections.abc import Mapping

from analytics_toolkit.sql.ddl.api import _gp_partition_plan_option
from analytics_toolkit.sql.dml.ddl_options import resolve_operation_ddl

from ...backends import get_backend_adapter
from ...backends.upsert import prepare_upsert_target
from ...backends.native_values import (
    dataframe_key_validation_frames,
    timestamp_capability_plan_options,
)
from ...connection.config import get_connection_config
from ...connection.errors import (
    SqlOperationContext,
    sql_preview,
)
from ...connection.get_sql_connection import get_sql_connection
from ...ddl.api import (
    _build_create_table_sqls,
    _create_sql_table_with_connection,
)
from ...ddl.identifiers import column_list_sql
from ...ddl.schema import (
    normalize_table_schema,
    validate_table_schema_columns,
)
from ...core.prepared_frames import prepared_frame_scope
from ...execution.operation_runner import (
    run_retrying_operation,
    timed_public_sql_function,
    tracked_sql_operation,
    validate_progress_option,
    validate_retry_options,
)
from ...execution.plan_steps import (
    add_analyze_step,
    add_cleanup_stage_step,
    add_clear_target_steps,
    add_count_step,
    add_create_table_steps,
    add_drop_target_steps,
    add_insert_from_stage_step,
    add_load_stage_step,
)
from ...execution.plans import SqlOperationMetadata, SqlOperationResult, SqlPlan
from ...execution.upsert_state import bind_upsert_state
from ..transfer.flow.stage_identity import resolve_destination_identity
from ...execution.validation import validate_optional_positive_int
from ..table._basic_ops import (
    count_table_rows,
    get_table_column_types,
    insert_from_table,
    table_exists,
)
from ..table.maintenance import (
    analyze_table,
    drop_table_with_retry,
)
from ..table.table_validation import (
    effective_upsert_key_columns,
    normalize_key_columns,
    normalize_upsert_partition_column,
    validate_complete_upsert_columns,
    validate_key_columns_in_columns,
    validate_stage_append_keys,
    validate_stage_target_key_overlap as _validate_stage_target_key_overlap,
    validate_stage_uniqueness,
    validate_upsert_partition_column_in_columns,
)
from ..table.write_modes import (
    apply_target_write_mode,
    build_upsert_stage_sqls,
    finalize_stage_table,
    upsert_stage_table,
)
from .profile_stream import profile_converted_dataframe
from .type_validation import (
    _validated_dataframe_profiles,
    convert_dataframe_schema,
    normalize_dataframe_columns,
    validate_dataframe_schema,
)
from .client_validation import (
    client_creation_schema,
    client_input_dataframe,
    client_validation_pending,
    prepare_load_client_values,
)
from analytics_toolkit.sql.dml.destination_context import (
    freeze_destination_timezone,
    infer_dataframe_write_schema,
    prepare_dataframe_write_context,
)
from ..empty_source import (
    EmptySourceError,
    EmptySourcePolicy,
    resolve_empty_source_policy,
    validate_empty_source_policy,
)
from ..transfer.flow.parquet_stage import (
    PARQUET_STAGE_DEFAULT_MAX_ROW_GROUP_SIZE,
    build_create_parquet_stage_table_sql,
    build_stage_external_location,
    cleanup_parquet_stage_location,
    ensure_parquet_staging_dependencies,
    write_dataframe_to_parquet_stage,
)
from ..transfer.runtime.retry import (
    replace_connection,
    rollback_quietly,
    run_with_fresh_connection,
    run_with_retry,
)
from ..transfer.staging import _sanitize_transfer_staging_username
from .json_values import (
    attach_json_dataframe,
    convert_prepared_load_dataframe,
    prepare_initial_json_dataframe,
    prepare_json_dataframe,
    retain_json_dataframe,
)
from .load_sql_table import insert_table_batch
from .models import LoadOptions, LoadState
from .key_validation import validate_key_nulls, validate_source_keys
from .owned_payload import (
    inferred_load_schema,
    prepare_owned_load_dataframe,
    retain_prepared_load_error,
)
from .native_assignment import (
    _own_assignment_resource,
    assignment_required,
    assignment_validation_pending,
    can_cleanup_assignment,
    checkpoint_options,
    has_assignment_checkpoint,
    insert_checkpoint_rows,
    load_input_dataframe,
    prepare_load_profiles,
    publish_assignment_checkpoint,
    record_assignment_configuration,
    require_assignment_identity,
    require_assignment_session_context,
    require_load_timestamp_capabilities,
    run_assignment_operation,
    validated_local_profiles,
)
from .stage import (
    STAGE_TABLE_NAME_MAX_ATTEMPTS,
    build_stage_table_name,
    cleanup_stage_table_with_retry,
    create_stage_table,
)
from .resource_ownership import (
    attach_resource_diagnostics,
    cleanup_created_load_target,
    cleanup_owned_load_stages,
    scoped_creation_kwargs,
)

validate_stage_target_key_overlap = _validate_stage_target_key_overlap


@timed_public_sql_function
@prepared_frame_scope()
def load_df(
    db_key: str,
    destination_table: str,
    df: pd.DataFrame,
    append: bool = False,
    write_mode: str | None = None,
    gp_distributed_by_key: str | Sequence[str] | None = None,
    gp_partitions: Mapping[str, Any] | None = None,
    key_columns: str | Sequence[str] | None = None,
    upsert_partition_column: str | None = None,
    retry_cnt: int = 5,
    timeout_increment: float = 5,
    trino_insert_chunk_size: int | None = None,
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
    ch_retry_per_host_drops: bool = True,
    dry_run: bool = False,
    return_sql: bool = False,
    return_metadata: bool = False,
    query_label: str | None = None,
    gp_insert_chunk_size: int | None = None,
    progress: bool = False,
    table_schema: dict[str, str] | None = None,
    empty_source_policy: EmptySourcePolicy | None = None,
) -> int | SqlPlan | SqlOperationResult:
    if not isinstance(df, pd.DataFrame):
        raise TypeError("df must be a pandas DataFrame.")
    df = normalize_dataframe_columns(df)
    validate_retry_options(retry_cnt, timeout_increment)
    validate_optional_positive_int(
        trino_insert_chunk_size,
        "trino_insert_chunk_size",
    )
    validate_optional_positive_int(
        gp_insert_chunk_size,
        "gp_insert_chunk_size",
    )
    _validate_progress(progress)

    options = _build_load_options(
        db_key=db_key,
        destination_table=destination_table,
        append=append,
        write_mode=write_mode,
        empty_source_policy=empty_source_policy,
        gp_distributed_by_key=gp_distributed_by_key,
        gp_partitions=gp_partitions,
        key_columns=key_columns,
        upsert_partition_column=upsert_partition_column,
        trino_insert_chunk_size=trino_insert_chunk_size,
        partition_by=partition_by,
        order_by=order_by,
        ch_engine=ch_engine,
        ch_cluster=ch_cluster,
        ch_sharding_key=ch_sharding_key,
        ch_distributed_table=ch_distributed_table,
        ch_distributed_engine_template=ch_distributed_engine_template,
        ch_distributed_cluster=ch_distributed_cluster,
        ch_shard_on_cluster=ch_shard_on_cluster,
        ch_distributed_on_cluster=ch_distributed_on_cluster,
        ch_ddl_ready_timeout_seconds=ch_ddl_ready_timeout_seconds,
        ch_ddl_wait_policy=ch_ddl_wait_policy,
        ch_only_shard=ch_only_shard,
        ch_retry_per_host_drops=ch_retry_per_host_drops,
        query_label=query_label,
        gp_insert_chunk_size=gp_insert_chunk_size,
        table_schema=table_schema,
        retry_cnt=retry_cnt,
        timeout_increment=timeout_increment,
    )

    df, prepared_json_dataframe = prepare_initial_json_dataframe(
        df, options.table_schema, options.connection_backend
    )

    if dry_run or return_sql:
        return build_load_df_plan(options, df)

    operation_metadata = SqlOperationMetadata(
        source_rows=len(df),
        query_label=options.query_label,
    )
    preview_sql = _load_df_preview_sql(options, df)

    retained_upsert_state: LoadState | None = None

    def operation(attempt: int) -> int | SqlOperationResult:
        nonlocal retained_upsert_state, prepared_json_dataframe
        state: LoadState | None = retained_upsert_state
        operation_error: BaseException | None = None
        try:
            with tracked_sql_operation(
                metadata=operation_metadata,
                operation_name="load_df",
                alias=options.connection_key,
                backend=options.connection_backend,
                phase="load",
                retry_attempt=attempt,
                query_label=options.query_label,
                preview_sql=preview_sql,
            ):
                if state is None:
                    state = _run_load_target_action(
                        options,
                        "target_state",
                        lambda connection_ref: _initialize_load_state(
                            options,
                            connection_ref["connection"],
                        ),
                    )
                    attempt_df = _validated_load_input(options, state, prepared_json_dataframe, df)
                    if attempt_df.empty:
                        empty_result = _handle_empty_dataframe_load(
                            options,
                            state,
                            attempt_df,
                            operation_metadata=operation_metadata,
                            return_metadata=return_metadata,
                        )
                        if empty_result is not None:
                            return empty_result
                    _run_load_target_action(
                        options,
                        "prepare_target",
                        lambda connection_ref: _prepare_load_target(
                            options=options,
                            state=state,
                            connection=connection_ref["connection"],
                            df=attempt_df,
                        ),
                    )

                input_df, operation_metadata.type_resolutions = load_input_dataframe(
                    options,
                    state,
                    df,
                    lambda: _run_load_target_action(
                        options,
                        "prepare_target",
                        lambda ref: _prepare_load_target(
                            options=options,
                            state=state,
                            connection=ref["connection"],
                            df=df,
                        ),
                    ),
                    lambda opts, target_state, frame: client_input_dataframe(
                        opts, target_state, frame, convert_prepared_load_dataframe
                    ),
                )
                progress_bar = _make_load_progress_bar(
                    total=len(input_df),
                    options=options,
                    progress=progress,
                )
                progress_tracker = _ProgressTracker(progress_bar)
                try:
                    if state.upsert_checkpoint.prepared:
                        _resume_load_upsert(
                            checkpoint_options(options, state)
                            if state.native_assignment_checkpoint is not None
                            else options,
                            state,
                            input_df,
                        )
                        inserted_rows = len(input_df)
                    else:
                        inserted_rows = _load_dataframe(
                            options=options,
                            state=state,
                            df=input_df,
                            on_progress=progress_tracker.update,
                        )
                    progress_tracker.complete_to(inserted_rows)
                finally:
                    progress_bar.close()

                _run_load_target_action(
                    options,
                    "analyze_target",
                    lambda connection_ref: _analyze_load_target(
                        options,
                        connection_ref["connection"],
                    ),
                )
                time_print(
                    f"Finished loading DataFrame into "
                    f"{options.destination_table}: "
                    f"{inserted_rows} row(s)"
                )
                return _build_load_result(
                    options=options,
                    state=state,
                    source_rows=len(input_df),
                    inserted_rows=inserted_rows,
                    operation_metadata=operation_metadata,
                    return_metadata=return_metadata,
                )
        except BaseException as exc:
            operation_error = exc
            raise
        finally:
            prepared_json_dataframe = retain_json_dataframe(state, prepared_json_dataframe)
            retained_upsert_state = _retain_or_cleanup_load(options, state, operation_error)

    def context(attempt: int) -> SqlOperationContext:
        return SqlOperationContext(
            operation="load_df",
            alias=options.connection_key,
            backend=options.connection_backend,
            phase="load",
            target_table=options.destination_table,
            retry_attempt=attempt,
            sql_preview=sql_preview(options.destination_table),
        )

    return run_assignment_operation(
        options,
        operation,
        context,
        lambda: retained_upsert_state,
        (run_retrying_operation, _cleanup_load),
    )


def _build_load_options(
    db_key: str,
    destination_table: str,
    append: bool,
    write_mode: str | None,
    gp_distributed_by_key: str | Sequence[str] | None,
    key_columns: str | Sequence[str] | None,
    gp_partitions: Mapping[str, Any] | None = None,
    upsert_partition_column: str | None = None,
    trino_insert_chunk_size: int | None = None,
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
    ch_retry_per_host_drops: bool = True,
    query_label: str | None = None,
    gp_insert_chunk_size: int | None = None,
    table_schema: dict[str, str] | None = None,
    retry_cnt: int = 5,
    timeout_increment: float = 5,
    empty_source_policy: EmptySourcePolicy | None = None,
) -> LoadOptions:
    config = get_connection_config(db_key)
    adapter = get_backend_adapter(config.backend)
    target_defaults = adapter.target_connection_defaults(config)
    resolved_write_mode = _resolve_load_write_mode(
        config.backend,
        append=append,
        write_mode=write_mode,
    )
    retry_per_host_drops = adapter.resolve_ch_retry_per_host_drops(bool(ch_retry_per_host_drops))
    normalized_partition_by = adapter.normalize_ch_columns_or_expression(
        partition_by,
        "partition_by",
    )
    normalized_gp_partitions = adapter.normalize_gp_partitions_option(
        gp_partitions,
        partition_by=normalized_partition_by,
        option_owner="db_key",
    )
    ddl = resolve_operation_ddl(
        config,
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
    resolved_destination_table = destination_table.strip()
    if not resolved_destination_table:
        raise ValueError("destination_table must not be empty.")
    options = LoadOptions(
        connection_key=config.connection_key,
        connection_backend=config.backend,
        destination_table=resolved_destination_table,
        destination_hash=resolve_destination_identity(
            resolved_destination_table,
            config.backend,
        ).hash_prefix,
        table_schema=normalize_table_schema(table_schema),
        append=resolved_write_mode == "append",
        write_mode=resolved_write_mode,
        empty_source_policy=validate_empty_source_policy(empty_source_policy),
        gp_distributed_by_key=normalize_key_columns(
            gp_distributed_by_key,
            "gp_distributed_by_key",
        ),
        gp_partitions=normalized_gp_partitions,
        key_columns=(
            effective_upsert_key_columns(
                normalize_key_columns(key_columns),
                normalize_upsert_partition_column(upsert_partition_column),
            )
            if resolved_write_mode == "upsert"
            else normalize_key_columns(key_columns)
        ),
        upsert_partition_column=normalize_upsert_partition_column(upsert_partition_column),
        trino_upsert_partition_drop_sql_template=(
            target_defaults.upsert_partition_drop_sql_template
        ),
        trino_insert_chunk_size=(
            trino_insert_chunk_size
            if trino_insert_chunk_size is not None
            else target_defaults.insert_chunk_size
        ),
        partition_by=normalized_partition_by,
        order_by=adapter.normalize_ch_columns_or_expression(
            order_by,
            "order_by",
        ),
        ch_engine=(
            ddl.regular_ch_policy.shard_engine
            if ddl.regular_ch_policy
            else ch_engine or "ReplicatedMergeTree"
        ),
        ch_cluster=(
            ddl.regular_ch_policy.distributed_cluster
            or ddl.regular_ch_policy.shard_on_cluster
            or "{cluster}"
            if ddl.regular_ch_policy
            else ch_cluster or "{cluster}"
        ),
        ch_sharding_key=(
            ddl.regular_ch_policy.sharding_key or "rand()"
            if ddl.regular_ch_policy
            else ch_sharding_key or "rand()"
        ),
        ch_only_shard=_normalize_only_shard(ch_only_shard),
        ch_retry_per_host_drops=retry_per_host_drops,
        query_label=query_label,
        gp_insert_chunk_size=gp_insert_chunk_size,
        transfer_staging_schema=config.transfer_staging_schema,
        s3_transfer_staging_schema=getattr(
            config,
            "s3_transfer_staging_schema",
            None,
        ),
        s3_transfer_staging_location=target_defaults.s3_transfer_staging_location,
        parquet_storage_options=parquet_storage_options(config),
        transfer_staging_username=_sanitize_transfer_staging_username(config.user),
        use_parquet_staging=(
            adapter.resolve_transfer_staging_mode(
                None,
                s3_transfer_staging_schema=getattr(config, "s3_transfer_staging_schema", None),
                s3_transfer_staging_location=target_defaults.s3_transfer_staging_location,
            )
            == "parquet"
        ),
        retry_cnt=retry_cnt,
        timeout_increment=timeout_increment,
        regular_ddl_properties=ddl.regular_properties,
        staging_ddl_properties=ddl.staging_properties,
        parquet_ddl_properties=ddl.parquet_properties,
        regular_ch_policy=ddl.regular_ch_policy,
        staging_ch_policy=ddl.staging_ch_policy,
    )

    if options.write_mode == "upsert" and not options.key_columns:
        raise ValueError("key_columns are required for write_mode='upsert'.")
    if (
        options.write_mode == "upsert"
        and adapter.uses_partition_replacement_upsert()
        and options.upsert_partition_column is None
    ):
        raise ValueError(
            "upsert_partition_column is required for write_mode='upsert' "
            "when db_key has type 'trino' or 'ch'."
        )
    if (
        options.write_mode == "upsert"
        and adapter.needs_upsert_partition_drop_template()
        and not options.trino_upsert_partition_drop_sql_template
    ):
        raise ValueError(
            "Trino write_mode='upsert' requires "
            "upsert_partition_drop_sql_template in the target connection config."
        )
    adapter.validate_gp_distributed_by_key_option(
        options.gp_distributed_by_key,
        option_owner="db_key",
    )
    adapter.validate_gp_insert_chunk_size_option(
        options.gp_insert_chunk_size,
        option_owner="db_key",
    )
    adapter.validate_trino_insert_chunk_size_option(
        options.trino_insert_chunk_size,
        option_owner="db_key",
    )
    adapter.validate_ch_create_table_options(
        option_owner="db_key",
        partition_by=options.partition_by,
        order_by=options.order_by,
        ch_engine=options.ch_engine,
        ch_cluster=options.ch_cluster,
        ch_sharding_key=options.ch_sharding_key,
        ch_only_shard=options.ch_only_shard,
    )
    record_assignment_configuration(options, config)
    return options


def _resolve_load_write_mode(
    connection_backend: str,
    *,
    append: bool,
    write_mode: str | None,
) -> str:
    if write_mode is None:
        return "append" if append else "replace"

    normalized = get_backend_adapter(connection_backend).validate_write_mode(write_mode)
    if append and normalized != "append":
        raise ValueError("append=True cannot be combined with write_mode other than 'append'.")
    return normalized


def _normalize_only_shard(ch_only_shard: bool) -> bool:
    if not isinstance(ch_only_shard, bool):
        raise ValueError("ch_only_shard must be a boolean.")
    return ch_only_shard


def _initialize_load_state(options: LoadOptions, connection: Any) -> LoadState:
    target_exists = table_exists(
        options.connection_backend,
        connection,
        options.destination_table,
        connection_key=options.connection_key,
    )
    freeze_destination_timezone(
        options.destination_context, options.connection_backend, connection, options.table_schema
    )
    return LoadState(
        target_exists=target_exists,
        original_target_exists=target_exists,
    )


def _handle_empty_dataframe_load(
    options: LoadOptions,
    state: LoadState,
    df: pd.DataFrame | None = None,
    *,
    operation_metadata: SqlOperationMetadata,
    return_metadata: bool,
) -> int | SqlOperationResult | None:
    del state
    empty_df = df if df is not None else pd.DataFrame()
    effective_write_mode = "append" if getattr(options, "append", False) else options.write_mode
    policy = resolve_empty_source_policy(
        getattr(options, "empty_source_policy", None),
        write_mode=effective_write_mode,
    )
    if policy == "error":
        raise EmptySourceError(
            f"DataFrame for {options.destination_table} is empty and empty_source_policy='error'."
        )
    if policy == "replace":
        if getattr(options, "table_schema", None) is None and any(
            dtype == object for dtype in empty_df.dtypes
        ):
            raise ValueError(
                "table_schema is required to replace a table from an empty DataFrame "
                "with object-typed columns."
            )
        return None

    time_print(f"Keeping {options.destination_table} unchanged for an empty DataFrame")
    if return_metadata:
        operation_metadata.inserted_rows = 0
        operation_metadata.affected_rows = 0
        return SqlOperationResult(rows=0, metadata=operation_metadata)
    return 0


def _validated_load_input(
    options: LoadOptions,
    state: LoadState,
    prepared: pd.DataFrame | None,
    df: pd.DataFrame,
) -> pd.DataFrame:
    frame = attach_json_dataframe(state, prepared, df)
    if options.table_schema is not None and not frame.empty:
        frame = prepare_owned_load_dataframe(options, state, frame)
    _validate_load_dataframe(options, frame)
    return frame


def _validate_load_dataframe(options: LoadOptions, df: pd.DataFrame) -> None:
    if options.table_schema is not None:
        validate_table_schema_columns(options.table_schema, df.columns)
        validator = (
            validated_local_profiles
            if assignment_required(options.table_schema, options.connection_backend)
            else validate_dataframe_schema
        )
        validator(
            df,
            options.table_schema,
            options.connection_backend,
            destination_timezone=options.destination_context.get("destination_timezone"),
            retain_conversion=True,
        )

    if options.gp_distributed_by_key:
        validate_key_columns_in_columns(options.gp_distributed_by_key, df.columns)

    validate_key_columns_in_columns(options.key_columns, df.columns)
    validate_upsert_partition_column_in_columns(
        options.upsert_partition_column,
        df.columns,
    )
    get_backend_adapter(options.connection_backend).validate_ch_columns_in_columns(
        options.partition_by,
        df.columns,
        "partition_by",
        data_name="staged data",
    )
    get_backend_adapter(options.connection_backend).validate_ch_columns_in_columns(
        options.order_by,
        df.columns,
        "order_by",
        data_name="staged data",
    )
    validate_source_keys(
        df, options.key_columns, options.connection_backend, _validate_dataframe_key_uniqueness
    )


def _prepare_load_target(
    *,
    options: LoadOptions,
    state: LoadState,
    connection: Any,
    df: pd.DataFrame,
) -> None:
    if state.prepared_json_dataframe is not None:
        df = state.prepared_json_dataframe
    if options.write_mode == "upsert" and state.original_target_exists:
        state.target_column_types = get_backend_adapter(
            options.connection_backend
        ).get_writable_table_column_types(
            connection, options.destination_table, connection_key=options.connection_key
        )
        columns = validate_complete_upsert_columns(df.columns, state.target_column_types)
        df = ordered_column_view(df, columns)
    elif state.original_target_exists and options.write_mode in {"append", "truncate_insert"}:
        state.target_column_types = get_table_column_types(
            options.connection_backend,
            connection,
            options.destination_table,
            connection_key=options.connection_key,
        )
    prepared = prepare_json_dataframe(
        df, options.table_schema or state.target_column_types, options.connection_backend
    )
    if prepared is not None:
        state.prepared_json_dataframe = prepared
        df = prepared
    prepare_dataframe_write_context(options, state, connection, df)
    df = prepare_owned_load_dataframe(options, state, df)
    null_columns = prepare_load_profiles(
        options,
        state,
        connection,
        df,
        (_validated_dataframe_profiles, convert_dataframe_schema),
        converted_profile_validator=profile_converted_dataframe,
    )
    if state.original_target_exists and options.write_mode in {
        "append",
        "truncate_insert",
        "upsert",
    }:
        get_backend_adapter(options.connection_backend).validate_existing_dataframe_insert_columns(
            connection,
            options.destination_table,
            [str(column) for column in df.columns],
            connection_key=options.connection_key,
            null_columns=null_columns,
            row_count=len(df),
        )
    if options.use_parquet_staging and not df.empty:
        get_backend_adapter(options.connection_backend).validate_dataframe_staging_schema(
            _incoming_column_types(options, state, df), use_parquet=True
        )
    prepare_load_client_values(
        options,
        state,
        connection,
        df,
        (convert_prepared_load_dataframe, _incoming_column_types),
    )
    for key_df in dataframe_key_validation_frames(
        state.client_validated_dataframe if state.client_validated_dataframe is not None else df,
        options.key_columns,
        (state.target_column_types, options.table_schema),
        options.connection_backend,
        destination_timezone=options.destination_context.get("destination_timezone"),
        connection=connection,
    ):
        _validate_dataframe_key_uniqueness(key_df, options.key_columns)
    require_assignment_identity(options, state)
    require_assignment_session_context(options, connection)
    if options.write_mode == "upsert" and state.original_target_exists:
        with bind_upsert_state(connection, state.upsert_checkpoint):
            prepare_upsert_target(
                get_backend_adapter(options.connection_backend),
                connection,
                options.destination_table,
                partition_column=options.upsert_partition_column,
            )
    _apply_load_target_write_mode(options, state, connection)
    _ensure_load_target_table(options, state, connection, df)
    _load_target_column_metadata(options, state, connection, df)
    if state.native_assignment_checkpoint is not None:
        state.native_assignment_target_prepared = True


def _apply_load_target_write_mode(
    options: LoadOptions,
    state: LoadState,
    connection: Any,
) -> None:
    if not state.target_exists:
        get_backend_adapter(options.connection_backend).preflight_new_target(
            connection,
            options.destination_table,
            creation_policy=options.regular_ch_policy,
        )
    if state.original_target_exists and options.write_mode != "append":
        require_complete_operation(
            "Replacing or upserting an existing target requires complete coverage."
        )
    if options.write_mode in {"append", "upsert"}:
        return

    if options.write_mode == "replace" and not options.append and state.target_exists:
        return

    state.target_exists = apply_target_write_mode(
        options.connection_backend,
        connection,
        options.destination_table,
        write_mode=options.write_mode,
        target_exists=state.target_exists,
        replace_existing_non_ch="drop",
        ch_cluster=options.ch_cluster,
        connection_label=options.connection_key,
        drop_missing_ch_truncate_target=False,
        query_label=options.query_label,
        connection_key=options.connection_key,
        ch_retry_per_host_drops=options.ch_retry_per_host_drops,
        ch_only_shard=options.ch_only_shard,
    )


def _ensure_load_target_table(
    options: LoadOptions,
    state: LoadState,
    connection: Any,
    df: pd.DataFrame,
) -> None:
    adapter = get_backend_adapter(options.connection_backend)
    if options.write_mode == "replace" and not options.append and state.original_target_exists:
        return
    if not adapter.should_ensure_load_target_table(state.target_exists, connection=connection):
        return

    _create_load_target_table(options, state, connection, df)
    state.target_exists = True


def _create_load_target_table(
    options: LoadOptions,
    state: LoadState,
    connection: Any,
    df: pd.DataFrame,
) -> None:
    create_kwargs: dict[str, Any] = {}
    acknowledged: list[str] = []
    if not state.target_exists:

        def record_target(resource: str) -> None:
            acknowledged.append(resource)
            state.owned_target_resources.append(resource)
            options.destination_context.setdefault("native_assignment_owned_resources", []).append(
                resource
            )

        create_kwargs["on_resource_created"] = record_target
        create_kwargs.update(scoped_creation_kwargs(options, state, target=True))
    if options.query_label is not None:
        create_kwargs["query_label"] = options.query_label
    client_schema = client_creation_schema(options) or inferred_load_schema(options)
    if (
        options.table_schema is not None
        or client_schema is not None
        or options.destination_context.get("context_inferred_schema")
    ):
        create_kwargs["table_schema"] = (
            options.table_schema or client_schema or options.destination_context["inferred_schema"]
        )
    create_kwargs.update(
        get_backend_adapter(options.connection_backend).build_load_target_create_kwargs(
            gp_distributed_by_key=options.gp_distributed_by_key,
            gp_partitions=options.gp_partitions,
            partition_by=options.partition_by,
            order_by=options.order_by,
            ch_engine=options.ch_engine,
            ch_cluster=options.ch_cluster,
            ch_sharding_key=options.ch_sharding_key,
            ch_only_shard=options.ch_only_shard,
            write_mode=options.write_mode,
            original_target_exists=state.original_target_exists,
        )
    )
    if options.regular_ddl_properties:
        create_kwargs["ddl_properties"] = options.regular_ddl_properties
    if options.regular_ch_policy is not None:
        create_kwargs["ch_creation_policy"] = options.regular_ch_policy

    _create_sql_table_with_connection(
        options.connection_backend,
        connection,
        options.destination_table,
        None if create_kwargs.get("table_schema") is not None else df,
        connection_key=options.connection_key,
        **create_kwargs,
    )
    if acknowledged:
        state.target_created_by_operation = True
    options.destination_context["load_timestamp_target_acknowledged"] = True


def _load_target_column_metadata(
    options: LoadOptions,
    state: LoadState,
    connection: Any,
    df: pd.DataFrame,
) -> None:
    if state.target_column_types is not None and state.original_target_exists:
        return
    if options.write_mode == "replace" and not options.append and state.original_target_exists:
        state.target_column_types = options.table_schema or infer_dataframe_write_schema(
            df, options.connection_backend, options.destination_context
        )
        return
    if options.write_mode == "upsert" and state.original_target_exists:
        return
    if get_backend_adapter(
        options.connection_backend,
    ).requires_load_target_column_metadata(
        write_mode=options.write_mode,
        original_target_exists=state.original_target_exists,
    ):
        state.target_column_types = get_table_column_types(
            options.connection_backend,
            connection,
            options.destination_table,
            connection_key=options.connection_key,
        )


def _analyze_load_target(options: LoadOptions, connection: Any) -> None:
    if options.query_label is None:
        analyze_table(
            connection_type=options.connection_backend,
            connection=connection,
            table_name=options.destination_table,
        )
        return

    analyze_table(
        connection_type=options.connection_backend,
        connection=connection,
        table_name=options.destination_table,
        query_label=options.query_label,
    )


def _build_load_result(
    *,
    options: LoadOptions,
    state: LoadState,
    source_rows: int,
    inserted_rows: int,
    operation_metadata: SqlOperationMetadata,
    return_metadata: bool,
) -> int | SqlOperationResult:
    if not return_metadata:
        return inserted_rows

    return SqlOperationResult(
        rows=inserted_rows,
        metadata=_build_load_metadata(
            options=options,
            state=state,
            source_rows=source_rows,
            inserted_rows=inserted_rows,
            operation_metadata=operation_metadata,
        ),
    )


def build_load_df_plan(options: LoadOptions, df: pd.DataFrame) -> SqlPlan:
    adapter = get_backend_adapter(options.connection_backend)
    uses_partition_replacement_upsert = adapter.uses_partition_replacement_upsert()
    pending_layout = adapter.supports_distributed_table_targets() and options.write_mode in {
        "replace",
        "truncate_insert",
        "upsert",
    }
    metadata = SqlOperationMetadata(
        source_rows=len(df),
        staged_rows=(
            len(df)
            if options.use_parquet_staging or (options.append and options.key_columns)
            else None
        ),
        inserted_rows=len(df),
        affected_rows=len(df),
    )
    plan = SqlPlan(
        operation="load_df",
        target_alias=options.connection_key,
        target_backend=options.connection_backend,
        target_table=options.destination_table,
        options={
            "write_mode": options.write_mode,
            "empty_source_policy": options.empty_source_policy,
            "append": options.append,
            "key_columns": options.key_columns,
            "upsert_partition_column": options.upsert_partition_column,
            "upsert_requires_complete_writable_rows": options.write_mode == "upsert",
            "pending_existing_layout_verification": pending_layout,
            "pending_resource_scope_resolution": pending_layout,
            "execution_requires": (
                "Verify the existing destination layout and actual resource scopes before mutation."
                if pending_layout
                else None
            ),
            "gp_distributed_by_key": options.gp_distributed_by_key,
            "gp_partitions": _gp_partition_plan_option(options.gp_partitions),
            "trino_insert_chunk_size": options.trino_insert_chunk_size,
            "gp_insert_chunk_size": options.gp_insert_chunk_size,
            "table_schema": options.table_schema,
            "native_assignment_validation_pending": assignment_validation_pending(options),
            "pending_client_write_validation": client_validation_pending(options, df),
            "partition_by": options.partition_by,
            "order_by": options.order_by,
            "ch_engine": options.ch_engine,
            "ch_cluster": options.ch_cluster,
            "ch_sharding_key": options.ch_sharding_key,
            "ch_only_shard": options.ch_only_shard,
            "ch_ddl_wait_policy": (
                options.regular_ch_policy.ddl_wait_policy
                if options.regular_ch_policy is not None
                else None
            ),
            "transfer_staging_schema": options.transfer_staging_schema,
            "s3_transfer_staging_schema": (options.s3_transfer_staging_schema),
            "s3_transfer_staging_location": options.s3_transfer_staging_location,
            "use_parquet_staging": options.use_parquet_staging,
        },
        metadata=metadata,
    )
    plan.options.update(
        timestamp_capability_plan_options(
            options.connection_backend,
            options.table_schema or {},
        )
    )

    if df.empty:
        empty_policy = resolve_empty_source_policy(
            options.empty_source_policy,
            write_mode=("append" if options.append else options.write_mode),
        )
        if empty_policy == "error":
            raise EmptySourceError(
                f"DataFrame for {options.destination_table} is empty and "
                "empty_source_policy='error'."
            )
        if empty_policy == "keep":
            return plan
        if options.table_schema is None and any(dtype == object for dtype in df.dtypes):
            raise ValueError(
                "table_schema is required to replace a table from an empty DataFrame "
                "with object-typed columns."
            )

    if options.write_mode == "replace" and not pending_layout:
        add_drop_target_steps(
            plan,
            alias=options.connection_key,
            backend=options.connection_backend,
            table_name=options.destination_table,
            ch_cluster=options.ch_cluster,
            query_label=options.query_label,
            ch_only_shard=options.ch_only_shard,
        )
    elif options.write_mode == "truncate_insert" and not pending_layout:
        add_clear_target_steps(
            plan,
            alias=options.connection_key,
            backend=options.connection_backend,
            table_name=options.destination_table,
            query_label=options.query_label,
            include_ch_shard=(
                adapter.supports_distributed_table_targets() and not options.ch_only_shard
            ),
            ch_cluster=options.ch_cluster,
            ch_only_shard=options.ch_only_shard,
        )

    if options.write_mode in {
        "replace",
        "truncate_insert",
    } or adapter.should_ensure_load_target_table(target_exists=True):
        create_kwargs = adapter.build_load_target_create_kwargs(
            gp_distributed_by_key=options.gp_distributed_by_key,
            gp_partitions=options.gp_partitions,
            partition_by=options.partition_by,
            order_by=options.order_by,
            ch_engine=options.ch_engine,
            ch_cluster=options.ch_cluster,
            ch_sharding_key=options.ch_sharding_key,
            ch_only_shard=options.ch_only_shard,
            write_mode=options.write_mode,
            original_target_exists=options.write_mode == "replace",
        )
        add_create_table_steps(
            plan,
            _build_create_table_sqls(
                options.connection_backend,
                options.destination_table,
                df,
                table_schema=options.table_schema,
                query_label=options.query_label,
                ddl_properties=options.regular_ddl_properties,
                ch_creation_policy=options.regular_ch_policy,
                **create_kwargs,
            ),
            alias=options.connection_key,
            backend=options.connection_backend,
            table_name=options.destination_table,
        )

    if options.use_parquet_staging and not df.empty:
        _add_parquet_load_plan_steps(plan, options, df, metadata)
    elif options.write_mode == "upsert":
        stage_table = _dry_run_load_stage_name(options, "dry_run")
        final_stage_table = _dry_run_load_stage_name(options, "upsert_final__dry_run")
        metadata.stage_table = stage_table
        add_create_table_steps(
            plan,
            _build_create_table_sqls(
                options.connection_backend,
                stage_table,
                df,
                table_schema=options.table_schema,
                gp_distributed_by_key=options.gp_distributed_by_key,
                query_label=options.query_label,
                ddl_properties=options.staging_ddl_properties,
                ch_creation_policy=options.staging_ch_policy,
            ),
            alias=options.connection_key,
            backend=options.connection_backend,
            phase="create_stage",
            table_name=stage_table,
        )
        add_load_stage_step(
            plan,
            alias=options.connection_key,
            backend=options.connection_backend,
            stage_table=stage_table,
            sql=_build_dataframe_insert_placeholder(
                options.connection_backend,
                stage_table,
                df,
            ),
            query_label=options.query_label,
        )
        if uses_partition_replacement_upsert:
            add_create_table_steps(
                plan,
                _build_create_table_sqls(
                    options.connection_backend,
                    final_stage_table,
                    df,
                    table_schema=options.table_schema,
                    gp_distributed_by_key=options.gp_distributed_by_key,
                    query_label=options.query_label,
                    ddl_properties=options.staging_ddl_properties,
                    ch_creation_policy=options.staging_ch_policy,
                ),
                alias=options.connection_key,
                backend=options.connection_backend,
                phase="create_final_upsert_stage",
                table_name=final_stage_table,
            )
        plan.extend(
            build_upsert_stage_sqls(
                options.connection_backend,
                options.destination_table,
                stage_table,
                columns=[str(column) for column in df.columns],
                key_columns=options.key_columns or [],
                column_types=options.table_schema,
                ch_cluster=options.ch_cluster,
                ch_only_shard=options.ch_only_shard,
                query_label=options.query_label,
                upsert_partition_column=options.upsert_partition_column,
                final_stage_table=(
                    final_stage_table if uses_partition_replacement_upsert else None
                ),
                trino_partition_drop_sql_template=(
                    options.trino_upsert_partition_drop_sql_template
                ),
            ),
            alias=options.connection_key,
            backend=options.connection_backend,
            phase="upsert_target",
            target_table=options.destination_table,
        )
        add_cleanup_stage_step(
            plan,
            alias=options.connection_key,
            backend=options.connection_backend,
            stage_table=stage_table,
            query_label=options.query_label,
        )
        if uses_partition_replacement_upsert:
            add_cleanup_stage_step(
                plan,
                alias=options.connection_key,
                backend=options.connection_backend,
                stage_table=final_stage_table,
                query_label=options.query_label,
            )
    elif options.append and options.key_columns:
        stage_table = _dry_run_load_stage_name(options, "dry_run")
        metadata.stage_table = stage_table
        add_create_table_steps(
            plan,
            _build_create_table_sqls(
                options.connection_backend,
                stage_table,
                df,
                table_schema=options.table_schema,
                gp_distributed_by_key=options.gp_distributed_by_key,
                query_label=options.query_label,
                ddl_properties=options.staging_ddl_properties,
                ch_creation_policy=options.staging_ch_policy,
            ),
            alias=options.connection_key,
            backend=options.connection_backend,
            phase="create_stage",
            table_name=stage_table,
        )
        add_load_stage_step(
            plan,
            alias=options.connection_key,
            backend=options.connection_backend,
            stage_table=stage_table,
            sql=_build_dataframe_insert_placeholder(
                options.connection_backend,
                stage_table,
                df,
            ),
            query_label=options.query_label,
        )
        add_insert_from_stage_step(
            plan,
            alias=options.connection_key,
            backend=options.connection_backend,
            target_table=options.destination_table,
            stage_table=stage_table,
            phase="insert_from_stage",
            query_label=options.query_label,
            column_types=_incoming_column_types(options, None, df),
        )
        add_cleanup_stage_step(
            plan,
            alias=options.connection_key,
            backend=options.connection_backend,
            stage_table=stage_table,
            query_label=options.query_label,
        )
    else:
        plan.add(
            _build_dataframe_insert_placeholder(
                options.connection_backend,
                options.destination_table,
                df,
            ),
            alias=options.connection_key,
            backend=options.connection_backend,
            phase="load_data",
            target_table=options.destination_table,
            query_label=options.query_label,
        )

    add_analyze_step(
        plan,
        alias=options.connection_key,
        backend=options.connection_backend,
        table_name=options.destination_table,
        query_label=options.query_label,
    )
    add_count_step(
        plan,
        alias=options.connection_key,
        backend=options.connection_backend,
        table_name=options.destination_table,
        query_label=options.query_label,
    )
    return plan


def _load_df_preview_sql(options: LoadOptions, df: pd.DataFrame) -> str | None:
    if (
        get_backend_adapter(options.connection_backend).load_execution_preview_requires_schema
        and options.table_schema is None
    ):
        # Execution discovers existing JSON types before certifying payloads;
        # its diagnostic preview must not infer or serialize raw adapters.
        return _build_dataframe_insert_placeholder(
            options.connection_backend, options.destination_table, df
        )
    plan = build_load_df_plan(options, df)
    if not plan.sqls:
        return None
    return plan.sqls[0]


def _build_dataframe_insert_placeholder(
    connection_backend: str,
    table_name: str,
    df: pd.DataFrame,
) -> str:
    columns = column_list_sql([str(column) for column in df.columns], connection_backend)
    row_word = "row" if len(df) == 1 else "rows"
    return f"INSERT INTO {table_name} ({columns}) VALUES <{len(df)} dataframe {row_word}>"


def _add_parquet_load_plan_steps(
    plan: SqlPlan,
    options: LoadOptions,
    df: pd.DataFrame,
    metadata: SqlOperationMetadata,
) -> None:
    adapter = get_backend_adapter(options.connection_backend)
    incoming_types = _incoming_column_types(options, None, df)
    adapter.validate_dataframe_staging_schema(incoming_types, use_parquet=True)
    uses_partition_replacement_upsert = adapter.uses_partition_replacement_upsert()
    parquet_schema = options.s3_transfer_staging_schema
    stage_table = build_stage_table_name(
        options.connection_backend,
        options.destination_table,
        transfer_staging_schema=parquet_schema,
        transfer_staging_username=options.transfer_staging_username,
        random_suffix="dryrun",
        destination_hash=options.destination_hash,
    )
    stage_external_location = build_stage_external_location(
        options,
        stage_suffix="dryrun",
    )
    metadata.stage_table = stage_table
    metadata.stage_external_location = stage_external_location

    add_create_table_steps(
        plan,
        [
            build_create_parquet_stage_table_sql(
                stage_table,
                incoming_types,
                stage_external_location,
                query_label=options.query_label,
                ddl_properties=options.parquet_ddl_properties,
            )
        ],
        alias=options.connection_key,
        backend=options.connection_backend,
        phase="create_stage",
        table_name=stage_table,
    )
    add_load_stage_step(
        plan,
        alias=options.connection_key,
        backend=options.connection_backend,
        stage_table=stage_table,
        sql=(
            "WRITE PARQUET FILES TO "
            f"{stage_external_location} FROM <{len(df)} dataframe "
            f"{'row' if len(df) == 1 else 'rows'}>"
        ),
        query_label=options.query_label,
    )

    if options.write_mode == "upsert":
        final_stage_table = _dry_run_load_stage_name(options, "upsert_final__dry_run")
        if uses_partition_replacement_upsert:
            add_create_table_steps(
                plan,
                _build_create_table_sqls(
                    options.connection_backend,
                    final_stage_table,
                    df,
                    table_schema=options.table_schema,
                    query_label=options.query_label,
                    ddl_properties=options.staging_ddl_properties,
                    ch_creation_policy=options.staging_ch_policy,
                ),
                alias=options.connection_key,
                backend=options.connection_backend,
                phase="create_final_upsert_stage",
                table_name=final_stage_table,
            )
        plan.extend(
            build_upsert_stage_sqls(
                options.connection_backend,
                options.destination_table,
                stage_table,
                columns=[str(column) for column in df.columns],
                key_columns=options.key_columns or [],
                column_types=options.table_schema,
                ch_cluster=options.ch_cluster,
                ch_only_shard=options.ch_only_shard,
                query_label=options.query_label,
                upsert_partition_column=options.upsert_partition_column,
                final_stage_table=(
                    final_stage_table if uses_partition_replacement_upsert else None
                ),
                trino_partition_drop_sql_template=(
                    options.trino_upsert_partition_drop_sql_template
                ),
            ),
            alias=options.connection_key,
            backend=options.connection_backend,
            phase="upsert_target",
            target_table=options.destination_table,
        )
    else:
        add_insert_from_stage_step(
            plan,
            alias=options.connection_key,
            backend=options.connection_backend,
            target_table=options.destination_table,
            stage_table=stage_table,
            phase="insert_from_stage",
            query_label=options.query_label,
            column_types=_incoming_column_types(options, None, df),
        )

    add_cleanup_stage_step(
        plan,
        alias=options.connection_key,
        backend=options.connection_backend,
        stage_table=stage_table,
        query_label=options.query_label,
    )
    if options.write_mode == "upsert" and uses_partition_replacement_upsert:
        add_cleanup_stage_step(
            plan,
            alias=options.connection_key,
            backend=options.connection_backend,
            stage_table=_dry_run_load_stage_name(options, "upsert_final__dry_run"),
            query_label=options.query_label,
        )
    plan.add(
        f"DELETE STAGE FILES {stage_external_location}",
        alias=options.connection_key,
        backend=options.connection_backend,
        phase="cleanup_stage_location",
        target_table=stage_table,
        query_label=options.query_label,
    )


def _dry_run_load_stage_name(options: LoadOptions, suffix: str) -> str:
    return build_stage_table_name(
        options.connection_backend,
        options.destination_table,
        transfer_staging_schema=(options.s3_transfer_staging_schema),
        transfer_staging_username=options.transfer_staging_username,
        random_suffix=suffix,
        destination_hash=options.destination_hash,
    )


def _build_load_metadata(
    *,
    options: LoadOptions,
    state: LoadState,
    source_rows: int,
    inserted_rows: int,
    operation_metadata: SqlOperationMetadata,
) -> SqlOperationMetadata:
    metadata = operation_metadata
    metadata.source_rows = source_rows
    metadata.staged_rows = source_rows if state.overlap_stage_table is not None else None
    metadata.inserted_rows = inserted_rows
    metadata.affected_rows = inserted_rows
    metadata.stage_table = state.overlap_stage_table
    metadata.stage_external_location = state.stage_external_location
    try:
        metadata.final_target_rows = _run_load_target_action(
            options,
            "target_metadata",
            lambda connection_ref: count_table_rows(
                options.connection_backend,
                connection_ref["connection"],
                options.destination_table,
                query_label=options.query_label,
            ),
        )
    except Exception:
        metadata.final_target_rows = None
    return metadata


def _load_dataframe(
    options: LoadOptions,
    state: LoadState,
    df: pd.DataFrame,
    on_progress: Any | None = None,
) -> int:
    if state.native_assignment_checkpoint is not None:
        return publish_assignment_checkpoint(
            options,
            state,
            df,
            _run_load_target_action,
            _finalize_loaded_dataframe_stage,
        )
    if options.use_parquet_staging and not df.empty:
        return _load_dataframe_via_parquet_stage(
            options=options,
            state=state,
            df=df,
            on_progress=on_progress,
        )

    safe_staged_replace = (
        options.write_mode == "replace" and not options.append and state.original_target_exists
    )
    if (
        (options.append and state.target_exists and options.key_columns)
        or (options.write_mode == "upsert" and state.original_target_exists)
        or safe_staged_replace
    ):
        stage_create_kwargs: dict[str, Any] = {}
        if options.table_schema is not None:
            stage_create_kwargs["table_schema"] = options.table_schema
        elif not safe_staged_replace and state.target_column_types is not None:
            stage_create_kwargs["table_schema"] = _incoming_column_types(options, state, df)
        state.overlap_stage_table = _run_load_target_action(
            options,
            "create_stage",
            lambda connection_ref: create_stage_table(
                connection_type=options.connection_backend,
                connection=connection_ref["connection"],
                target_table=options.destination_table,
                batch=df,
                gp_distributed_by_key=options.gp_distributed_by_key,
                connection_key=options.connection_key,
                query_label=options.query_label,
                transfer_staging_schema=options.transfer_staging_schema,
                transfer_staging_username=options.transfer_staging_username,
                destination_hash=options.destination_hash,
                on_stage_candidate=state.stage_candidates.append,
                on_resource_created=lambda resource: _own_assignment_resource(
                    options, state, resource
                ),
                **scoped_creation_kwargs(options, state),
                ch_creation_policy=options.staging_ch_policy,
                **stage_create_kwargs,
            ),
        )
        _run_load_target_action(
            options,
            "insert_stage",
            lambda connection_ref: insert_table_batch(
                options.connection_backend,
                connection_ref,
                state.overlap_stage_table,
                df,
                retry_fn=run_with_retry,
                retry_cnt=1,
                timeout_increment=0,
                target_column_types=options.table_schema or state.target_column_types,
                trino_insert_chunk_size=options.trino_insert_chunk_size,
                gp_insert_chunk_size=options.gp_insert_chunk_size,
                query_label=options.query_label,
                on_progress=on_progress,
                connection_key=options.connection_key,
                rollback_fn=rollback_quietly,
                replace_connection_fn=replace_connection,
            ),
        )
        if options.write_mode == "upsert":
            _run_load_target_action(
                options,
                "validate_stage",
                lambda connection_ref: validate_stage_uniqueness(
                    connection_type=options.connection_backend,
                    connection=connection_ref["connection"],
                    stage_table=state.overlap_stage_table,
                    key_columns=options.key_columns,
                ),
            )
            _ensure_final_upsert_stage_table(options, state, df)
            _run_load_target_action(
                options,
                "finalize_target",
                lambda connection_ref: upsert_stage_table(
                    options.connection_backend,
                    connection_ref["connection"],
                    options.destination_table,
                    state.overlap_stage_table,
                    columns=[str(column) for column in df.columns],
                    key_columns=options.key_columns or [],
                    column_types=state.target_column_types or options.table_schema,
                    ch_cluster=options.ch_cluster,
                    ch_only_shard=options.ch_only_shard,
                    query_label=options.query_label,
                    upsert_partition_column=options.upsert_partition_column,
                    final_stage_table=state.final_upsert_stage_table,
                    checkpoint=state.upsert_checkpoint,
                    connection_key=options.connection_key,
                    trino_partition_drop_sql_template=(
                        options.trino_upsert_partition_drop_sql_template
                    ),
                ),
            )
            return len(df)

        if safe_staged_replace:
            _run_load_target_action(
                options,
                "finalize_target",
                lambda connection_ref: finalize_stage_table(
                    options.connection_backend,
                    connection_ref["connection"],
                    state.overlap_stage_table,
                    options.destination_table,
                    replace_target_table=True,
                    target_exists=True,
                    sample_batch=df,
                    target_column_types=state.target_column_types,
                    insert_column_types=state.target_column_types,
                    write_mode="replace",
                    gp_distributed_by_key=options.gp_distributed_by_key,
                    gp_partitions=options.gp_partitions,
                    partition_by=options.partition_by,
                    order_by=options.order_by,
                    ch_engine=options.ch_engine,
                    ch_cluster=options.ch_cluster,
                    ch_sharding_key=options.ch_sharding_key,
                    query_label=options.query_label,
                    connection_key=options.connection_key,
                    ch_retry_per_host_drops=options.ch_retry_per_host_drops,
                    ch_only_shard=options.ch_only_shard,
                    ch_creation_policy=options.regular_ch_policy,
                ),
            )
            return len(df)

        _run_load_target_action(
            options,
            "validate_stage",
            lambda connection_ref: validate_stage_append_keys(
                connection_type=options.connection_backend,
                connection=connection_ref["connection"],
                stage_table=state.overlap_stage_table,
                target_table=options.destination_table,
                key_columns=options.key_columns,
            ),
        )
        _run_load_target_action(
            options,
            "finalize_target",
            lambda connection_ref: insert_from_table(
                options.connection_backend,
                connection_ref["connection"],
                options.destination_table,
                state.overlap_stage_table,
                column_types=_incoming_column_types(options, state, df),
                query_label=options.query_label,
            ),
        )
        return len(df)

    return _run_load_target_action(
        options,
        "insert_target",
        lambda connection_ref: insert_table_batch(
            options.connection_backend,
            connection_ref,
            options.destination_table,
            df,
            retry_fn=run_with_retry,
            retry_cnt=1,
            timeout_increment=0,
            target_column_types=options.table_schema or state.target_column_types,
            trino_insert_chunk_size=options.trino_insert_chunk_size,
            gp_insert_chunk_size=options.gp_insert_chunk_size,
            query_label=options.query_label,
            on_progress=on_progress,
            connection_key=options.connection_key,
            rollback_fn=rollback_quietly,
            replace_connection_fn=replace_connection,
        ),
    )


def _load_dataframe_via_parquet_stage(
    *,
    options: LoadOptions,
    state: LoadState,
    df: pd.DataFrame,
    on_progress: Any | None,
) -> int:
    pa, pq, fsspec_module = ensure_parquet_staging_dependencies()
    incoming_types = _incoming_column_types(options, state, df)
    _run_load_target_action(
        options,
        "create_stage",
        lambda connection_ref: _create_load_parquet_stage_table(
            options,
            state,
            connection_ref["connection"],
            incoming_types,
        ),
    )
    if state.stage_external_location is None or state.overlap_stage_table is None:
        raise RuntimeError("Parquet load stage was not initialized.")

    inserted_rows = write_dataframe_to_parquet_stage(
        df,
        stage_external_location=state.stage_external_location,
        pa=pa,
        pq=pq,
        fsspec_module=fsspec_module,
        storage_options=options.parquet_storage_options,
        row_group_size=PARQUET_STAGE_DEFAULT_MAX_ROW_GROUP_SIZE,
        on_progress=on_progress,
        column_types=incoming_types,
    )
    _run_load_target_action(
        options,
        "finalize_target",
        lambda connection_ref: _finalize_loaded_dataframe_stage(
            options=options,
            state=state,
            connection=connection_ref["connection"],
            df=df,
        ),
    )
    return inserted_rows


def _create_load_parquet_stage_table(
    options: LoadOptions,
    state: LoadState,
    connection: Any,
    column_types: Mapping[str, str] | None = None,
) -> None:
    parquet_schema = options.s3_transfer_staging_schema
    if not parquet_schema:
        raise ValueError("s3_transfer_staging_schema is required for Parquet staging.")
    if not options.s3_transfer_staging_location:
        raise ValueError("s3_transfer_staging_location is required for Parquet staging.")
    stage_column_types = (
        column_types
        if column_types is not None
        else options.table_schema or state.target_column_types
    )
    if stage_column_types is None:
        raise ValueError(
            "Could not resolve target schema before creating a Parquet load stage "
            "table. Pass table_schema or create/load a target table with inspectable "
            "column types."
        )

    for attempt in range(1, STAGE_TABLE_NAME_MAX_ATTEMPTS + 1):
        stage_table = build_stage_table_name(
            options.connection_backend,
            options.destination_table,
            transfer_staging_schema=parquet_schema,
            transfer_staging_username=options.transfer_staging_username,
            destination_hash=options.destination_hash,
        )
        if table_exists(
            options.connection_backend,
            connection,
            stage_table,
            connection_key=options.connection_key,
        ):
            time_print(
                f"Stage table name collision detected for {stage_table}; "
                f"retrying with a new name "
                f"({attempt}/{STAGE_TABLE_NAME_MAX_ATTEMPTS})"
            )
            continue

        stage_external_location = build_stage_external_location(options)
        create_sql = build_create_parquet_stage_table_sql(
            stage_table,
            stage_column_types,
            stage_external_location,
            query_label=options.query_label,
            ddl_properties=options.parquet_ddl_properties,
        )
        state.stage_candidates.append(stage_table)
        state.stage_external_location = stage_external_location
        try:
            get_backend_adapter(options.connection_backend).execute_command(
                connection,
                create_sql,
            )
        except BaseException as error:
            state.uncertain_stage_resources.append((stage_table, stage_external_location))
            error.__dict__.update(
                {
                    "analytics_toolkit_sql_stage_candidate": stage_table,
                    "analytics_toolkit_sql_stage_external_location": stage_external_location,
                    "analytics_toolkit_sql_retry_safe": False,
                }
            )
            raise
        _own_assignment_resource(options, state, stage_table)
        state.overlap_stage_table = stage_table
        return

    raise RuntimeError("Could not generate a unique Parquet load stage table name.")


def _finalize_loaded_dataframe_stage(
    *,
    options: LoadOptions,
    state: LoadState,
    connection: Any,
    df: pd.DataFrame,
) -> None:
    if state.overlap_stage_table is None:
        raise RuntimeError("Parquet load stage table was not initialized.")

    if options.write_mode == "upsert":
        validate_stage_uniqueness(
            connection_type=options.connection_backend,
            connection=connection,
            stage_table=state.overlap_stage_table,
            key_columns=options.key_columns,
        )
        if state.original_target_exists:
            _ensure_final_upsert_stage_table(options, state, df)
            upsert_stage_table(
                options.connection_backend,
                connection,
                options.destination_table,
                state.overlap_stage_table,
                columns=[str(column) for column in df.columns],
                key_columns=options.key_columns or [],
                column_types=(
                    None
                    if state.native_assignment_checkpoint is not None
                    else state.target_column_types or options.table_schema
                ),
                query_label=options.query_label,
                upsert_partition_column=options.upsert_partition_column,
                final_stage_table=state.final_upsert_stage_table,
                checkpoint=state.upsert_checkpoint,
                connection_key=options.connection_key,
                trino_partition_drop_sql_template=(
                    options.trino_upsert_partition_drop_sql_template
                ),
            )
            return

    if options.write_mode == "replace" and not options.append and state.original_target_exists:
        finalize_stage_table(
            options.connection_backend,
            connection,
            state.overlap_stage_table,
            options.destination_table,
            replace_target_table=True,
            target_exists=True,
            sample_batch=df,
            target_column_types=state.target_column_types,
            insert_column_types=(
                None
                if state.native_assignment_checkpoint is not None
                else state.target_column_types
            ),
            write_mode="replace",
            gp_distributed_by_key=options.gp_distributed_by_key,
            gp_partitions=options.gp_partitions,
            partition_by=options.partition_by,
            order_by=options.order_by,
            ch_engine=options.ch_engine,
            ch_cluster=options.ch_cluster,
            ch_sharding_key=options.ch_sharding_key,
            query_label=options.query_label,
            connection_key=options.connection_key,
            ch_retry_per_host_drops=options.ch_retry_per_host_drops,
            ch_only_shard=options.ch_only_shard,
            ch_creation_policy=options.regular_ch_policy,
        )
        return

    if options.append and state.target_exists and options.key_columns:
        validate_stage_append_keys(
            connection_type=options.connection_backend,
            connection=connection,
            stage_table=state.overlap_stage_table,
            target_table=options.destination_table,
            key_columns=options.key_columns,
        )

    if state.native_assignment_checkpoint is not None:
        insert_checkpoint_rows(options, state, connection)
        return
    insert_from_table(
        options.connection_backend,
        connection,
        options.destination_table,
        state.overlap_stage_table,
        column_types=_incoming_column_types(options, state, df),
        query_label=options.query_label,
    )


def _resume_load_upsert(options: LoadOptions, state: LoadState, df: pd.DataFrame) -> None:
    incoming_stage = state.overlap_stage_table
    if incoming_stage is None:
        message = "Certified upsert payload has no incoming stage."
        raise RuntimeError(message)
    _run_load_target_action(
        options,
        "finalize_target",
        lambda connection_ref: upsert_stage_table(
            options.connection_backend,
            connection_ref["connection"],
            options.destination_table,
            incoming_stage,
            columns=list(df.columns),
            key_columns=options.key_columns or [],
            final_stage_table=state.final_upsert_stage_table,
            checkpoint=state.upsert_checkpoint,
            connection_key=options.connection_key,
            column_types=state.target_column_types or options.table_schema,
        ),
    )


def _incoming_column_types(
    options: LoadOptions, state: LoadState | None, df: pd.DataFrame
) -> dict[str, str]:
    adapter = get_backend_adapter(options.connection_backend)
    types = (
        options.table_schema
        or (state.target_column_types if state is not None else None)
        or client_creation_schema(options)
        or inferred_load_schema(options)
        or {}
    )
    return {
        str(column): types.get(str(column)) or adapter.infer_dataframe_column_type(df[column])
        for column in df.columns
    }


def _ensure_final_upsert_stage_table(
    options: LoadOptions,
    state: LoadState,
    df: pd.DataFrame,
) -> None:
    if not get_backend_adapter(
        options.connection_backend,
    ).uses_partition_replacement_upsert():
        return
    if not state.original_target_exists:
        return
    if state.final_upsert_stage_table is not None:
        return

    create_schema = state.target_column_types or options.table_schema
    state.final_upsert_stage_table = _run_load_target_action(
        options,
        "create_final_upsert_stage",
        lambda connection_ref: create_stage_table(
            connection_type=options.connection_backend,
            connection=connection_ref["connection"],
            target_table=options.destination_table,
            batch=df,
            column_types=create_schema,
            gp_distributed_by_key=options.gp_distributed_by_key,
            connection_key=options.connection_key,
            query_label=options.query_label,
            transfer_staging_schema=options.transfer_staging_schema,
            transfer_staging_username=options.transfer_staging_username,
            destination_hash=options.destination_hash,
            on_stage_candidate=state.stage_candidates.append,
            on_resource_created=lambda resource: _own_assignment_resource(options, state, resource),
            **scoped_creation_kwargs(options, state),
            ch_creation_policy=options.staging_ch_policy,
        ),
    )


class _ProgressTracker:
    def __init__(self, progress_bar: Any) -> None:
        self.progress_bar = progress_bar
        self.rows = 0

    def update(self, rows: int) -> None:
        self.rows += rows
        self.progress_bar.update(rows)

    def complete_to(self, rows: int) -> None:
        remaining_rows = rows - self.rows
        if remaining_rows > 0:
            self.update(remaining_rows)


def _make_load_progress_bar(
    *,
    total: int,
    options: LoadOptions,
    progress: bool,
) -> Any:
    return tqdm(
        total=total,
        desc=f"load_df {options.connection_key}.{options.destination_table}",
        unit="row",
        disable=not progress,
    )


def _validate_progress(progress: bool) -> None:
    validate_progress_option(progress)


def _cleanup_load(
    options: LoadOptions,
    state: LoadState | None,
    *,
    drop_created_target: bool = False,
) -> None:

    if not can_cleanup_assignment(options):
        time_print("Preserving native assignment resources after a destination identity change.")
        return
    if preserve_recovery_artifacts():
        time_print("Preserving ClickHouse load recovery artifacts after an uncertain mutation.")
        return
    if state is not None and (state.owned_stage_resources or state.owned_stage_scoped_resources):
        _cleanup_owned_load_stages(options, state)
    if (
        state is not None
        and state.overlap_stage_table is not None
        and not state.owned_stage_resources
        and not state.owned_stage_scoped_resources
        and not state.scoped_stage_ownership_requested
    ):
        try:
            _run_load_target_action(
                options,
                "cleanup_stage",
                lambda connection_ref: cleanup_stage_table_with_retry(
                    options.connection_backend,
                    options.connection_key,
                    connection_ref,
                    state.overlap_stage_table,
                    retry_fn=run_with_retry,
                    retry_cnt=options.retry_cnt,
                    timeout_increment=options.timeout_increment,
                    rollback_fn=rollback_quietly,
                    replace_connection_fn=replace_connection,
                    query_label=options.query_label,
                ),
            )
        except Exception:
            time_print(f"Failed to drop temporary load_df stage table {state.overlap_stage_table}")
    if (
        state is not None
        and state.final_upsert_stage_table is not None
        and not state.owned_stage_resources
        and not state.owned_stage_scoped_resources
        and not state.scoped_stage_ownership_requested
    ):
        try:
            _run_load_target_action(
                options,
                "cleanup_final_upsert_stage",
                lambda connection_ref: cleanup_stage_table_with_retry(
                    options.connection_backend,
                    options.connection_key,
                    connection_ref,
                    state.final_upsert_stage_table,
                    retry_fn=run_with_retry,
                    retry_cnt=options.retry_cnt,
                    timeout_increment=options.timeout_increment,
                    rollback_fn=rollback_quietly,
                    replace_connection_fn=replace_connection,
                    query_label=options.query_label,
                ),
            )
        except Exception:
            time_print(
                "Failed to drop temporary load_df final upsert stage table "
                f"{state.final_upsert_stage_table}"
            )
    if drop_created_target and state is not None and _should_drop_created_load_target(state):
        cleanup_created_load_target(
            options,
            state,
            _run_load_target_action,
            lambda: _cleanup_legacy_created_load_target(options),
        )
    if (
        state is not None
        and state.stage_external_location is not None
        and not state.uncertain_stage_resources
        and not state.retained_resource_messages
    ):
        try:
            if options.parquet_storage_options is None:
                cleanup_parquet_stage_location(state.stage_external_location)
            else:
                cleanup_parquet_stage_location(
                    state.stage_external_location,
                    storage_options=options.parquet_storage_options,
                )
        except Exception:
            time_print(
                "Failed to delete temporary load_df Parquet stage files "
                f"{state.stage_external_location}"
            )


def _cleanup_legacy_created_load_target(options: LoadOptions) -> None:
    try:
        _run_load_target_action(
            options,
            "cleanup_target",
            lambda ref: drop_table_with_retry(
                options.connection_backend,
                options.connection_key,
                ref,
                options.destination_table,
                retry_fn=run_with_retry,
                retry_cnt=options.retry_cnt,
                timeout_increment=options.timeout_increment,
                rollback_fn=rollback_quietly,
                replace_connection_fn=replace_connection,
                query_label=options.query_label,
                operation_label="created target table",
            ),
        )
    except Exception:
        time_print(
            f"Failed to drop load_df target table {options.destination_table} "
            "created by this failed operation"
        )


def _retain_or_cleanup_load(
    options: LoadOptions, state: LoadState | None, error: BaseException | None
) -> LoadState | None:
    if (
        error is not None
        and state is not None
        and (state.upsert_checkpoint.prepared or has_assignment_checkpoint(state))
    ):
        retain_prepared_load_error(error, state)
        attach_resource_diagnostics(error, state)
        time_print("Retaining certified native payload for replay and recovery.")
        return state
    if error is None:
        clear_data_replay_retention()
    _cleanup_load(options, state, drop_created_target=error is not None)
    if error is not None and state is not None:
        attach_resource_diagnostics(error, state)
    return None


def _cleanup_owned_load_stages(options: LoadOptions, state: LoadState) -> None:
    cleanup_owned_load_stages(options, state, _run_load_target_action, dropper=drop_owned_resource)


def _should_drop_created_load_target(state: LoadState | None) -> bool:
    return (
        state is not None and state.target_created_by_operation and not state.original_target_exists
    )


def _run_load_target_action(
    options: LoadOptions,
    role: str,
    operation: Any,
) -> Any:
    return run_with_fresh_connection(
        options.connection_key,
        role,
        lambda ref: _run_context_checked_load_action(options, ref, operation, role=role),
        open_connection=get_sql_connection,
    )


def _run_context_checked_load_action(
    options: LoadOptions, ref: dict[str, Any], operation: Any, *, role: str = "write"
) -> Any:
    freeze_destination_timezone(
        options.destination_context, options.connection_backend, ref["connection"]
    )
    require_assignment_session_context(options, ref["connection"])
    if not role.startswith("cleanup"):
        require_load_timestamp_capabilities(options, ref["connection"])
    return operation(ref)


def _validate_dataframe_key_uniqueness(
    df: pd.DataFrame,
    key_columns: list[str] | None,
) -> None:
    if not key_columns:
        return

    validate_key_nulls(df, key_columns)

    if df.duplicated(subset=key_columns, keep=False).any():
        raise ValueError(
            "Duplicate key values found in DataFrame for key_columns: " + ", ".join(key_columns)
        )
