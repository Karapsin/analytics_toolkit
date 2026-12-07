"""Clear certified-empty existing targets through their native write-mode policy."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from analytics_toolkit.sql.backends import get_backend_adapter
from analytics_toolkit.sql.backends.finalization_outcome import record_final_target_rows
from analytics_toolkit.sql.backends.models import TargetWriteModeRequest
from analytics_toolkit.sql.execution.backend_options import require_complete_operation

if TYPE_CHECKING:
    from analytics_toolkit.sql.dml.transfer.runtime.models import (
        TransferOptions,
        TransferStageState,
    )


def truncate_empty_existing_target(
    options: TransferOptions,
    state: TransferStageState,
    run_target_operation: Any,
    *,
    target_connection_runner: Any | None,
) -> bool:
    adapter = get_backend_adapter(options.to_db_backend)
    if not (state.target_exists and options.write_mode == "truncate_insert"):
        return False
    object.__setattr__(options, "final_target_rows", None)
    require_complete_operation("Destructive finalization requires complete source coverage.")
    run_target_operation(
        options,
        "finalize_target",
        lambda ref: adapter.apply_target_write_mode(
            TargetWriteModeRequest(
                connection=ref["connection"],
                table_name=options.target_table,
                write_mode=options.write_mode,
                target_exists=True,
                replace_existing_non_ch=adapter.transfer_replace_existing_non_ch(),
                ch_cluster=options.ch_cluster,
                query_label=options.query_label,
                connection_label=options.to_db_key,
                connection_key=options.to_db_key,
                ch_retry_per_host_drops=options.ch_retry_per_host_drops,
                ch_only_shard=options.ch_only_shard,
            )
        ),
        target_connection_runner=target_connection_runner,
    )
    object.__setattr__(options, "final_target_rows", 0)
    record_final_target_rows(0)
    return True
