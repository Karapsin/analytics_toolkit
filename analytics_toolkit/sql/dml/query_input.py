"""Certify query values before authoritative creation DDL, then replay them."""

from __future__ import annotations

import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, cast

from analytics_toolkit.general import time_print
from analytics_toolkit.sql.backends import get_backend_adapter
from analytics_toolkit.sql.backends.ch.native_dynamic_metadata import pending_dynamic_columns
from analytics_toolkit.sql.backends.ch.native_json_metadata import pending_json_columns
from analytics_toolkit.sql.backends.ch.native_json_replay_scope import (
    replay_json_columns,
    replay_json_paths,
)
from analytics_toolkit.sql.backends.ch.native_text_formats import (
    require_native_numeric_source_formats,
)
from analytics_toolkit.sql.backends.ch.native_text_scope import (
    text_conversion_paths,
    text_source_context,
)
from analytics_toolkit.sql.backends.native_copy_pending import require_supported_native_text_copy
from analytics_toolkit.sql.backends.native_text_context import bind_native_text_context
from analytics_toolkit.sql.backends.native_values import supports_native_assignment
from analytics_toolkit.sql.backends.query_source_binding import query_may_read_target
from analytics_toolkit.sql.connection.config import get_connection_config
from analytics_toolkit.sql.connection.errors import InvalidSqlInputError
from analytics_toolkit.sql.ddl.schema import normalize_table_schema
from analytics_toolkit.sql.dml.ddl_options import (
    resolve_cluster_routed_source_staging_ch_policy,
    resolve_operation_ddl,
)
from analytics_toolkit.sql.dml.destination_context import freeze_destination_timezone
from analytics_toolkit.sql.dml.load.load_sql_table import insert_rows_batch
from analytics_toolkit.sql.dml.query_client_validation import (
    describe_query_client_validation,
    query_validation_connection,
    validate_query_client_input,
)
from analytics_toolkit.sql.dml.query_native_assignment import (
    close_query_assignment,
    describe_query_assignment,
    prepare_native_sql_assignment,
    prepare_python_query_assignment,
    query_assignment_recoverable,
    replay_query_assignment,
    require_query_assignment_certificate,
    requires_query_assignment,
)
from analytics_toolkit.sql.dml.query_native_checkpoint import (
    close_native_checkpoint,
    describe_native_checkpoint,
    prepare_native_checkpoint,
    replay_native_checkpoint,
    require_native_checkpoint,
)
from analytics_toolkit.sql.dml.query_native_replay import replay_native_population
from analytics_toolkit.sql.dml.query_replay import replay_query_batches
from analytics_toolkit.sql.dml.table.table_validation import validate_key_columns_in_columns
from analytics_toolkit.sql.dml.transfer.flow.adaptive_input import (
    AdaptiveTransferContext,
    close_frozen_input,
    configuration_identity_from_configs,
    install_configuration_guard,
    remove_configuration_guard,
    require_frozen_configuration,
    resolve_adaptive_input,
)
from analytics_toolkit.sql.dml.transfer.flow.stage_identity import (
    resolve_destination_identity,
    resolve_internal_columns,
)
from analytics_toolkit.sql.dml.transfer.runtime.models import (
    TransferConnectionRefs,
    TransferOptions,
    TransferStageState,
)
from analytics_toolkit.sql.dml.transfer.schema import (
    inspect_source_query_schema,
    map_source_schema_to_target,
)
from analytics_toolkit.sql.execution.backend_options import (
    backend_operation,
    clear_data_replay_retention,
)

if TYPE_CHECKING:
    from collections.abc import Iterator

    from analytics_toolkit.sql.execution.plans import SqlOperationMetadata


@dataclass(frozen=True)
class QueryInputRequest:
    alias: str
    backend: str
    target_table: str
    query: str
    schema: dict[str, str] | None = None
    query_label: str | None = None
    force_freeze: bool = False
    target_alias: str | None = None
    target_backend: str | None = None
    source_values_in_python: bool = True
    legacy_force_freeze: bool | None = None


