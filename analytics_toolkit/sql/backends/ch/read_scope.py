"""Explicit unbounded-scope metadata reads, independent of user preview limits."""

from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Iterator

_UNLIMITED_READ: ContextVar[bool] = ContextVar("atk_ch_unlimited_read", default=False)


@contextmanager
def unlimited_read_scope() -> Iterator[None]:
    token = _UNLIMITED_READ.set(True)
    try:
        yield
    finally:
        _UNLIMITED_READ.reset(token)


def unlimited_read_requested() -> bool:
    return _UNLIMITED_READ.get()
