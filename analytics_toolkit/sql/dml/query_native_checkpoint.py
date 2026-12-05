"""Database-owned query checkpoints; row payloads never cross into Python."""

from __future__ import annotations

import sys
from dataclasses import dataclass, field
from numbers import Integral
from typing import TYPE_CHECKING, Any

import pandas as pd

from analytics_toolkit.general import time_print
from analytics_toolkit.sql.backends import get_backend_adapter
from analytics_toolkit.sql.backends.ch.native_dynamic_metadata import collect_dynamic_types
from analytics_toolkit.sql.backends.ch.native_json_metadata import (
    collect_json_types,
    require_stable_json_carriers,
)
from analytics_toolkit.sql.backends.creation_resources import (
    require_created_resource,
    supports_created_resource_identity,
)
from analytics_toolkit.sql.backends.native_copy_pending import require_supported_native_text_copy
from analytics_toolkit.sql.backends.native_copy_validation import (
    native_copy_query,
    validate_native_copy,
)
from analytics_toolkit.sql.backends.native_text_context import (
    bind_native_text_context,
    resolved_native_text_context,
)
from analytics_toolkit.sql.backends.native_text_dispatch import native_text_copy_expression
from analytics_toolkit.sql.backends.native_text_projection import (
    NativeTextProjection,
    preproject_native_text,
    restore_native_wire_query,
)
from analytics_toolkit.sql.connection.config import get_connection_config
from analytics_toolkit.sql.connection.errors import InvalidSqlInputError
from analytics_toolkit.sql.connection.get_sql_connection import get_sql_connection
from analytics_toolkit.sql.dml.destination_context import freeze_destination_timezone
from analytics_toolkit.sql.dml.load.stage import create_stage_table
from analytics_toolkit.sql.dml.transfer.flow.stage_ownership import (
    cleanup_acknowledged_stages,
    stage_creation_callbacks,
)
from analytics_toolkit.sql.dml.transfer.runtime.models import TransferStageState
from analytics_toolkit.sql.dml.transfer.runtime.retry import run_with_fresh_connection
from analytics_toolkit.sql.execution.backend_options import preserve_recovery_artifacts

if TYPE_CHECKING:
    from analytics_toolkit.sql.dml.query_input import PreparedQueryInput
    from analytics_toolkit.sql.dml.transfer.runtime.models import TransferOptions
    from analytics_toolkit.sql.execution.plans import SqlOperationMetadata


@dataclass
class NativeQueryCheckpoint:
    state: TransferStageState = field(
        default_factory=lambda: TransferStageState(target_exists=False)
    )
    table: str | None = None
    count: int | None = None


def _require_configuration(options: TransferOptions) -> None:
    from .transfer.flow.adaptive_input import (  # noqa: PLC0415 -- selected-backend or cycle-safe import.
        require_frozen_configuration,
    )

    require_frozen_configuration(options)