@dataclass
class PreparedQueryInput:
    options: TransferOptions
    state: TransferStageState
    schema: dict[str, str]
    columns: list[str]
    frozen: bool
    mutation_started: bool = False
    publication_succeeded: bool = False

    def describe(self, metadata: SqlOperationMetadata) -> None:
        if describe_native_checkpoint(self, metadata):
            return
        if not self.frozen:
            describe_query_client_validation(self, metadata)
            return
        if describe_query_assignment(self, metadata):
            return
        cache = self.options.input_resolution
        metadata.input_count = cache.get("input_count")
        metadata.source_rows = metadata.input_count
        metadata.type_resolutions = [
            {
                "column": column.name,
                "certified_input_count": cache["input_count"],
                **resolution.metadata(),
            }
            for column, resolution in zip(cache["source_schema"], cache["resolutions"])
        ]
        describe_query_client_validation(self, metadata)


def _prepare_native_query_input(
    prepared: PreparedQueryInput,
    request: QueryInputRequest,
    source_schema: list[Any],
    connection_ref: dict[str, Any],
    target_connection_ref: dict[str, Any],
) -> None:
    from analytics_toolkit.sql.core.type_resolution import (  # noqa: PLC0415 -- selected-backend or cycle-safe import.
        requires_adaptive_resolution,
    )

    options = prepared.options
    resolution = options.input_resolution
    source_types = {column.name: column.native_type for column in source_schema}
    if any(not isinstance(native, str) or not native.strip() for native in source_types.values()):
        message = "Native query creation requires complete source type metadata."
        raise InvalidSqlInputError(message)
    adaptive = requires_adaptive_resolution(
        source_schema, options.to_db_backend, request.backend, prepared.schema
    )
    legacy_freeze = (
        request.force_freeze if request.legacy_force_freeze is None else request.legacy_force_freeze
    )
    contextual_profile = get_backend_adapter(options.to_db_backend).requires_query_timezone_profile(
        request.backend, prepared.schema
    )
    decoded_replay = bool(legacy_freeze or adaptive or contextual_profile)
    resolution["native_decoded_replay"] = decoded_replay
    text_context = (
        bind_native_text_context(
            resolution,
            get_connection_config(request.alias),
            connection_ref["connection"],
            prepared.schema,
            source_types=source_types,
            source_query=request.query,
            target_config=get_connection_config(options.to_db_key),
            target_connection=target_connection_ref["connection"],
        )
        if decoded_replay or options.to_db_backend != "ch"
        else None
    )
    if decoded_replay and options.to_db_backend == "ch":
        resolution["native_text_scopes"] = tuple(
            path
            for name, native in prepared.schema.items()
            for path in text_conversion_paths(
                source_types[name], native, (name,), text_source_context(name, text_context)
            )
        )
        for name, native in source_types.items():
            require_native_numeric_source_formats(name, native, text_context)
    dynamic_columns = (
        pending_dynamic_columns(
            get_backend_adapter(options.to_db_backend),
            source_types,
            prepared.schema,
            text_context,
        )
        if decoded_replay
        else set()
    )
    resolution["native_dynamic_columns"] = dynamic_columns
    json_columns = (
        pending_json_columns(
            get_backend_adapter(options.to_db_backend), source_types, prepared.schema, text_context
        )
        if decoded_replay
        else set()
    )
    replay_columns = (
        replay_json_columns(source_types, prepared.schema, text_context)
        if decoded_replay and options.to_db_backend == "ch"
        else set()
    )
    resolution["native_json_replay_columns"] = replay_columns
    resolution["native_json_replay_paths"] = tuple(
        path
        for name in replay_columns
        for path in replay_json_paths(
            source_types[name],
            prepared.schema[name],
            (name,),
            text_source_context(name, text_context),
        )
    )
    json_columns |= replay_columns
    resolution["native_json_columns"] = json_columns
    deferred_columns = dynamic_columns | json_columns
    if decoded_replay:
        require_supported_native_text_copy(
            get_backend_adapter(options.to_db_backend),
            source_types,
            {
                name: native
                for name, native in prepared.schema.items()
                if name not in deferred_columns
            },
            context=text_context,
        )
    freeze_destination_timezone(
        resolution,
        options.to_db_backend,
        target_connection_ref["connection"],
        prepared.schema,
    )
    prepared.state.stage_column_types = prepared.schema
    resolution.update(source_schema=source_schema, query_python_consumer=False)
    prepared.frozen = (
        decoded_replay
        or request.force_freeze
        or _requires_native_storage_checkpoint(prepared, target_connection_ref["connection"])
    )
    if prepared.frozen:
        prepare_native_checkpoint(prepared, target_connection_ref)


