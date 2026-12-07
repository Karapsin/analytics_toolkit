"""Database-owned query checkpoints; row payloads never cross into Python."""

from __future__ import annotations

import sys
from contextlib import contextmanager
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
)
from analytics_toolkit.sql.backends.creation_resources import (
    supports_stage_resource_identity as supports_created_resource_identity,
)
from analytics_toolkit.sql.backends.native_copy_budget import require_native_insert_size
from analytics_toolkit.sql.backends.native_copy_execution import native_copy_scope
from analytics_toolkit.sql.backends.native_copy_pending import require_supported_native_text_copy
from analytics_toolkit.sql.backends.native_copy_snapshot import (
    NativeSnapshot,
    capture_native_snapshot,
)
from analytics_toolkit.sql.backends.native_copy_validation import (
    native_copy_query,
    validate_native_copy,
)
from analytics_toolkit.sql.backends.native_text_context import (
    bind_native_text_context,
    resolved_native_text_context,
)
from analytics_toolkit.sql.backends.native_text_dispatch import (
    native_text_copy_expression,  # noqa: F401 -- retained internal compatibility import.
)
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
    from collections.abc import Iterator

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
    snapshots: dict[str, tuple[tuple[str, ...], NativeSnapshot]] = field(default_factory=dict)


@dataclass(frozen=True)
class _NativeCheckpointSource:
    table: str
    view: str
    types: dict[str, str]
    count: int


def _require_configuration(options: TransferOptions) -> None:
    from .transfer.flow.adaptive_input import (  # noqa: PLC0415 -- selected-backend or cycle-safe import.
        require_frozen_configuration,
    )

    require_frozen_configuration(options)


def prepare_native_checkpoint(prepared: PreparedQueryInput, connection_ref: dict[str, Any]) -> None:
    """Evaluate a complete typed INSERT SELECT before destructive target changes."""
    with native_copy_scope(
        get_backend_adapter(prepared.options.to_db_backend), connection_ref["connection"]
    ):
        _prepare_native_checkpoint(prepared, connection_ref)


def _prepare_native_checkpoint(
    prepared: PreparedQueryInput, connection_ref: dict[str, Any]
) -> None:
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
    source_types = {**source_types, **projection.converted_types}
    options.input_resolution["native_effective_source_types"] = source_types
    options.input_resolution["native_preencoded_text"] = projection.encoded_columns
    stage = _create_checkpoint_stage(
        prepared, owned, connection, projection.storage_types, source_query=projection.query
    )
    _require_stage_generation(prepared, connection, stage)
    # Only connector-safe carriers are persisted; source metadata stays original.
    with _source_session_scope(prepared, source_types):
        adapter.insert_from_query(
            connection,
            stage,
            projection.query,
            projection.storage_types,
            query_label=options.query_label,
        )
    _require_stage_generation(prepared, connection, stage)
    raw_snapshot = _capture_stage_snapshot(prepared, connection, stage, projection.storage_types)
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
    _resolve_inferred_schema(prepared, adapter, connection, source_view, source_types)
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
    if count != raw_snapshot.count:
        message = "Native query checkpoint row count changed during source certification."
        raise InvalidSqlInputError(message)
    if (
        source_types != prepared.schema
        or projection.wire_columns
        or _needs_text_projection(adapter, source_types, prepared)
    ):
        stage = _convert_checkpoint(
            prepared,
            owned,
            connection,
            _NativeCheckpointSource(stage, source_view, source_types, count),
        )
    else:
        _require_stage_snapshot(prepared, connection, stage)
    require_native_insert_size(
        adapter,
        options.target_table,
        f"SELECT {adapter.column_list_sql(prepared.columns)} FROM {stage}",  # noqa: S608 -- owned rendered stage.
        prepared.schema,
        resolved_native_text_context(options.input_resolution),
        query_label=options.query_label,
    )
    owned.table, owned.count = stage, int(count)
    require_native_checkpoint(prepared, connection_ref, check_content=False)