def prepare_native_checkpoint(prepared: PreparedQueryInput, connection_ref: dict[str, Any]) -> None:
    """Evaluate a complete typed INSERT SELECT before destructive target changes."""
    options = prepared.options
    if not options.transfer_staging_schema:
        message = (
            "Same-db_key query validation or self-replacement requires transfer_staging_schema; "
            "row payloads cannot fall back to Python."
        )
        raise InvalidSqlInputError(message)
    _require_configuration(options)
    freeze_destination_timezone(
        options.input_resolution,
        options.to_db_backend,
        connection_ref["connection"],
        prepared.schema,
    )
    owned = options.input_resolution.setdefault("native_checkpoint", NativeQueryCheckpoint())
    adapter = get_backend_adapter(options.to_db_backend)
    connection = connection_ref["connection"]
    source_types = {
        column.name: column.native_type for column in options.input_resolution["source_schema"]
    }
    if any(not isinstance(native, str) or not native.strip() for native in source_types.values()):
        message = "Native query checkpoint requires complete source type metadata."
        raise InvalidSqlInputError(message)
    projection = _checkpoint_input(prepared, adapter, connection, source_types)
    options.input_resolution["native_preencoded_text"] = projection.encoded_columns
    stage = _create_checkpoint_stage(prepared, owned, connection, projection.storage_types)
    # Only connector-safe carriers are persisted; source metadata stays original.
    adapter.insert_from_query(
        connection,
        stage,
        projection.query,
        projection.storage_types,
        query_label=options.query_label,
    )
    _require_source_flags(adapter, connection, stage, projection, options.query_label)
    source_view = stage
    if projection.wire_columns:
        restored = restore_native_wire_query(
            adapter,
            f"SELECT * FROM {stage}",  # noqa: S608 -- owned backend-quoted checkpoint identifier.
            source_types,
            projection.wire_columns,
        )
        source_view = f"({restored}) AS native_snapshot"
    decoded = options.input_resolution.get("native_decoded_replay", True)
    if decoded:
        _collect_native_type_metadata(prepared, adapter, connection, stage, source_types)
        validate_native_copy(
            adapter,
            connection,
            source_view,
            source_types,
            prepared.schema,
            query_label=options.query_label,
            context=resolved_native_text_context(options.input_resolution),
        )
    count = _checkpoint_count(adapter, connection, stage, options.query_label)
    if (
        source_types != prepared.schema
        or projection.wire_columns
        or _needs_text_projection(adapter, source_types, prepared)
    ):
        source_query = (
            native_copy_query(
                adapter,
                source_view,
                source_types,
                prepared.schema,
                context=resolved_native_text_context(options.input_resolution),
            )
            if decoded
            else _raw_checkpoint_query(adapter, source_view, prepared.schema)
        )
        _require_timestamp_storage(prepared, adapter, connection, source_query)
        final_stage = _create_checkpoint_stage(prepared, owned, connection, prepared.schema)
        _require_timestamp_storage(prepared, adapter, connection, source_query, stage=final_stage)
        adapter.insert_from_query(
            connection, final_stage, source_query, prepared.schema, query_label=options.query_label
        )
        final_count = _checkpoint_count(adapter, connection, final_stage, options.query_label)
        if final_count != count:
            message = "Native query conversion checkpoint row count differs from its frozen source."
            raise InvalidSqlInputError(message)
        stage = final_stage
    owned.table, owned.count = stage, int(count)
    require_native_checkpoint(prepared, connection_ref)


def _raw_checkpoint_query(adapter: Any, table: str, schema: dict[str, str]) -> str:
    columns = ", ".join(
        f"CAST({adapter.quote_identifier(name)} AS {native}) AS {adapter.quote_identifier(name)}"
        for name, native in schema.items()
    )
    return f"SELECT {columns} FROM {table}"  # noqa: S608 -- owned stage, backend-quoted fields and validated declarations.


def _collect_native_type_metadata(
    prepared: PreparedQueryInput,
    adapter: Any,
    connection: Any,
    stage: str,
    source_types: dict[str, str],
) -> None:
    options = prepared.options
    cache = options.input_resolution
    if cache.get("native_dynamic_columns"):
        cache["native_dynamic_types"] = collect_dynamic_types(
            adapter,
            connection,
            stage,
            {
                name: native
                for name, native in source_types.items()
                if name in cache["native_dynamic_columns"]
            },
            query_label=options.query_label,
        )
    json_candidates = cache.get("native_json_columns", set()) | cache.get(
        "native_dynamic_columns", set()
    )
    if json_candidates:
        cache["native_json_paths"] = collect_json_types(
            adapter,
            connection,
            stage,
            {name: source_types[name] for name in json_candidates},
            query_label=options.query_label,
            dynamic_types=cache.setdefault("native_dynamic_types", {}),
        )
        require_stable_json_carriers(resolved_native_text_context(cache) or {})
    if cache.get("native_dynamic_columns") or cache.get("native_json_columns"):
        from analytics_toolkit.sql.backends.native_text_context import (  # noqa: PLC0415 -- only deferred ClickHouse type inventory needs rechecking.
            require_ch_codec_registry,
        )

        require_ch_codec_registry(
            cache["native_text_context"]["driver"],
            source_types,
            prepared.schema,
            cache["native_dynamic_types"],
            cache.get("native_json_paths"),
        )
        require_supported_native_text_copy(
            adapter,
            source_types,
            prepared.schema,
            context=resolved_native_text_context(options.input_resolution),
        )