def _requires_native_storage_checkpoint(prepared: PreparedQueryInput, connection: Any) -> bool:
    if prepared.options.to_db_backend != "trino":
        return False
    from analytics_toolkit.sql.backends.trino.native_timestamp_storage import (  # noqa: PLC0415 -- selected backend storage metadata.
        native_timestamp_storage_unrestricted,
    )

    options = prepared.options
    cache = options.input_resolution.setdefault("native_timestamp_storage", {}).setdefault(
        "regular", {}
    )
    return not native_timestamp_storage_unrestricted(
        connection,
        prepared.schema,
        table=options.target_table,
        cache=cache,
        properties=options.regular_ddl_properties,
    )


def direct_native_query_sql(prepared: PreparedQueryInput) -> str:
    """Apply ClickHouse source carrier semantics without materializing rows."""
    options = prepared.options
    if options.to_db_backend != "ch" or not options.input_resolution.get(
        "native_decoded_replay", False
    ):
        return options.source_sql
    from analytics_toolkit.sql.backends.native_copy_validation import (  # noqa: PLC0415 -- native fast-path projection.
        native_copy_query,
    )
    from analytics_toolkit.sql.backends.native_text_context import (  # noqa: PLC0415 -- native metadata context composition.
        resolved_native_text_context,
    )

    source_types = {
        item.name: item.native_type for item in options.input_resolution["source_schema"]
    }
    return native_copy_query(
        get_backend_adapter(options.to_db_backend),
        f"({options.source_sql}) AS native_source",
        source_types,
        prepared.schema,
        context=resolved_native_text_context(options.input_resolution),
    )


def _reuse_prepared_query_input(
    prepared: PreparedQueryInput,
    connection_ref: dict[str, Any],
    target_connection_ref: dict[str, Any],
    cache: dict[str, Any],
) -> PreparedQueryInput:
    require_frozen_configuration(prepared.options)
    if prepared.options.input_resolution.get("native_checkpoint") is not None:
        require_native_checkpoint(prepared, target_connection_ref)
        return prepared
    if prepared.options.input_resolution.get("query_python_consumer") is False and (
        _requires_native_storage_checkpoint(prepared, target_connection_ref["connection"])
    ):
        message = "Trino timestamp storage no longer permits direct native replay."
        raise InvalidSqlInputError(message)
    freeze_destination_timezone(
        prepared.options.input_resolution,
        prepared.options.to_db_backend,
        (target_connection_ref)["connection"],
        prepared.schema,
    )
    resolution = prepared.options.input_resolution
    if "native_text_context" in resolution:
        bind_native_text_context(
            resolution,
            get_connection_config(prepared.options.from_db_key),
            connection_ref["connection"],
            prepared.schema,
            source_types={item.name: item.native_type for item in resolution["source_schema"]},
            source_query=prepared.options.source_sql,
            target_config=get_connection_config(prepared.options.to_db_key),
            target_connection=target_connection_ref["connection"],
        )
    if requires_query_assignment(prepared.schema, prepared.options.to_db_backend) or any(
        item.native_assignment_required
        for item in prepared.options.input_resolution.get("resolutions", ())
    ):
        _prepare_assignment(prepared, connection_ref, target_connection_ref, cache)
    validate_query_client_input(
        prepared,
        target_connection_ref,
        python_consumer=prepared.frozen
        or prepared.options.input_resolution.get("query_python_consumer", False),
    )
    return prepared


