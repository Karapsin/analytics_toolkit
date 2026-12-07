"""Exhaustive, encoding-independent control rows for native-copy proofs."""

from __future__ import annotations

from functools import wraps
from typing import Any, Callable

from sqlglot import exp, parse_one

from analytics_toolkit.sql.connection.errors import InvalidSqlInputError

from .codec_registry import used_codec_registry_issue
from .metadata_values import decode_metadata_rows


def _driver(connection: Any) -> str:
    from .client_validation import _native_client_chain  # noqa: PLC0415 -- optional SDK transport.
    from .native_client import NativeClickHouseClient  # noqa: PLC0415 -- no native SDK import.

    return (
        "native"
        if any(
            isinstance(client, NativeClickHouseClient)
            for client in _native_client_chain(connection)
        )
        else "http"
    )


def native_metadata_rows(
    connection: Any,
    query: str,
    *,
    text_columns: tuple[int, ...],
    driver: str | None = None,
) -> list[Any]:
    """Read complete metadata with trusted used codecs and explicit UTF-8 bytes.

    These options apply only to the control query. They never modify the
    source connection's configured row decoding or its process-global registry.
    """
    driver = driver or _driver(connection)
    problem = used_codec_registry_issue(driver, ("String",))
    if problem is not None:
        raise InvalidSqlInputError(problem)
    settings = {"result_overflow_mode": "throw"}
    # The minimum HTTP SDK has no per-call query_limit argument. An explicit
    # complete SELECT limit also prevents its client default from appending a cap.
    tree = parse_one(query, read="clickhouse")
    if isinstance(tree, exp.Query):
        if tree.args.get("limit") is not None:
            query = tree.limit(2**64 - 1).sql(dialect="clickhouse")
        else:
            # Only the top-level limit is ours. Keep native type syntax in
            # source subqueries, including Variant members of Array(Dynamic).
            query = f"{query.rstrip().removesuffix(';')}\nLIMIT {2**64 - 1}"
    if driver == "native":
        result = connection.query(
            query,
            settings={**settings, "strings_as_bytes": True, "strings_encoding": "utf-8"},
        )
    else:
        result = connection.query(
            query,
            settings=settings,
            encoding="utf-8",
            query_formats={"String": "bytes"},
        )
    return decode_metadata_rows(list(result.result_rows), text_columns)


def metadata_path_selected(
    path: tuple[Any, ...], scopes: tuple[tuple[Any, ...], ...] | None
) -> bool:
    """Keep only requested leaves and their required discovery ancestors."""
    return scopes is None or any(
        path[: len(scope)] == scope or scope[: len(path)] == path for scope in scopes
    )


def metadata_depth_guard(function: Callable[..., Any]) -> Callable[..., Any]:
    """Convert compiler recursion exhaustion to a pre-write metadata admission error."""

    @wraps(function)
    def guarded(*args: Any, **kwargs: Any) -> Any:
        try:
            return function(*args, **kwargs)
        except RecursionError:
            message = (
                "Native source metadata exceeds SQL compilation depth; "
                "use an explicit SQL conversion before writing."
            )
            raise InvalidSqlInputError(message) from None

    return guarded
