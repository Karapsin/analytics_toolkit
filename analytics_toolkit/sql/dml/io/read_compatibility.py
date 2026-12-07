"""Retain explicit dataframe-provider hooks when no stream replaces them."""

from __future__ import annotations

from typing import Any


def uses_legacy_read(adapter: Any, query: str) -> bool:
    from analytics_toolkit.sql.backends.base import (  # noqa: PLC0415 -- registry initialized before read dispatch.
        BackendAdapter,
    )

    policy = getattr(adapter, "requires_eager_read", None)
    if callable(policy) and policy(query):
        return True
    stream = getattr(adapter, "iter_read_columns", None)
    if not callable(stream):
        return True
    owners = type(adapter).__mro__
    stream_owner = next(
        (i for i, owner in enumerate(owners) if "iter_read_columns" in vars(owner)), None
    )
    if stream_owner is not None and any(
        name in vars(owner)
        for owner in owners[:stream_owner]
        for name in ("read_dataframe", "_read_dataframe_impl")
    ):
        return True
    stream_impl = getattr(stream, "__func__", stream)
    if stream_impl is not BackendAdapter.iter_read_columns:
        return False
    for name in ("read_dataframe", "_read_dataframe_impl"):
        method = getattr(adapter, name, None)
        if method is not None and getattr(method, "__func__", method) is not getattr(
            BackendAdapter, name
        ):
            return True
    return False


def legacy_read(
    adapter: Any, connection: Any, query: str, output_type: str, *, print_queries: bool
) -> Any:
    from .read_sql import (  # noqa: PLC0415 -- read dispatch compatibility seam.
        _maybe_print_query,
        _read_dbapi_columns,
        _read_dbapi_query,
    )

    if output_type == "dict":
        return adapter.read_columns(
            connection,
            query,
            print_queries=print_queries,
            print_query=_maybe_print_query,
            read_dbapi_columns=_read_dbapi_columns,
        )
    return adapter.read_dataframe(
        connection,
        query,
        print_queries=print_queries,
        print_query=_maybe_print_query,
        read_dbapi_query=_read_dbapi_query,
    )