def prepare_query_input(
    request: QueryInputRequest,
    connection_ref: dict[str, Any],
    cache: dict[str, Any],
    source_schema: list[Any] | None = None,
    target_connection_ref: dict[str, Any] | None = None,
) -> PreparedQueryInput:
    prepared = cache.get("prepared_query_input")
    if prepared is not None:
        return _reuse_prepared_query_input(
            prepared,
            connection_ref,
            target_connection_ref or connection_ref,
            cache,
        )
    config = get_connection_config(request.alias)
    target_alias = request.target_alias or request.alias
    target_backend = request.target_backend or request.backend
    target_config = get_connection_config(target_alias)
    identity = resolve_destination_identity(request.target_table, target_backend)
    resolution = cache.setdefault(
        "transfer_input_resolution",
        configuration_identity_from_configs([config, target_config]),
    )
    source_schema = resolution.get("source_schema", source_schema)
    if source_schema is None:
        source_schema = inspect_source_query_schema(
            request.backend,
            connection_ref["connection"],
            request.query,
        )
    columns = [column.name for column in source_schema]
    if not columns or len(columns) != len(set(columns)):
        message = "Query creation requires inspectable, uniquely named source columns."
        raise InvalidSqlInputError(message)
    target_types = (
        cast("dict[str, str]", normalize_table_schema(request.schema, columns=columns))
        if request.schema is not None
        else map_source_schema_to_target(
            source_schema, target_backend, source_backend=request.backend
        )
    )
    pending_native = requires_query_assignment(target_types, target_backend)
    allow_native = any(
        supports_native_assignment(native, target_backend) for native in target_types.values()
    )
    native_sql_copy = get_backend_adapter(
        target_backend
    ).should_insert_create_table_from_sql_directly(
        source_backend=request.backend,
        source_key=config.connection_key,
        target_key=target_config.connection_key,
    )
    python_source = request.source_values_in_python and not native_sql_copy
    resolution["query_python_consumer"] = python_source
    target_ddl = (
        resolve_operation_ddl(
            target_config,
            cluster_routed_transfer_staging=native_sql_copy,
            ch_engine=None,
            ch_cluster=None,
            ch_sharding_key=None,
            ch_distributed_table=None,
            ch_only_shard=False,
            ch_distributed_engine_template=None,
            ch_distributed_cluster=None,
            ch_shard_on_cluster=None,
            ch_distributed_on_cluster=None,
        )
        if native_sql_copy
        or allow_native
        or getattr(get_backend_adapter(target_backend), "query_input_requires_ddl", False)
        else None
    )
    options = TransferOptions(
        from_db_key=request.alias,
        from_db_backend=request.backend,
        to_db_key=target_alias,
        to_db_backend=target_backend,
        source_sql=request.query,
        target_table=request.target_table,
        transfer_id=cache.setdefault("transfer_id", uuid.uuid4().hex),
        canonical_destination_identity=identity.canonical,
        destination_hash=identity.hash_prefix,
        table_schema=request.schema,
        query_label=request.query_label,
        input_resolution=resolution,
        batch_size=10_000,
        retry_cnt=cache.get("retry_cnt", 5),
        timeout_increment=cache.get("timeout_increment", 5),
        trino_insert_chunk_size=cache.get("trino_insert_chunk_size"),
        source_transfer_staging_schema=config.transfer_staging_schema,
        transfer_staging_schema=target_config.transfer_staging_schema,
        regular_ddl_properties=target_ddl.regular_properties if target_ddl is not None else None,
        staging_ddl_properties=target_ddl.staging_properties if target_ddl is not None else None,
        staging_ch_policy=target_ddl.staging_ch_policy if target_ddl is not None else None,
        source_staging_ch_policy=(
            resolve_cluster_routed_source_staging_ch_policy(config)
            if config.transfer_staging_schema is not None
            else None
        ),
        validate_row_count=True,
    )
    cache["guard_options"] = options
    state = TransferStageState(
        target_exists=False,
        source_columns=columns,
        source_column_types={column.name: column.native_type for column in source_schema},
        internal_columns=resolve_internal_columns(columns, target_backend),
    )
    if native_sql_copy and not pending_native:
        prepared = PreparedQueryInput(options, state, target_types, columns, frozen=False)
        _prepare_native_query_input(
            prepared,
            request,
            source_schema,
            connection_ref,
            target_connection_ref or connection_ref,
        )
        if prepared.frozen:
            cache["prepared_query_input"] = prepared
        return prepared
    if pending_native and not request.source_values_in_python:
        if not options.transfer_staging_schema:
            message = "Native same-db_key validation requires transfer_staging_schema."
            raise InvalidSqlInputError(message)
        freeze_destination_timezone(
            resolution,
            target_backend,
            (target_connection_ref or connection_ref)["connection"],
            target_types,
        )
        state.stage_column_types = target_types
        resolution.update(source_schema=source_schema, native_assignment_pending=True)
        bind_native_text_context(
            resolution,
            config,
            connection_ref["connection"],
            target_types,
            source_types={column.name: cast("str", column.native_type) for column in source_schema},
            source_query=request.query,
            target_config=target_config,
            target_connection=(target_connection_ref or connection_ref)["connection"],
        )
        prepared = PreparedQueryInput(options, state, target_types, columns, frozen=True)
        cache["prepared_query_input"] = prepared
        _prepare_assignment(
            prepared, connection_ref, target_connection_ref or connection_ref, cache
        )
        return prepared
    context = AdaptiveTransferContext(
        options.retry_cnt,
        options.retry_cnt,
        force_freeze=request.force_freeze or pending_native,
        source_values_in_python=python_source,
        allow_pending_native_assignment=allow_native,
    )
    with query_validation_connection(options, target_connection_ref or connection_ref):
        frozen = resolve_adaptive_input(
            options,
            TransferConnectionRefs(
                source=connection_ref, target=target_connection_ref or connection_ref
            ),
            state,
            source_schema,
            context,
        )
    prepared = PreparedQueryInput(options, state, state.stage_column_types or {}, columns, frozen)
    if frozen:
        cache["prepared_query_input"] = prepared
    if pending_native or any(
        item.native_assignment_required for item in resolution.get("resolutions", ())
    ):
        _prepare_assignment(
            prepared, connection_ref, target_connection_ref or connection_ref, cache
        )
    validate_query_client_input(
        prepared,
        target_connection_ref or connection_ref,
        python_consumer=prepared.frozen or python_source,
    )
    return prepared


