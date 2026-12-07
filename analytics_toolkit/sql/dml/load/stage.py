from __future__ import annotations

# ruff: noqa: PLR0913, TID252
import uuid
from contextlib import nullcontext
from typing import TYPE_CHECKING, Any

import pandas as pd
from sqlglot import exp, parse_one

from analytics_toolkit.general import time_print
from analytics_toolkit.sql.backends.trino.created_resources import stage_creation_scope
from analytics_toolkit.sql.connection.errors import SqlTableReadinessError
from analytics_toolkit.sql.execution.retry_cleanup import (
    cleanup_preserving_error,
    mark_sql_error,
)

from ...backends import SUPPORTED_BACKENDS, get_backend_adapter
from ...backends.transfer_stage import (
    build_transfer_stage_tail,
    collision_stage_suffix,
    fit_hashed_stage_identifier,
)
from ...connection.refs import ensure_connection_ref
from ...core.identifiers import sqlglot_dialect as _registry_sqlglot_dialect
from ...ddl.api import _create_sql_table_with_connection
from ..table._basic_ops import table_exists
from ..table.maintenance import drop_table, drop_table_with_retry
from .resource_ownership import cluster_scoped_creation, resolve_stage_creation_policy

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

    from analytics_toolkit.sql.ddl.creation_resources import CreatedTableResource


CLICKHOUSE_TABLE_ALREADY_EXISTS_CODE = 57
STAGE_TABLE_NAME_MAX_ATTEMPTS = 10
STAGE_TABLE_RANDOM_SUFFIX_LENGTH = 8


def create_stage_table(
    connection_type: str,
    connection: Any,
    target_table: str,
    batch: pd.DataFrame,
    column_types: Mapping[str, str] | None = None,
    table_schema: Mapping[str, str] | None = None,
    gp_distributed_by_key: list[str] | None = None,
    connection_key: str | None = None,
    query_label: str | None = None,
    transfer_staging_schema: str | None = None,
    transfer_staging_username: str | None = None,
    random_suffix: str | None = None,
    destination_hash: str | None = None,
    on_stage_candidate: Callable[[str], None] | None = None,
    on_stage_owned: Callable[[str], None] | None = None,
    on_resource_created: Callable[[str], None] | None = None,
    log_prefix: str = "",
    ddl_properties: Mapping[str, Any] | None = None,
    ch_creation_policy: Any = None,
    on_scoped_resource_created: Callable[[CreatedTableResource], None] | None = None,
    *,
    trino_generation_identity: bool = False,
) -> str:
    ch_creation_policy = resolve_stage_creation_policy(
        connection_type, connection_key, ch_creation_policy
    )
    preferred_suffix = random_suffix or uuid.uuid4().hex[:8]
    for attempt in range(1, STAGE_TABLE_NAME_MAX_ATTEMPTS + 1):
        candidate_suffix = (
            preferred_suffix
            if attempt == 1
            else _collision_stage_suffix(
                connection_type,
                preferred_suffix,
                destination_hash=destination_hash,
            )
        )
        stage_table = build_stage_table_name(
            connection_type,
            target_table,
            transfer_staging_schema=transfer_staging_schema,
            transfer_staging_username=transfer_staging_username,
            random_suffix=candidate_suffix,
            destination_hash=destination_hash,
        )
        if table_exists(
            connection_type,
            connection,
            stage_table,
            connection_key=connection_key or connection_type,
        ):
            time_print(
                f"{log_prefix}Stage table name collision detected for {stage_table}; "
                f"retrying with a new name ({attempt}/{STAGE_TABLE_NAME_MAX_ATTEMPTS})"
            )
            continue

        create_kwargs: dict[str, Any] = {}
        if query_label is not None:
            create_kwargs["query_label"] = query_label
        create_schema = table_schema or column_types
        if create_schema is not None:
            create_kwargs["table_schema"] = create_schema
        if ddl_properties is not None:
            create_kwargs["ddl_properties"] = ddl_properties
        if ch_creation_policy is not None:
            create_kwargs["ch_creation_policy"] = ch_creation_policy
        if on_stage_candidate is not None:
            # ClickHouse can create a shard companion before its logical
            # distributed table fails. Register the collision-free name before
            # executing DDL so policy-aware cleanup can remove either partial.
            on_stage_candidate(stage_table)
        acknowledged: list[str] = []

        create_kwargs.update(
            _creation_observers(acknowledged, on_resource_created, on_scoped_resource_created)
        )
        try:
            with stage_creation_scope() if trino_generation_identity else nullcontext():
                _create_sql_table_with_connection(
                    connection_type,
                    connection,
                    stage_table,
                    None if create_schema is not None else batch,
                    connection_key=connection_key or connection_type,
                    ddl_scope="staging",
                    gp_distributed_by_key=gp_distributed_by_key,
                    **create_kwargs,
                )
        except Exception as exc:  # noqa: BLE001 -- classify driver collisions, rethrow every other failure.
            _require_confirmed_collision(
                exc,
                acknowledged,
                stage_table,
                clustered=cluster_scoped_creation(ch_creation_policy),
            )
            time_print(
                f"{log_prefix}Stage table creation raced for {stage_table}; retrying with "
                f"a new name ({attempt}/{STAGE_TABLE_NAME_MAX_ATTEMPTS})"
            )
            continue
        if on_stage_owned is not None:
            on_stage_owned(stage_table)
        return stage_table

    raise RuntimeError(
        "Stage table name collision detected; could not generate a unique "
        "stage table name after "
        f"{STAGE_TABLE_NAME_MAX_ATTEMPTS} attempts."
    )


