"""Operation-local provenance for privately prepared dataframe payloads."""

from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Tuple
from weakref import ReferenceType, ref

if TYPE_CHECKING:
    from collections.abc import Iterator

    import pandas as pd

PayloadKey = Tuple[str, Tuple[Tuple[str, str], ...]]


@dataclass
class _PreparedFrame:
    frame: ReferenceType[Any]
    payloads: set[PayloadKey] = field(default_factory=set)


_frames: ContextVar[dict[int, _PreparedFrame] | None] = ContextVar(
    "sql_prepared_frames", default=None
)


@contextmanager
def prepared_frame_scope() -> Iterator[None]:
    """Keep provenance private to one public operation and release it on exit."""
    token = _frames.set({})
    try:
        yield
    finally:
        _frames.reset(token)


def _record(frame: pd.DataFrame) -> _PreparedFrame | None:
    frames = _frames.get()
    if frames is None:
        return None
    identity = id(frame)
    record = frames.get(identity)
    if record is not None and record.frame() is frame:
        return record

    def discard(weak: ReferenceType[Any]) -> None:
        current = frames.get(identity)
        if current is not None and current.frame is weak:
            frames.pop(identity, None)

    record = _PreparedFrame(ref(frame, discard))
    frames[identity] = record
    return record


def payload_is_prepared(frame: pd.DataFrame, key: PayloadKey) -> bool:
    frames = _frames.get()
    record = frames.get(id(frame)) if frames is not None else None
    return bool(record is not None and record.frame() is frame and key in record.payloads)


def remember_prepared_payload(frame: pd.DataFrame, key: PayloadKey) -> None:
    record = _record(frame)
    if record is not None:
        record.payloads.add(key)


def inherit_prepared_payload(source: pd.DataFrame, target: pd.DataFrame) -> None:
    """Only exact private snapshot producers may transfer preparation proof."""
    frames = _frames.get()
    record = frames.get(id(source)) if frames is not None else None
    if record is not None and record.frame() is source:
        for key in record.payloads:
            remember_prepared_payload(target, key)