def _prepare_assignment(
    prepared: PreparedQueryInput,
    source_ref: dict[str, Any],
    target_ref: dict[str, Any],
    cache: dict[str, Any],
) -> None:
    try:
        if "spool" in prepared.options.input_resolution:
            prepare_python_query_assignment(prepared, source_ref, target_ref)
        else:
            prepare_native_sql_assignment(
                prepared.options, prepared.schema, prepared.columns, target_ref
            )
    except BaseException:
        if not query_assignment_recoverable(prepared.options):
            cache.pop("prepared_query_input", None)
        raise


def validate_query_columns(
    options: Any, schema: list[Any], adapter: Any, validator: Any
) -> list[str]:
    columns = [column.name for column in schema]
    validator(columns)
    validate_key_columns_in_columns(options.gp_distributed_by_key, columns)
    for expression, name in (
        (options.partition_by, "partition_by"),
        (options.order_by, "order_by"),
    ):
        adapter.validate_ch_columns_in_columns(expression, columns, name, data_name="source query")
    return columns


def prepare_generic_query_input(
    options: Any,
    connection_ref: dict[str, Any],
    source_schema: list[Any],
    target_connection_ref: dict[str, Any] | None = None,
) -> PreparedQueryInput | None:
    if not options.insert_data:
        return None
    overlap = options.drop_target_if_exists and query_may_read_target(
        options.source_sql,
        options.target_table,
        options.source_backend,
    )
    return prepare_query_input(
        QueryInputRequest(
            options.source_key,
            options.source_backend,
            options.target_table,
            options.source_sql,
            options.table_schema,
            options.query_label,
            force_freeze=overlap
            or (options.source_key == options.target_key and bool(options.setup_sqls)),
            legacy_force_freeze=overlap,
            target_alias=options.target_key,
            target_backend=options.target_backend,
            source_values_in_python=not get_backend_adapter(
                options.target_backend
            ).should_insert_create_table_from_sql_directly(
                source_backend=options.source_backend,
                source_key=options.source_key,
                target_key=options.target_key,
            ),
        ),
        connection_ref,
        options.input_resolution,
        source_schema,
        target_connection_ref,
    )


def cached_query_schema(cache: dict[str, Any]) -> list[Any] | None:
    prepared = cast("PreparedQueryInput | None", cache.get("prepared_query_input"))
    return (
        cast("list[Any]", prepared.options.input_resolution["source_schema"])
        if prepared is not None
        else None
    )


def mark_query_input_mutation(cache: dict[str, Any]) -> None:
    """Keep certified replacement input until publication acknowledges success."""
    prepared = cache.get("prepared_query_input")
    if prepared is not None and prepared.frozen:
        prepared.mutation_started = True


