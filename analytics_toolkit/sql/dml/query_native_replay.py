"""Retry only publication from certified native input to an acknowledged target."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from analytics_toolkit.sql.backends import get_backend_adapter
from analytics_toolkit.sql.backends.creation_resources import (
    require_created_resource,
    supports_created_resource_identity,
)
from analytics_toolkit.sql.backends.native_copy_execution import (
    capture_publication_generation,
    recover_native_publication,
    require_publication_generation,
)
from analytics_toolkit.sql.connection.errors import InvalidSqlInputError
from analytics_toolkit.sql.dml.load.load_sql_table import AmbiguousTableLoadError
from analytics_toolkit.sql.dml.query_replay import _query_replay_retry
from analytics_toolkit.sql.dml.transfer.runtime.retry import (
    close_connection_ref,
    replace_connection,
)
from analytics_toolkit.sql.execution.backend_options import preserve_recovery_artifacts
from analytics_toolkit.sql.execution.retry_cleanup import mark_sql_error

if TYPE_CHECKING:
    from collections.abc import Callable

    from analytics_toolkit.sql.dml.query_input import PreparedQueryInput
    from analytics_toolkit.sql.execution.plans import SqlOperationMetadata


def replay_native_population(
    prepared: PreparedQueryInput,
    connection_ref: dict[str, Any],
    metadata: SqlOperationMetadata,
    publish: Callable[[], int],
    verify: Callable[[], Any] | None = None,
) -> int:
    """A failed data statement never restarts setup, DROP, or CREATE."""
    options = prepared.options
    adapter = get_backend_adapter(options.to_db_backend)

    def operation(attempt: int) -> int:
        completed = _prepare_publication_attempt(
            prepared, connection_ref, metadata, attempt, verify
        )
        if completed is not None:
            return completed
        try:
            return publish()
        except Exception as error:
            mark_sql_error(error, options.to_db_backend)
            adapter.rollback_quietly(connection_ref["connection"])
            preserve_recovery_artifacts(failed=True)
            sanitized = AmbiguousTableLoadError(
                f"Native query publication failed on {options.to_db_key}; "
                "the certified input and target are retained for recovery."
            )
            if getattr(error, "analytics_toolkit_sql_retry_safe", True) is False:
                sanitized.__dict__["analytics_toolkit_sql_retry_safe"] = False
            sanitized.__dict__["analytics_toolkit_sql_backend"] = options.to_db_backend
            raise sanitized from error

    return int(
        _query_replay_retry(options)(
            operation_name="publishing certified native query input",
            retry_cnt=options.retry_cnt,
            timeout_increment=options.timeout_increment,
            operation=operation,
        )
    )


def _prepare_publication_attempt(
    prepared: PreparedQueryInput,
    connection_ref: dict[str, Any],
    metadata: SqlOperationMetadata,
    attempt: int,
    verify: Callable[[], Any] | None,
) -> int | None:
    options = prepared.options
    ownership = options.input_resolution.get("publication_ownership")
    adapter = get_backend_adapter(options.to_db_backend)
    if attempt > 1:
        _reconnect_publication(prepared, connection_ref, ownership)
        metadata.data_write_replay_possible = True
    if ownership is not None and supports_created_resource_identity(adapter):
        if not ownership.scoped_resources:
            message = "Native publication requires the acknowledged target generation."
            raise InvalidSqlInputError(message)
        for resource in ownership.scoped_resources:
            require_created_resource(adapter, connection_ref["connection"], resource)
    if attempt == 1 and options.input_resolution.get("publication_empty_target"):
        options.input_resolution["publication_generation"] = capture_publication_generation(
            adapter, connection_ref["connection"], options.target_table
        )
    if attempt > 1:
        require_publication_generation(
            adapter,
            connection_ref["connection"],
            options.input_resolution.get("publication_generation"),
        )
        if verify is not None:
            verify()
        expected = _publication_snapshot(prepared)
        if expected is not None and options.input_resolution.get("publication_empty_target"):
            return recover_native_publication(
                adapter,
                connection_ref["connection"],
                options.target_table,
                tuple(prepared.columns),
                expected,
            )
    return None


def _reconnect_publication(
    prepared: PreparedQueryInput, connection_ref: dict[str, Any], ownership: Any
) -> None:
    options = prepared.options
    if ownership is None or not ownership.scoped_resources:
        error = InvalidSqlInputError(
            "Native publication retry requires the acknowledged target generation."
        )
        error.__dict__["analytics_toolkit_sql_retry_safe"] = False
        raise error
    factory = options.input_resolution.get("publication_open_connection")
    if factory is None:
        replace_connection(options.to_db_key, connection_ref)
    else:
        close_connection_ref(connection_ref, options.to_db_key, "native_population_retry")
        connection_ref["connection"] = factory(options.to_db_key)


def _publication_snapshot(prepared: PreparedQueryInput) -> Any:
    cache = prepared.options.input_resolution
    checkpoint = cache.get("native_checkpoint")
    if checkpoint is not None and checkpoint.table in checkpoint.snapshots:
        return checkpoint.snapshots[checkpoint.table][1]
    assignment = cache.get("query_native_assignment")
    if assignment is not None and assignment.certificate is not None:
        selected = assignment.snapshots.get(assignment.certificate.stage_table)
        return selected[1] if selected is not None else None
    return None