def _require_timestamp_storage(
    prepared: PreparedQueryInput,
    adapter: Any,
    connection: Any,
    query: str,
    *,
    stage: str | None = None,
) -> None:
    if prepared.options.to_db_backend != "trino":
        return
    from analytics_toolkit.sql.backends.trino.native_timestamp_storage import (  # noqa: PLC0415 -- selected storage capability boundary.
        require_native_timestamp_storage,
    )

    options = prepared.options
    cache = options.input_resolution.setdefault("native_timestamp_storage", {})
    require_native_timestamp_storage(
        adapter,
        connection,
        query,
        prepared.schema,
        table=options.target_table if stage is None else stage,
        cache=cache.setdefault("regular" if stage is None else stage, {}),
        creating=stage is None,
        properties=options.regular_ddl_properties
        if stage is None
        else options.staging_ddl_properties,
        query_label=options.query_label,
    )


def _checkpoint_input(
    prepared: PreparedQueryInput,
    adapter: Any,
    connection: Any,
    source_types: dict[str, str],
) -> NativeTextProjection:
    options = prepared.options
    context = options.input_resolution.get("native_text_context")
    decoded = options.input_resolution.get("native_decoded_replay", True)
    if options.to_db_backend != "gp":
        return preproject_native_text(
            adapter,
            options.source_sql,
            source_types,
            prepared.schema,
            context=context if decoded else {"_native_raw_replay": True},
        )
    from analytics_toolkit.sql.backends.gp.native_copy_metadata import (  # noqa: PLC0415 -- selected backend metadata.
        source_checkpoint_declarations,
        source_checkpoint_query,
    )

    return NativeTextProjection(
        source_checkpoint_query(adapter, options.source_sql, source_types, context=context)
        if decoded
        else options.source_sql,
        source_checkpoint_declarations(
            connection, source_types, context=context if decoded else None
        ),
        (),
        {},
    )


def _require_source_flags(
    adapter: Any,
    connection: Any,
    stage: str,
    projection: NativeTextProjection,
    label: str | None,
) -> None:
    for name, flag in projection.validity_columns.items():
        predicate = adapter.quote_identifier(flag)
        query = f"SELECT 1 FROM {stage} WHERE {predicate} IS NOT TRUE"  # noqa: S608 -- owned stage and quoted generated metadata.
        if adapter.count_source_rows(connection, query, query_label=label):
            message = f"Native source codec cannot decode column {name!r} exactly."
            raise InvalidSqlInputError(message)


def _checkpoint_count(adapter: Any, connection: Any, stage: str, label: str | None) -> int:
    count = adapter.count_table_rows(connection, stage, query_label=label)
    if not isinstance(count, Integral) or isinstance(count, bool) or count < 0:
        message = "Native query checkpoint requires an exact nonnegative row count."
        raise InvalidSqlInputError(message)
    return int(count)


def _needs_text_projection(
    adapter: Any, source_types: dict[str, str], prepared: PreparedQueryInput
) -> bool:
    if not prepared.options.input_resolution.get("native_decoded_replay", True):
        return False
    if prepared.options.input_resolution.get("native_json_replay_columns"):
        return True
    return any(
        native_text_copy_expression(
            adapter,
            adapter.quote_identifier(name),
            source_types[name],
            target_type,
            context=resolved_native_text_context(prepared.options.input_resolution),
        )
        is not None
        for name, target_type in prepared.schema.items()
    )


def _create_checkpoint_stage(
    prepared: PreparedQueryInput,
    owned: NativeQueryCheckpoint,
    connection: Any,
    schema: dict[str, str],
) -> str:
    options = prepared.options
    return create_stage_table(
        options.to_db_backend,
        connection,
        options.target_table,
        pd.DataFrame(columns=prepared.columns),
        column_types=schema,
        connection_key=options.to_db_key,
        query_label=options.query_label,
        transfer_staging_schema=options.transfer_staging_schema,
        destination_hash=options.destination_hash,
        ddl_properties=options.staging_ddl_properties,
        ch_creation_policy=options.staging_ch_policy,
        **stage_creation_callbacks(owned.state, options.to_db_backend),
    )


