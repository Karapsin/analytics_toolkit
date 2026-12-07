"""Retain custom conversion results while replaying ordinary scalar rows lazily."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Sequence

import numpy as np

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator


def _repeatable(value: Any) -> bool:
    kind = type(value)
    if value is None or kind in {bool, int, float, str, bytes}:
        return True
    if kind in {list, tuple, np.ndarray}:
        return all(_repeatable(item) for item in (value.flat if kind is np.ndarray else value))
    if kind is dict:
        return all(_repeatable(key) and _repeatable(item) for key, item in value.items())
    if kind.__module__.startswith("analytics_toolkit"):
        if isinstance(value, tuple):
            return all(_repeatable(item) for item in value)
        if kind.__name__ in {"ExactArray", "OrderedMap"}:
            return _repeatable(value.values if kind.__name__ == "ExactArray" else value.pairs)
    # These scalar implementations are supplied by the supported codecs. User
    # subclasses live outside these modules and can carry stateful conversions.
    return kind.__module__.startswith(
        (
            "numpy",
            "pandas._libs",
            "datetime",
            "decimal",
            "uuid",
            "ipaddress",
            "analytics_toolkit.sql.core.exact_values",
            "analytics_toolkit.sql.backends.native_scalars",
        )
    )


def validated_factory(
    source: Callable[[], Iterator[Sequence[Any]]],
    prepare: Callable[[Sequence[Any]], Sequence[Any]],
) -> Callable[[], Iterator[Sequence[Any]]]:
    retained: dict[int, Sequence[Any]] = {}
    for index, row in enumerate(source()):
        normalized = prepare(row)
        if not _repeatable(row):
            retained[index] = normalized

    def replay() -> Iterator[Sequence[Any]]:
        for index, row in enumerate(source()):
            yield retained[index] if index in retained else prepare(row)

    return replay


def validated_sequence(
    source: Sequence[Sequence[Any]], prepare: Callable[[Sequence[Any]], Sequence[Any]]
) -> Sequence[Sequence[Any]]:
    retained: dict[int, Sequence[Any]] = {}
    for index, row in enumerate(source):
        normalized = prepare(row)
        if not _repeatable(row):
            retained[index] = normalized
    # Store stable input positions, rather than comparing cells or invoking
    # arbitrary equality/copy protocols during SDK sampling and slicing.
    return _ValidatedRows(source, prepare, retained, range(len(source)))


class _ValidatedRows(Sequence[Sequence[Any]]):
    def __init__(
        self,
        source: Sequence[Sequence[Any]],
        prepare: Callable[[Sequence[Any]], Sequence[Any]],
        retained: dict[int, Sequence[Any]],
        positions: range,
    ) -> None:
        self.source = source
        self.prepare = prepare
        self.retained = retained
        self.positions = positions

    def __len__(self) -> int:
        return len(self.positions)

    def __iter__(self) -> Iterator[Sequence[Any]]:
        if self.positions.step < 0:
            for index in self.positions:
                yield (
                    self.retained[index]
                    if index in self.retained
                    else self.prepare(self.source[index])
                )
            return
        source = (
            self.source
            if self.positions == range(len(self.source))
            else self.source[self.positions.start : self.positions.stop : self.positions.step]
        )
        for index, row in zip(self.positions, source):
            yield self.retained[index] if index in self.retained else self.prepare(row)

    def __getitem__(self, index: Any) -> Any:
        selected = self.positions[index]
        if isinstance(selected, range):
            return _ValidatedRows(self.source, self.prepare, self.retained, selected)
        return (
            self.retained[selected]
            if selected in self.retained
            else self.prepare(self.source[selected])
        )
