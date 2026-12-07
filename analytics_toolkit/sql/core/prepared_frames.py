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
    owned: bool = False
    conversions: dict[tuple[Any, ...], tuple[Any, dict[str, Any]]] = field(default_factory=dict)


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
    return bool(
        record is not None
        and record.frame() is frame
        and any(
            existing == key
            or (key[1] and existing[0] == key[0] and set(key[1]).issubset(existing[1]))
            for existing in record.payloads
        )
    )


def remember_owned_frame(frame: pd.DataFrame) -> None:
    record = _record(frame)
    if record is not None:
        record.owned = True


def frame_is_owned(frame: pd.DataFrame) -> bool:
    record = _record(frame)
    return record is not None and record.owned


def converted_column(frame: pd.DataFrame, key: tuple[Any, ...]) -> Any:
    record = _record(frame)
    return record.conversions.get(key) if record is not None and record.owned else None


def remember_converted_column(
    frame: pd.DataFrame, key: tuple[Any, ...], values: Any, metadata: dict[str, Any]
) -> None:
    record = _record(frame)
    if record is not None and record.owned:
        record.conversions[key] = (values, metadata)


def remember_prepared_payload(frame: pd.DataFrame, key: PayloadKey) -> None:
    record = _record(frame)
    if record is not None:
        record.payloads.add(key)


def inherit_prepared_payload(
    source: pd.DataFrame, target: pd.DataFrame, *, projection: bool = False
) -> None:
    """Transfer proof only for exact private snapshots or read-only projections."""
    frames = _frames.get()
    record = frames.get(id(source)) if frames is not None else None
    if record is not None and record.frame() is source:
        names = {str(name) for name in target.columns}
        for key in record.payloads:
            remember_prepared_payload(
                target, (key[0], tuple(item for item in key[1] if item[0] in names))
            )
        target_record = _record(target)
        if target_record is not None:
            target_record.owned |= record.owned
            if projection:
                target_record.conversions = record.conversions
            else:
                target_record.conversions.update(
                    (key, value) for key, value in record.conversions.items() if key[0] in names
                )