def require_native_checkpoint(prepared: PreparedQueryInput, connection_ref: dict[str, Any]) -> None:
    options = prepared.options
    _require_configuration(options)
    if "native_json_paths" in options.input_resolution:
        require_stable_json_carriers(resolved_native_text_context(options.input_resolution) or {})
    freeze_destination_timezone(
        options.input_resolution,
        options.to_db_backend,
        connection_ref["connection"],
        prepared.schema,
    )
    if "native_text_context" in options.input_resolution:
        bind_native_text_context(
            options.input_resolution,
            get_connection_config(options.from_db_key),
            connection_ref["connection"],
            prepared.schema,
            source_types={
                column.name: column.native_type
                for column in options.input_resolution["source_schema"]
            },
            source_query=options.source_sql,
        )
    owned = options.input_resolution["native_checkpoint"]
    if owned.table is None or owned.count is None:
        message = "Native query checkpoint population was not acknowledged."
        raise InvalidSqlInputError(message)
    adapter = get_backend_adapter(options.to_db_backend)
    resources = owned.state.owned_stage_scoped_resources
    if supports_created_resource_identity(adapter):
        relevant = [resource for resource, stage in resources if stage == owned.table]
        if not relevant:
            message = "Native query checkpoint has no verified resource identity."
            raise InvalidSqlInputError(message)
        for resource in relevant:
            require_created_resource(adapter, connection_ref["connection"], resource)
    elif not any(stage == owned.table for _resource, stage in owned.state.owned_stage_resources):
        message = "Native query checkpoint ownership was not acknowledged."
        raise InvalidSqlInputError(message)
    count = adapter.count_table_rows(
        connection_ref["connection"], owned.table, query_label=options.query_label
    )
    if count != owned.count:
        message = "Native query checkpoint row count changed before publication."
        raise InvalidSqlInputError(message)


def replay_native_checkpoint(prepared: PreparedQueryInput, connection_ref: dict[str, Any]) -> int:
    require_native_checkpoint(prepared, connection_ref)
    options = prepared.options
    adapter = get_backend_adapter(options.to_db_backend)
    owned = options.input_resolution["native_checkpoint"]
    projection = adapter.column_list_sql(prepared.columns)
    query = f"SELECT {projection} FROM {owned.table}"  # noqa: S608 -- owned rendered stage.
    adapter.insert_from_query(
        connection_ref["connection"],
        options.target_table,
        query,
        prepared.schema,
        query_label=options.query_label,
    )
    return int(owned.count)


def describe_native_checkpoint(
    prepared: PreparedQueryInput, metadata: SqlOperationMetadata
) -> bool:
    owned = prepared.options.input_resolution.get("native_checkpoint")
    if owned is None or owned.count is None:
        return False
    metadata.input_count = metadata.source_rows = owned.count
    metadata.type_resolutions = [
        {
            "column": column.name,
            "source_type": column.native_type,
            "target_type": prepared.schema[column.name],
            "reason": "native_query_checkpoint",
            "certified_input_count": owned.count,
        }
        for column in prepared.options.input_resolution["source_schema"]
    ]
    return True


def close_native_checkpoint(options: TransferOptions, *, retain_checkpoint: bool) -> None:
    owned = options.input_resolution.get("native_checkpoint")
    if owned is None:
        return
    if retain_checkpoint or preserve_recovery_artifacts():
        primary = sys.exc_info()[1]
        if primary is not None:
            primary.__dict__["analytics_toolkit_sql_retained_query_checkpoints"] = {
                "resources": list(owned.state.owned_stage_resources),
                "final_stage": owned.table,
                "row_count": owned.count,
            }
        time_print(f"Retaining native query checkpoints: {owned.state.owned_stage_resources}")
        return

    def run_target(operation: Any) -> Any:
        _require_configuration(options)
        return run_with_fresh_connection(
            options.to_db_key,
            "cleanup_native_query_checkpoint",
            operation,
            open_connection=get_sql_connection,
        )

    acknowledged = {stage for _resource, stage in owned.state.owned_stage_resources}
    unacknowledged = set(owned.state.stage_table_candidates).difference(acknowledged)
    if unacknowledged:
        time_print(f"Retaining unacknowledged native query checkpoints: {sorted(unacknowledged)}")
    primary = sys.exc_info()[1]
    try:
        cleanup_acknowledged_stages(options, owned.state, run_target)
    except Exception as error:
        if primary is None:
            raise
        primary.__dict__["analytics_toolkit_sql_cleanup_error"] = str(error)
        time_print("Retaining native query checkpoint after cleanup failure.", level="warning")
        return
    if not unacknowledged:
        options.input_resolution.pop("native_checkpoint", None)