def replay_query_input(
    prepared: PreparedQueryInput,
    connection_ref: dict[str, Any],
    metadata: SqlOperationMetadata,
) -> int:
    options = prepared.options
    total = 0
    if options.input_resolution.get("native_checkpoint") is not None:
        total = replay_native_population(
            prepared,
            connection_ref,
            metadata,
            lambda: replay_native_checkpoint(prepared, connection_ref),
            lambda: require_native_checkpoint(prepared, connection_ref),
        )
        prepared.describe(metadata)
        metadata.inserted_rows = metadata.affected_rows = total
        metadata.data_write_replay_possible = options.retry_cnt > 1
        prepared.publication_succeeded = True
        clear_data_replay_retention()
        return total
    validate_query_client_input(prepared, connection_ref, python_consumer=True, created_target=True)
    if requires_query_assignment(prepared.schema, options.to_db_backend) or any(
        getattr(resolution, "native_assignment_required", False)
        for resolution in options.input_resolution.get("resolutions", [])
    ):
        owned_assignment = options.input_resolution.get("query_native_assignment")
        if owned_assignment is None or owned_assignment.certificate is None:
            require_query_assignment_certificate(options, prepared.schema, connection_ref)
        total = replay_native_population(
            prepared,
            connection_ref,
            metadata,
            lambda: replay_query_assignment(prepared, connection_ref),
            lambda: require_query_assignment_certificate(options, prepared.schema, connection_ref),
        )
        prepared.describe(metadata)
        metadata.inserted_rows = metadata.affected_rows = total
        metadata.data_write_replay_possible = options.retry_cnt > 1
        prepared.publication_succeeded = True
        clear_data_replay_retention()
        return total
    total = replay_query_batches(prepared, connection_ref, insert_fn=insert_rows_batch)
    prepared.describe(metadata)
    metadata.inserted_rows = total
    metadata.affected_rows = total
    metadata.data_write_replay_possible = options.retry_cnt > 1
    prepared.publication_succeeded = True
    clear_data_replay_retention()
    return total


@contextmanager
def query_input_scope(cache: dict[str, Any], configs: list[Any]) -> Iterator[None]:
    """Keep the same guarded checkpoint alive through all target attempts."""
    resolution = cache.setdefault(
        "transfer_input_resolution", configuration_identity_from_configs(configs)
    )
    guard_options = TransferOptions(
        from_db_key=configs[0].connection_key,
        from_db_backend=configs[0].backend,
        to_db_key=configs[-1].connection_key,
        to_db_backend=configs[-1].backend,
        source_sql="",
        target_table="",
        input_resolution=resolution,
        transfer_id=cache.setdefault("transfer_id", uuid.uuid4().hex),
    )
    cache["guard_options"] = guard_options
    with backend_operation() as operation:
        install_configuration_guard(guard_options)
        try:
            yield
        finally:
            prepared = cache.get("prepared_query_input")
            failed_mutation = (
                prepared is not None
                and prepared.mutation_started
                and not prepared.publication_succeeded
            )
            if (
                failed_mutation
                or operation.preserve_recovery
                or operation.structural_replay_blocked
            ):
                cache["retain_checkpoint"] = True
            close_query_input(cache)


def close_query_input(cache: dict[str, Any]) -> None:
    prepared = cache.pop("prepared_query_input", None)
    options = prepared.options if prepared is not None else cache.get("guard_options")
    if options is None:
        return
    spool = options.input_resolution.get("spool")
    if spool is not None and cache.get("retain_checkpoint"):
        try:
            manifest = spool.retain(
                {
                    "source_backend": options.from_db_backend,
                    "target_backend": options.to_db_backend,
                    "target_table": options.target_table,
                    "target_schema": prepared.schema
                    if prepared is not None
                    else options.table_schema,
                }
            )
        except Exception as exc:  # noqa: BLE001 - preserve the original structural failure
            remove_configuration_guard(options)
            time_print(
                "Could not certify the retained query checkpoint manifest "
                f"({type(exc).__name__}); recovery input remains retained.",
                connection=options.to_db_key,
                backend=options.to_db_backend,
                phase="recovery",
            )
            return
        time_print(
            f"Retained certified query input checkpoint: {manifest}",
            connection=options.to_db_key,
            backend=options.to_db_backend,
            phase="recovery",
        )
    try:
        close_native_checkpoint(options, retain_checkpoint=bool(cache.get("retain_checkpoint")))
        close_query_assignment(options, retain_checkpoint=bool(cache.get("retain_checkpoint")))
    finally:
        close_frozen_input(options)
