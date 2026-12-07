"""Bind backend execution policy for a server-side checkpoint copy."""

from __future__ import annotations

from contextlib import contextmanager
from typing import TYPE_CHECKING, Any

from analytics_toolkit.sql.connection.errors import InvalidSqlInputError

from .native_copy_snapshot import NativeSnapshot, capture_native_snapshot

if TYPE_CHECKING:
    from collections.abc import Iterator


@contextmanager
def native_copy_scope(adapter: Any, _connection: Any) -> Iterator[None]:
    if adapter.backend != "ch":
        yield
        return
    from .ch.outage_context import server_side_copy  # noqa: PLC0415 - backend import cycle.

    with server_side_copy():
        yield


def query_creation_requires_preparation(backend: str, *, overlap: bool, replacing: bool) -> bool:
    return overlap or backend == "gp" or (replacing and backend == "trino")


def materialize_script_before_checkpoint(backend: str, *, same_key: bool) -> bool:
    return not same_key or backend != "trino"


def capture_publication_generation(adapter: Any, connection: Any, table: str) -> Any:
    if adapter.backend != "trino":
        return None
    from .trino.native_publication import (  # noqa: PLC0415 -- selected connector proof.
        capture_publication_generation as capture,
    )

    return capture(connection, table)


def require_publication_generation(adapter: Any, connection: Any, receipt: Any) -> None:
    if adapter.backend != "trino":
        return
    from .trino.native_publication import (  # noqa: PLC0415 -- selected connector proof.
        require_publication_generation as require,
    )

    require(connection, receipt)


def recover_native_publication(
    adapter: Any,
    connection: Any,
    table: str,
    columns: tuple[str, ...],
    expected: NativeSnapshot,
) -> int | None:
    """Resolve a lost GP COMMIT acknowledgement for a newly created empty target."""
    if adapter.backend not in {"gp", "trino"}:
        return None
    try:
        actual = capture_native_snapshot(adapter, connection, table, columns)
    except Exception as error:
        message = "Cannot reconcile the native publication target; retaining it for recovery."
        raise InvalidSqlInputError(message) from error
    if actual == expected:
        return expected.count
    if actual.count:
        message = "Native publication target differs from its certified input; retaining it."
        raise InvalidSqlInputError(message)
    return None