def _convert_checkpoint(
    prepared: PreparedQueryInput,
    owned: NativeQueryCheckpoint,
    connection: Any,
    source: _NativeCheckpointSource,
) -> str:
    options = prepared.options
    adapter = get_backend_adapter(options.to_db_backend)
    source_query = (
        native_copy_query(
            adapter,
            source.view,
            source.types,
            prepared.schema,
            context=resolved_native_text_context(options.input_resolution),
        )
        if options.input_resolution.get("native_decoded_replay", True)
        else _raw_checkpoint_query(adapter, source.view, prepared.schema)
    )
    _require_timestamp_storage(prepared, adapter, connection, source_query)
    final_stage = _create_checkpoint_stage(
        prepared, owned, connection, prepared.schema, source_query=source_query
    )
    _require_stage_generation(prepared, connection, source.table)
    _require_stage_generation(prepared, connection, final_stage)
    _require_timestamp_storage(prepared, adapter, connection, source_query, stage=final_stage)
    _require_stage_snapshot(prepared, connection, source.table)
    adapter.insert_from_query(
        connection, final_stage, source_query, prepared.schema, query_label=options.query_label
    )
    _require_stage_generation(prepared, connection, final_stage)
    final_count = _checkpoint_count(adapter, connection, final_stage, options.query_label)
    if final_count != source.count:
        message = "Native query conversion checkpoint row count differs from its frozen source."
        raise InvalidSqlInputError(message)
    snapshot = _capture_stage_snapshot(prepared, connection, final_stage, prepared.schema)
    if snapshot.count != source.count:
        message = "Native query checkpoint row count changed during conversion certification."
        raise InvalidSqlInputError(message)
    return final_stage


@contextmanager
def _source_session_scope(
    prepared: PreparedQueryInput, source_types: dict[str, str]
) -> Iterator[None]:
    if prepared.options.to_db_backend != "gp":
        yield
        return
    from analytics_toolkit.sql.backends.gp.native_text_session import (  # noqa: PLC0415 -- source transaction policy exists only for Greenplum.
        capture_native_session,
        capture_source_session,
        finish_source_session,
    )

    source_connection: Any = None

    def capture(connection: Any) -> None:
        nonlocal source_connection
        source_connection = connection
        prepared.options.input_resolution["native_source_session"] = capture_native_session(
            connection,
            source_types.values(),
            policies=(prepared.options.input_resolution.get("native_text_context") or {}).get(
                "gp_types"
            ),
        )

    with capture_source_session(capture):
        yield
    if source_connection is not None:
        finish_source_session(
            prepared.options.input_resolution, source_connection, source_types.values()
        )


def _resolve_inferred_schema(
    prepared: PreparedQueryInput,
    adapter: Any,
    connection: Any,
    source: str,
    source_types: dict[str, str],
) -> None:
    if (
        prepared.options.to_db_backend != "trino"
        or getattr(prepared.options, "table_schema", None) is not None
    ):
        return
    from analytics_toolkit.sql.backends.trino.native_query_inference import (  # noqa: PLC0415 -- selected backend aggregate inference.
        infer_native_query_schema,
    )

    prepared.schema = infer_native_query_schema(
        adapter,
        connection,
        source,
        source_types,
        prepared.schema,
        query_label=prepared.options.query_label,
    )
    prepared.state.stage_column_types = prepared.schema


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
    driver = (cache.get("native_text_context") or {}).get("driver")
    paths = (
        tuple(
            dict.fromkeys(
                (*cache.get("native_text_scopes", ()), *cache.get("native_json_replay_paths", ()))
            )
        )
        or None
    )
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
            driver=driver,
            paths=paths,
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
            driver=driver,
            paths=paths,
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


