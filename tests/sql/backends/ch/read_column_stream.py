"""Bounded public read transport retains headers, values and cleanup ownership."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest
from analytics_toolkit.sql.backends.ch.http_codec import ExactHTTPClient
from analytics_toolkit.sql.backends.ch.native_client import NativeClickHouseClient
from analytics_toolkit.sql.backends.read_stream import READ_PAGE_SIZE
from analytics_toolkit.sql.execution.cancellation import (
    AsyncSqlCancelled,
    SqlCancellationScope,
    activate_cancellation_scope,
)

from tests.sql.backends.ch._support.float_values import assert_native_float_values, float_client


class HTTPBlocks:
    def __init__(self, names: tuple[str, ...], blocks: Any) -> None:
        self.source = SimpleNamespace(column_names=names)
        self.blocks = blocks
        self.exits: list[Any] = []

    def __enter__(self) -> Any:
        return iter(self.blocks)

    def __exit__(self, _kind: object, error: object, _traceback: object) -> None:
        self.exits.append(error)


class HTTPClient:
    def __init__(self, blocks: HTTPBlocks) -> None:
        self.blocks = blocks
        self.calls: list[Any] = []
        self.query_limit = 7

    def query_column_block_stream(self, sql: str, **kwargs: Any) -> HTTPBlocks:
        self.calls.append((sql, kwargs))
        return self.blocks


class NativeClient:
    def __init__(self, rows: Any, *, fail_disconnect: bool = False) -> None:
        self.rows = rows
        self.calls: list[Any] = []
        self.disconnects = 0
        self.fail_disconnect = fail_disconnect

    def execute_iter(self, sql: str, **kwargs: Any) -> Any:
        self.calls.append((sql, kwargs))
        return iter(self.rows)

    def disconnect_connection(self) -> None:
        self.disconnects += 1
        if self.fail_disconnect:
            message = "disconnect failed"
            raise RuntimeError(message)


def _read_pages(client: Any):
    with client.query_column_stream("SELECT value") as stream:
        return list(stream)


@pytest.mark.parametrize("empty", [False, True])
def test_http_public_stream_keeps_header_and_splits_sdk_blocks(empty: bool) -> None:
    values = [] if empty else list(range(READ_PAGE_SIZE + 1))
    blocks = HTTPBlocks(("value",), [(values,), ()])
    raw = HTTPClient(blocks)
    client = ExactHTTPClient(raw)

    with client.query_column_stream("SELECT value", settings={"max_threads": 2}) as stream:
        header = next(stream)
        assert header.column_names == ("value",)
        assert header.columns == ([],)
        assert header.row_count == 0
        pages = list(stream)

    assert [page.row_count for page in pages] == ([] if empty else [READ_PAGE_SIZE, 1])
    assert [value for page in pages for value in page.columns[0]] == values
    assert raw.calls == [("SELECT value", {"settings": {"max_threads": 2}})]
    assert raw.query_limit == 7
    assert blocks.exits == [None]


def test_http_public_stream_closes_its_response_on_failure() -> None:
    error = RuntimeError("wire broke")

    def failing_blocks():
        yield ([1],)
        raise error

    blocks = HTTPBlocks(("value",), failing_blocks())
    with pytest.raises(RuntimeError, match="wire broke") as observed:
        _read_pages(ExactHTTPClient(HTTPClient(blocks)))
    assert observed.value is error
    assert blocks.exits == [error]


@pytest.mark.parametrize("fails_read", [False, True])
def test_http_cleanup_failure_preserves_established_result_or_read_error(fails_read: bool) -> None:
    error = ValueError("read failed")

    def response():
        yield ([1],)
        if fails_read:
            raise error

    class FailingCleanup(HTTPBlocks):
        def __exit__(self, kind: object, failure: object, traceback: object) -> None:
            super().__exit__(kind, failure, traceback)
            message = "close failed"
            raise RuntimeError(message)

    blocks = FailingCleanup(("value",), response())
    client = ExactHTTPClient(HTTPClient(blocks))
    if fails_read:
        with pytest.raises(ValueError, match="read failed") as observed:
            _read_pages(client)
        assert observed.value is error
        assert blocks.exits == [error]
    else:
        with client.query_column_stream("SELECT value") as stream:
            pages = list(stream)
        assert [item for page in pages for item in page.columns[0]] == [1]
        assert blocks.exits == [None]


def _cancel_next_page(
    client: Any, scope: SqlCancellationScope, *, first_page: bool = False
) -> None:
    with client.query_column_stream("SELECT value") as stream:
        assert next(stream).row_count == 0
        if first_page:
            assert next(stream).row_count == READ_PAGE_SIZE
        scope.request_cancel()
        next(stream)


def test_http_cancellation_between_slices_does_not_publish_another_page() -> None:
    scope = SqlCancellationScope()
    blocks = HTTPBlocks(("value",), [(list(range(READ_PAGE_SIZE + 1)),)])
    client = ExactHTTPClient(HTTPClient(blocks))
    with activate_cancellation_scope(scope), pytest.raises(AsyncSqlCancelled):
        _cancel_next_page(client, scope, first_page=True)
    assert len(blocks.exits) == 1
    assert isinstance(blocks.exits[0], AsyncSqlCancelled)


@pytest.mark.parametrize("empty", [False, True])
def test_native_public_stream_queries_once_and_keeps_empty_metadata(empty: bool) -> None:
    values = [] if empty else list(range(READ_PAGE_SIZE + 1))
    raw = NativeClient([[("value", "Int64")], *((value,) for value in values)])
    client = NativeClickHouseClient(raw)

    with client.query_column_stream("SELECT value", settings={"max_threads": 2}) as stream:
        header = next(stream)
        assert header.column_names == ("value",)
        assert header.row_count == 0
        pages = list(stream)

    assert [page.row_count for page in pages] == ([] if empty else [READ_PAGE_SIZE, 1])
    assert [value for page in pages for value in page.columns[0]] == values
    assert raw.calls == [
        (
            "SELECT value",
            {"with_column_types": True, "chunk_size": 1, "settings": {"max_threads": 2}},
        )
    ]
    assert raw.disconnects == 0


@pytest.mark.parametrize("header", [None, "missing metadata", [("value",)]])
def test_native_public_stream_rejects_malformed_metadata_and_disconnects(header: Any) -> None:
    raw = NativeClient([] if header is None else [header])
    with pytest.raises(ValueError, match="column metadata"):
        _read_pages(NativeClickHouseClient(raw))
    assert raw.disconnects == 1


@pytest.mark.parametrize("row", ["not a row", (), (1, 2)])
def test_native_public_stream_rejects_invalid_rows_and_disconnects(row: Any) -> None:
    raw = NativeClient([[("value", "Int64")], row])
    with pytest.raises(TypeError, match="invalid row"):
        _read_pages(NativeClickHouseClient(raw))
    assert raw.disconnects == 1


def test_native_public_stream_disconnects_on_early_exit() -> None:
    raw = NativeClient([[("value", "Int64")], (1,), (2,)])
    with NativeClickHouseClient(raw).query_column_stream("SELECT value") as stream:
        assert next(stream).row_count == 0
    assert raw.disconnects == 1


def test_native_cleanup_failure_preserves_transport_error() -> None:
    error = RuntimeError("wire broke")

    def failing_rows():
        yield [("value", "Int64")]
        raise error

    raw = NativeClient(failing_rows(), fail_disconnect=True)
    with pytest.raises(RuntimeError, match="wire broke") as observed:
        _read_pages(NativeClickHouseClient(raw))
    assert observed.value is error
    assert raw.disconnects == 1


def test_native_query_start_failure_disconnects_without_hiding_error() -> None:
    error = ValueError("query could not start")

    class StartFailure(NativeClient):
        def execute_iter(self, sql: str, **kwargs: Any) -> Any:
            self.calls.append((sql, kwargs))
            raise error

    raw = StartFailure([], fail_disconnect=True)
    with pytest.raises(ValueError, match="could not start") as observed:
        _read_pages(NativeClickHouseClient(raw))
    assert observed.value is error
    assert raw.disconnects == 1


@pytest.mark.parametrize("transport", ["http", "native"])
def test_public_column_stream_cancellation_closes_owned_transport(transport: str) -> None:
    scope = SqlCancellationScope()
    blocks = HTTPBlocks(("value",), [([1],)])
    raw = NativeClient([[("value", "Int64")], (1,)])
    client = (
        ExactHTTPClient(HTTPClient(blocks)) if transport == "http" else NativeClickHouseClient(raw)
    )
    with activate_cancellation_scope(scope), pytest.raises(AsyncSqlCancelled):
        _cancel_next_page(client, scope)
    if transport == "http":
        assert len(blocks.exits) == 1
        assert isinstance(blocks.exits[0], AsyncSqlCancelled)
    else:
        assert raw.disconnects == 1


@pytest.mark.parametrize("transport", ["http", "native"])
@pytest.mark.parametrize("nested", [False, True])
def test_public_column_stream_keeps_real_binary_float_semantics(
    transport: str, nested: bool
) -> None:
    client, state, _spec = float_client(transport, nested=nested)
    with client.query_column_stream("SELECT id") as stream:
        pages = list(stream)
    values = [value for page in pages for value in page.columns[0]]
    assert_native_float_values(values[0] if nested else values)
    assert state.query_count == 1
