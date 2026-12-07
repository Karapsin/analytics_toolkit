"""Retain source statement settings required by the Greenplum Python decoder."""

from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from typing import TYPE_CHECKING, Any

from analytics_toolkit.sql.backends.type_resolution import parse_native_type
from analytics_toolkit.sql.connection.errors import InvalidSqlInputError

from .native_text_encoding import source_carrier_type

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Iterator, Mapping

_source_capture: ContextVar[Callable[[Any], None] | None] = ContextVar(
    "gp_native_source_capture", default=None
)


@contextmanager
def capture_source_session(callback: Callable[[Any], None]) -> Iterator[None]:
    token = _source_capture.set(callback)
    try:
        yield
    finally:
        _source_capture.reset(token)


def capture_before_commit(connection: Any) -> None:
    callback = _source_capture.get()
    if callback is not None:
        callback(connection)


def finish_source_session(
    cache: dict[str, Any], connection: Any, source_types: Iterable[str]
) -> None:
    """Accept selected SQL's committed session effects without changing codec proof."""
    baseline = cache.get("native_text_context")
    policies = baseline.get("gp_types") if isinstance(baseline, dict) else None
    session = capture_native_session(connection, source_types, policies=policies)
    if session and isinstance(baseline, dict):
        cache["native_text_context"] = {**baseline, "gp_session": session}


def capture_native_session(
    connection: Any,
    source_types: Iterable[str],
    *,
    policies: Mapping[str, Mapping[str, Any]] | None = None,
) -> dict[str, str]:
    status = getattr(connection, "get_parameter_status", None)
    if not callable(status):
        return {}
    result = {
        "timezone": status("TimeZone"),
        "server_encoding": status("server_encoding"),
        "client_encoding": status("client_encoding"),
    }
    if any(not isinstance(value, str) or not value for value in result.values()):
        message = "Cannot certify Greenplum source timezone and text encoding settings."
        raise InvalidSqlInputError(message)
    if any(
        value.replace("_", "").upper() == "SQLASCII"
        for value in (result["server_encoding"], result["client_encoding"])
    ):
        text = {"text", "varchar", "character", "char", "name", "json", "jsonb"}
        resolved = (
            (policies or {}).get(native, {}).get("resolved_type", native) for native in source_types
        )
        if any(
            parse_native_type((source_carrier_type(native) or "TEXT").rstrip("[]")).base.name
            in text
            for native in resolved
        ):
            message = (
                "Cannot certify native text copying with SQL_ASCII decoding; "
                "use an explicit source SQL conversion to a supported encoding."
            )
            raise InvalidSqlInputError(message)
    return result
