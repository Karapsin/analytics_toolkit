"""Replayable lazy normalization for native inserts, leaving block sizing to the driver."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Iterator, Sequence


class PreparedNativeRows:
    """A fresh row iterator per pass, retaining only the caller-owned input."""

    def __init__(
        self,
        factory: Callable[[], Iterator[Sequence[Any]]],
        columns: Sequence[str],
        column_types: dict[str, str] | None,
    ) -> None:
        self._factory = factory
        self.columns = tuple(columns)
        self.column_types = tuple((column_types or {}).get(name, "") for name in columns)
        # Validation precedes the original INSERT; replay retains no prepared rows.
        for _ in factory():
            pass

    def __iter__(self) -> Iterator[Sequence[Any]]:
        return self._factory()


def dataframe_rows(batch: Any, column_types: dict[str, str] | None) -> PreparedNativeRows:
    columns = list(batch.columns)
    return prepare_rows(columns, lambda: batch.itertuples(index=False, name=None), column_types)


def prepare_rows(
    columns: Sequence[str],
    factory: Callable[[], Iterator[Sequence[Any]]],
    column_types: dict[str, str] | None,
) -> PreparedNativeRows:
    from .insert import normalize_typed_row  # noqa: PLC0415 -- adapter initialization.

    columns = tuple(columns)
    column_types = dict(column_types) if column_types is not None else None
    return PreparedNativeRows(
        lambda: (
            normalize_typed_row(columns, row, column_types, native_transport=True)
            for row in factory()
        ),
        columns,
        column_types,
    )


def driver_rows(
    client: Any,
    data: Iterable[Sequence[Any]],
    columns: Sequence[str],
    column_types: Sequence[str] | None,
    encode_bytes: Callable[[Any, str], Any],
) -> Iterator[Sequence[Any]]:
    """Prepare one generator, avoiding normalized and binary full-input lists."""
    from .insert import normalize_typed_row  # noqa: PLC0415
    from .string_values import contains_string_type  # noqa: PLC0415

    types = dict(zip(columns, column_types)) if column_types is not None else None
    prepared = isinstance(data, PreparedNativeRows)
    if isinstance(data, PreparedNativeRows) and (
        data.columns != tuple(columns)
        or data.column_types != tuple(column_types or ("" for _ in columns))
    ):
        message = "Prepared native rows do not match the actual writer schema."
        raise ValueError(message)
    already_prepared = prepared or types is None

    def factory() -> Iterator[Sequence[Any]]:
        for row in data:
            yield row if already_prepared else normalize_typed_row(columns, row, types)

    settings = getattr(client, "client_settings", {})
    scans_strings = settings.get("strings_as_bytes", False) and any(
        contains_string_type(native) for native in column_types or ()
    )
    if (scans_strings or not already_prepared) and iter(data) is data:
        message = "Native insert validation requires replayable rows."
        raise TypeError(message)
    if not already_prepared:
        for _ in factory():
            pass
    mapper = string_row_mapper(client, factory(), column_types, encode_bytes)
    if mapper.requires_encoding:
        for row in factory():
            mapper(row)
    return (mapper(row) for row in factory())


class _StringRowMapper:
    def __init__(
        self, mapper: Callable[[Sequence[Any]], Sequence[Any]], *, requires_encoding: bool
    ) -> None:
        self.mapper = mapper
        self.requires_encoding = requires_encoding

    def __call__(self, row: Sequence[Any]) -> Sequence[Any]:
        return self.mapper(row)


def string_row_mapper(
    client: Any,
    rows: Iterable[Sequence[Any]],
    column_types: Sequence[str] | None,
    encode_bytes: Callable[[Any, str], Any],
) -> _StringRowMapper:
    """Choose the shared input-wide String wire mode without retaining rows."""
    from .string_values import (  # noqa: PLC0415 -- native codec initialization.
        contains_string_type,
        iter_string_values,
        map_string_values,
    )

    settings = getattr(client, "client_settings", {})
    string_indexes = {
        index for index, native in enumerate(column_types or ()) if contains_string_type(native)
    }
    convert_binary = (
        bool(string_indexes)
        and settings.get("strings_as_bytes", False)
        and any(
            isinstance(value, (bytes, bytearray, memoryview))
            for row in rows
            for index in string_indexes
            for value in iter_string_values(row[index], (column_types or ())[index])
        )
    )
    encoding = settings.get("strings_encoding", "utf-8")

    def encode(row: Sequence[Any]) -> Sequence[Any]:
        if not convert_binary:
            return row
        return tuple(
            map_string_values(
                value, (column_types or ())[index], lambda item: encode_bytes(item, encoding)
            )
            if index in string_indexes
            else value
            for index, value in enumerate(row)
        )

    return _StringRowMapper(encode, requires_encoding=bool(convert_binary))


def insert_rows_payload(
    connection: Any,
    columns: Sequence[str],
    rows: Sequence[Sequence[Any]],
    column_types: dict[str, str] | None,
) -> Any:
    if getattr(connection, "is_native_transport", False):
        return prepare_rows(columns, lambda: iter(rows), column_types)
    from .prepared_insert import http_rows  # noqa: PLC0415 -- HTTP codec policy.

    return http_rows(columns, rows, column_types)