def _require_timestamp_storage(  # noqa: PLR0913 -- source proof distinguishes planned, stage and actual target storage.
    prepared: PreparedQueryInput,
    adapter: Any,
    connection: Any,
    query: str,
    *,
    stage: str | None = None,
    live: bool = False,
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
        cache=cache.setdefault(
            "actual_target" if live else "regular" if stage is None else stage, {}
        ),
        creating=stage is None and not live,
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
        targets = prepared.schema
        if options.to_db_backend == "trino" and getattr(options, "table_schema", None) is None:
            from analytics_toolkit.sql.backends.trino.native_query_inference import (  # noqa: PLC0415 -- inference must follow lossless persistence.
                inference_projection_types,
            )

            targets = inference_projection_types(adapter, source_types, targets)
        return preproject_native_text(
            adapter,
            options.source_sql,
            source_types,
            targets,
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
            message = (
                f"Native source codec cannot decode column {name!r} exactly; "
                "use an explicit source SQL conversion."
            )
            raise InvalidSqlInputError(message)


def _checkpoint_count(adapter: Any, connection: Any, stage: str, label: str | None) -> int:
    count = adapter.count_table_rows(connection, stage, query_label=label)
    if not isinstance(count, Integral) or isinstance(count, bool) or count < 0:
        message = "Native query checkpoint requires an exact nonnegative row count."
        raise InvalidSqlInputError(message)
    return int(count)


def _require_stage_generation(prepared: PreparedQueryInput, connection: Any, stage: str) -> None:
    """Every stage must retain its acknowledged generation before it is consumed."""
    owned = prepared.options.input_resolution["native_checkpoint"]
    adapter = get_backend_adapter(prepared.options.to_db_backend)
    if supports_created_resource_identity(adapter):
        relevant = [
            resource for resource, name in owned.state.owned_stage_scoped_resources if name == stage
        ]
        if not relevant:
            message = "Native query checkpoint has no verified resource identity."
            raise InvalidSqlInputError(message)
        for resource in relevant:
            require_created_resource(adapter, connection, resource)
    elif not any(name == stage for _resource, name in owned.state.owned_stage_resources):
        message = "Native query checkpoint ownership was not acknowledged."
        raise InvalidSqlInputError(message)


def _needs_text_projection(
    adapter: Any, source_types: dict[str, str], prepared: PreparedQueryInput
) -> bool:
    """Decoded replay always applies the recursive conversion, including equal types."""
    del adapter, source_types
    return bool(prepared.options.input_resolution.get("native_decoded_replay", True))


def _create_checkpoint_stage(
    prepared: PreparedQueryInput,
    owned: NativeQueryCheckpoint,
    connection: Any,
    schema: dict[str, str],
    *,
    source_query: str | None = None,
) -> str:
    options = prepared.options
    callbacks = stage_creation_callbacks(owned.state, options.to_db_backend, native_identity=True)
    visible = callbacks["on_stage_candidate"]

    def candidate(name: str) -> None:
        if source_query is not None:
            require_native_insert_size(
                get_backend_adapter(options.to_db_backend),
                name,
                source_query,
                schema,
                resolved_native_text_context(options.input_resolution),
                query_label=options.query_label,
            )
        visible(name)

    callbacks["on_stage_candidate"] = candidate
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
        trino_generation_identity=True,
        **callbacks,
    )


def _capture_stage_snapshot(
    prepared: PreparedQueryInput, connection: Any, stage: str, schema: dict[str, str]
) -> NativeSnapshot:
    owned = prepared.options.input_resolution["native_checkpoint"]
    columns = tuple(schema)
    receipt = capture_native_snapshot(
        get_backend_adapter(prepared.options.to_db_backend),
        connection,
        stage,
        columns,
        prepared.options.query_label,
    )
    owned.snapshots[stage] = (columns, receipt)
    return receipt


def _require_stage_snapshot(
    prepared: PreparedQueryInput, connection: Any, stage: str
) -> NativeSnapshot:
    owned = prepared.options.input_resolution["native_checkpoint"]
    expected = owned.snapshots.get(stage)
    if expected is None:
        message = "Native query checkpoint has no certified content snapshot."
        raise InvalidSqlInputError(message)
    columns, receipt = expected
    current = capture_native_snapshot(
        get_backend_adapter(prepared.options.to_db_backend),
        connection,
        stage,
        columns,
        prepared.options.query_label,
    )
    if current != receipt:
        detail = "row count" if current.count != receipt.count else "content"
        message = f"Native query checkpoint {detail} changed before publication."
        raise InvalidSqlInputError(message)
    return current


def require_native_checkpoint(
    prepared: PreparedQueryInput, connection_ref: dict[str, Any], *, check_content: bool = True
) -> None:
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
            target_config=get_connection_config(options.to_db_key),
            target_connection=connection_ref["connection"],
        )
    owned = options.input_resolution["native_checkpoint"]
    if owned.table is None or owned.count is None:
        message = "Native query checkpoint population was not acknowledged."
        raise InvalidSqlInputError(message)
    _require_stage_generation(prepared, connection_ref["connection"], owned.table)
    current = (
        _require_stage_snapshot(prepared, connection_ref["connection"], owned.table)
        if check_content
        else owned.snapshots[owned.table][1]
    )
    if current.count != owned.count:
        message = "Native query checkpoint row count changed before publication."
        raise InvalidSqlInputError(message)


def replay_native_checkpoint(prepared: PreparedQueryInput, connection_ref: dict[str, Any]) -> int:
    with native_copy_scope(
        get_backend_adapter(prepared.options.to_db_backend), connection_ref["connection"]
    ):
        return _replay_native_checkpoint(prepared, connection_ref)


def _replay_native_checkpoint(prepared: PreparedQueryInput, connection_ref: dict[str, Any]) -> int:
    require_native_checkpoint(prepared, connection_ref)
    options = prepared.options
    adapter = get_backend_adapter(options.to_db_backend)
    owned = options.input_resolution["native_checkpoint"]
    projection = adapter.column_list_sql(prepared.columns)
    query = f"SELECT {projection} FROM {owned.table}"  # noqa: S608 -- owned rendered stage.
    require_native_insert_size(
        adapter,
        options.target_table,
        query,
        prepared.schema,
        resolved_native_text_context(options.input_resolution),
        query_label=options.query_label,
    )
    _require_timestamp_storage(prepared, adapter, connection_ref["connection"], query, live=True)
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