def _creation_observers(
    acknowledged: list[str], callback: Any, scoped_callback: Any
) -> dict[str, Any]:
    observers = {"on_resource_created": _ownership_callback(acknowledged, callback)}
    if scoped_callback is not None:
        observers["on_scoped_resource_created"] = scoped_callback
    return observers


def _ownership_callback(acknowledged: list[str], callback: Any) -> Any:
    def register(resource: str) -> None:
        acknowledged.append(resource)
        if callback is not None:
            callback(resource)

    return register


def _require_confirmed_collision(
    exc: Exception, acknowledged: list[str], stage: str, *, clustered: bool = False
) -> None:
    _raise_if_readiness_failure(exc)
    if acknowledged or clustered or not _is_confirmed_create_collision(exc):
        exc.__dict__["analytics_toolkit_sql_stage_candidate"] = stage
        exc.__dict__["analytics_toolkit_sql_acknowledged_resources"] = tuple(acknowledged)
        if clustered and _is_confirmed_create_collision(exc):
            exc.__dict__["analytics_toolkit_sql_retry_safe"] = False
        raise exc


def _raise_if_readiness_failure(exc: Exception) -> None:
    if isinstance(exc, SqlTableReadinessError):
        raise exc


def _is_confirmed_create_collision(exc: Exception) -> bool:
    code = getattr(exc, "code", None)
    sqlstate = getattr(exc, "pgcode", None) or getattr(exc, "sqlstate", None)
    error_name = getattr(exc, "error_name", None)
    return (
        code == CLICKHOUSE_TABLE_ALREADY_EXISTS_CODE
        or sqlstate == "42P07"
        or error_name == "TABLE_ALREADY_EXISTS"
    )


def _collision_stage_suffix(
    connection_type: str,
    preferred_suffix: str,
    *,
    destination_hash: str | None,
) -> str:
    if destination_hash is not None:
        return collision_stage_suffix(
            connection_type,
            preferred_suffix,
            uuid.uuid4().hex,
        )
    return f"{preferred_suffix}__c_{uuid.uuid4().hex[:8]}"


def cleanup_stage_table(
    connection_type: str,
    connection: Any,
    stage_table: str,
    *,
    query_label: str | None = None,
    if_exists: bool = True,
    ch_creation_policy: Any = None,
) -> None:
    if connection_type == "ch" and ch_creation_policy is not None:
        adapter = get_backend_adapter(connection_type)
        adapter.execute_commands(
            connection,
            adapter.build_creation_policy_cleanup_sqls(
                stage_table,
                ch_creation_policy,
                query_label=query_label,
                if_exists=if_exists,
            ),
        )
        return
    drop_table(
        connection_type,
        connection,
        stage_table,
        query_label=query_label,
        if_exists=if_exists,
    )


def cleanup_stage_table_with_retry(
    connection_type: str,
    connection_key: str,
    connection_ref: dict[str, Any],
    stage_table: str,
    *,
    retry_fn: Any,
    retry_cnt: int,
    timeout_increment: float,
    rollback_fn: Any,
    replace_connection_fn: Any,
    query_label: str | None = None,
    if_exists: bool = True,
    ch_creation_policy: Any = None,
    operation_label: str = "stage table",
) -> None:
    if connection_type == "ch" and ch_creation_policy is not None:

        def operation(attempt: int) -> None:
            connection = None
            try:
                if attempt > 1:
                    replace_connection_fn(connection_key, connection_ref)
                connection = ensure_connection_ref(connection_key, connection_ref)
                cleanup_stage_table(
                    connection_type,
                    connection,
                    stage_table,
                    query_label=query_label,
                    if_exists=if_exists,
                    ch_creation_policy=ch_creation_policy,
                )
            except Exception as exc:
                mark_sql_error(exc, connection_type)
                if connection is not None:
                    cleanup_preserving_error(
                        lambda: rollback_fn(connection),
                        error=exc,
                        phase="rollback after stage cleanup",
                    )
                raise

        retry_fn(
            operation_name=(f"dropping {operation_label} {stage_table} on {connection_key}"),
            retry_cnt=retry_cnt,
            timeout_increment=timeout_increment,
            operation=operation,
        )
        return
    operation_kwargs = (
        {"operation_label": operation_label} if operation_label != "stage table" else {}
    )
    drop_table_with_retry(
        connection_type,
        connection_key,
        connection_ref,
        stage_table,
        retry_fn=retry_fn,
        retry_cnt=retry_cnt,
        timeout_increment=timeout_increment,
        rollback_fn=rollback_fn,
        replace_connection_fn=replace_connection_fn,
        query_label=query_label,
        if_exists=if_exists,
        **operation_kwargs,
    )


