"""Replayable lazy row views for preflighting the actual SDK publication blocks."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Sequence, overload

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

    import pandas as pd


class _FrameRows(Sequence[Sequence[Any]]):
    def __init__(self, frame: Any, names: Sequence[str] | None = None) -> None:
        self.frame = frame
        self.positions = (
            tuple(frame.columns.get_loc(name) for name in names)
            if names is not None
            else tuple(range(len(frame.columns)))
        )

    def __len__(self) -> int:
        return len(self.frame)

    def __getitem__(self, index: Any) -> Any:
        if isinstance(index, slice):
            result = _FrameRows(self.frame.iloc[index])
            result.positions = self.positions
            return result
        # Scalar access avoids mixed-row numeric coercion through iloc[row].
        return tuple(self.frame.iat[index, position] for position in self.positions)  # noqa: PD009

    def __iter__(self) -> Iterator[Sequence[Any]]:
        return self.iter_indices(range(len(self)))

    def iter_indices(self, indices: range) -> Iterator[Sequence[Any]]:
        if indices.step < 0:
            for index in indices:
                yield self[index]
            return
        view = self.frame.iloc[indices.start : indices.stop : indices.step]
        for row in view.itertuples(index=False, name=None):
            yield tuple(row[position] for position in self.positions)


class PreparedRows(Sequence[Sequence[Any]]):
    """Known geometry and random access without retaining normalized input copies."""

    def __init__(
        self,
        source: Sequence[Sequence[Any]],
        prepare: Callable[[Sequence[Any]], Sequence[Any]],
        *,
        indices: range | None = None,
    ) -> None:
        self.source = source
        self.prepare = prepare
        self.indices = range(len(source)) if indices is None else indices

    def __len__(self) -> int:
        return len(self.indices)

    @overload
    def __getitem__(self, index: int) -> Sequence[Any]: ...

    @overload
    def __getitem__(self, index: slice) -> PreparedRows: ...

    def __getitem__(self, index: int | slice) -> Sequence[Any] | PreparedRows:
        selected = self.indices[index]
        if isinstance(selected, range):
            return PreparedRows(self.source, self.prepare, indices=selected)
        return self.prepare(self.source[selected])

    def __iter__(self) -> Iterator[Sequence[Any]]:
        rows = (
            self.source.iter_indices(self.indices)
            if isinstance(self.source, _FrameRows)
            else (self.source[index] for index in self.indices)
        )
        return (self.prepare(row) for row in rows)

    def mapped(self, mapper: Callable[[Sequence[Any]], Sequence[Any]]) -> PreparedRows:
        return PreparedRows(
            self.source, lambda row: mapper(self.prepare(row)), indices=self.indices
        )


def dataframe_rows(frame: Any) -> Sequence[Sequence[Any]]:
    """Expose positional owned-frame rows without tying them to destination header names."""
    return _FrameRows(frame)


def prepared_rows(
    batch: pd.DataFrame | Sequence[Sequence[Any]],
    names: Sequence[str],
    prepare: Callable[[Sequence[Any]], Sequence[Any]],
) -> PreparedRows:
    import pandas as pd  # noqa: PLC0415 -- dataframe input is already owned by the operation.

    from .client_validation import (  # noqa: PLC0415 -- codec initialization.
        ClientWriteValidationError,
    )

    if isinstance(batch, pd.DataFrame):
        if len(batch.columns) != len(names) or set(batch.columns) != set(names):
            message = "ClickHouse encoder dataframe does not match the actual writer schema."
            raise ClientWriteValidationError(message)
        source: Sequence[Sequence[Any]] = _FrameRows(batch, names)
    else:
        if not hasattr(batch, "__len__") or not hasattr(batch, "__getitem__"):
            message = "ClickHouse publication batches require replayable known-size row sequences."
            raise ClientWriteValidationError(message)
        source = batch
    return PreparedRows(source, prepare)


def binary_prepared_rows(
    context: Any, rows: Sequence[Sequence[Any]], types: Sequence[str]
) -> PreparedRows:
    from .native_client import _as_insert_bytes  # noqa: PLC0415 -- publication byte codec.
    from .native_insert_rows import (  # noqa: PLC0415 -- shared input-wide selection.
        string_row_mapper,
    )

    mapper = string_row_mapper(context, rows, types, _as_insert_bytes)
    if isinstance(rows, PreparedRows):
        return rows.mapped(mapper)
    return PreparedRows(rows, mapper)
