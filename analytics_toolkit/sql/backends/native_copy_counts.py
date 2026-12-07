"""Require trusted, present aggregate counts only inside native conversion proofs."""

from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from decimal import Decimal
from numbers import Integral
from typing import TYPE_CHECKING, Any

from analytics_toolkit.sql.connection.errors import InvalidSqlInputError

if TYPE_CHECKING:
    from collections.abc import Iterator

_PROOF_COUNT: ContextVar[bool] = ContextVar("native_proof_count", default=False)


@contextmanager
def native_proof_count_scope(
    adapter: Any, connection: Any, context: dict[str, Any] | None
) -> Iterator[None]:
    if adapter.backend == "ch":
        from .ch.codec_registry import (  # noqa: PLC0415 -- optional backend metadata or import cycle.
            used_codec_registry_issue,
        )
        from .ch.native_metadata import (  # noqa: PLC0415 -- optional backend metadata or import cycle.
            _driver,
        )

        driver = (context or {}).get("driver") or _driver(connection)
        issue = used_codec_registry_issue(driver, ("UInt64",))
        if issue is not None:
            raise InvalidSqlInputError(issue)
    token = _PROOF_COUNT.set(True)
    try:
        yield
    finally:
        _PROOF_COUNT.reset(token)


def native_proof_counts_active() -> bool:
    return _PROOF_COUNT.get()


def require_native_count(value: Any) -> int:
    integral = not isinstance(value, bool) and isinstance(value, Integral)
    decimal = (
        isinstance(value, Decimal) and value.is_finite() and value == value.to_integral_value()
    )
    if not (integral or decimal):
        message = "Native conversion proof returned a malformed aggregate count."
        raise InvalidSqlInputError(message)
    return int(value)


def require_native_count_row(row: Any) -> int:
    if row is None or not hasattr(row, "__len__") or len(row) != 1:
        message = "Native conversion proof requires exactly one aggregate count."
        raise InvalidSqlInputError(message)
    return require_native_count(row[0])