def build_stage_table_name(
    connection_type: str,
    table_name: str,
    transfer_staging_schema: str | None = None,
    transfer_staging_username: str | None = None,
    random_suffix: str | None = None,
    destination_hash: str | None = None,
) -> str:
    dialect = sqlglot_dialect(connection_type)
    table = parse_one(table_name, read=dialect, into=exp.Table)
    if not isinstance(table, exp.Table) or not isinstance(table.this, exp.Identifier):
        raise ValueError(f"Invalid target table name: {table_name}")

    if transfer_staging_schema is not None:
        staging_schema_table = parse_one(
            f"{transfer_staging_schema}.__analytics_toolkit_stage_marker__",
            read=dialect,
            into=exp.Table,
        )
        if not isinstance(staging_schema_table, exp.Table) or not isinstance(
            staging_schema_table.this, exp.Identifier
        ):
            raise ValueError(
                f"Invalid transfer_staging_schema for {connection_type}: {transfer_staging_schema}"
            )
        table.set("catalog", staging_schema_table.args.get("catalog"))
        table.set("db", staging_schema_table.args.get("db") or staging_schema_table.this)

    stage_suffix = random_suffix or uuid.uuid4().hex[:8]
    if destination_hash is None:
        stage_identifier = _build_legacy_stage_identifier(
            connection_type,
            table,
            transfer_staging_username,
            stage_suffix,
        )
        stage_table = table.copy()
        stage_table.set("this", stage_identifier)
        return stage_table.sql(dialect=dialect)
    resolved_destination_hash = destination_hash
    stage_identifier = _build_stage_identifier(
        connection_type,
        table,
        transfer_staging_username,
        stage_suffix,
        resolved_destination_hash,
    )
    stage_table = table.copy()
    stage_table.set("this", stage_identifier)
    return stage_table.sql(dialect=dialect)


def build_stage_table_prefix(
    connection_type: str,
    table_name: str,
    transfer_staging_username: str | None,
    destination_hash: str | None = None,
    *,
    gp_style: bool = True,
) -> str:
    dialect = sqlglot_dialect(connection_type)
    table = parse_one(table_name, read=dialect, into=exp.Table)
    if not isinstance(table, exp.Table) or not isinstance(table.this, exp.Identifier):
        raise ValueError(f"Invalid target table name: {table_name}")

    if destination_hash is None:
        base_identifier = _stage_base_identifier(
            connection_type,
            str(table.this.this),
            transfer_staging_username,
            stage_suffix="x" * STAGE_TABLE_RANDOM_SUFFIX_LENGTH,
            gp_style=gp_style,
        )
        if transfer_staging_username:
            return f"{base_identifier}__analytics_toolkit_{transfer_staging_username}__stage__"
        return f"{base_identifier}__stage__"
    resolved_destination_hash = destination_hash
    suffix = "x" * STAGE_TABLE_RANDOM_SUFFIX_LENGTH
    identifier = _build_stage_identifier(
        connection_type,
        table,
        transfer_staging_username,
        suffix,
        resolved_destination_hash,
    )
    return str(identifier.this)[: -len(suffix)]


def _build_stage_identifier(
    connection_type: str,
    table: exp.Table,
    transfer_staging_username: str | None,
    stage_suffix: str,
    destination_hash: str,
) -> exp.Identifier:
    prefix = f"{destination_hash}__"
    readable_base = str(table.this.this)
    tail = build_transfer_stage_tail(
        connection_type,
        transfer_staging_username,
        stage_suffix,
    )
    identifier = fit_hashed_stage_identifier(
        connection_type,
        prefix,
        readable_base,
        tail,
    )
    return exp.to_identifier(
        identifier,
        quoted=bool(table.this.args.get("quoted")) or identifier[0].isdigit(),
    )


def _build_legacy_stage_identifier(
    connection_type: str,
    table: exp.Table,
    transfer_staging_username: str | None,
    stage_suffix: str,
) -> exp.Identifier:
    base_identifier = _stage_base_identifier(
        connection_type,
        str(table.this.this),
        transfer_staging_username,
        stage_suffix=stage_suffix,
    )
    if transfer_staging_username:
        identifier = (
            f"{base_identifier}__analytics_toolkit_{transfer_staging_username}"
            f"__stage__{stage_suffix}"
        )
    else:
        identifier = f"{base_identifier}__stage__{stage_suffix}"
    return exp.to_identifier(
        identifier,
        quoted=bool(table.this.args.get("quoted")),
    )


def _stage_base_identifier(
    connection_type: str,
    base_identifier: str,
    transfer_staging_username: str | None,
    stage_suffix: str,
    *,
    gp_style: bool = True,
) -> str:
    if connection_type not in SUPPORTED_BACKENDS:
        raise KeyError(connection_type)
    adapter_backend = "gp" if gp_style else connection_type
    return get_backend_adapter(adapter_backend).stage_base_identifier(
        base_identifier,
        transfer_staging_username,
        stage_suffix,
    )


def sqlglot_dialect(connection_type: str) -> str:
    return _registry_sqlglot_dialect(connection_type)
