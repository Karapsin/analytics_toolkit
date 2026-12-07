"""Healthy-shard relays rename each bounded frame without copying its values."""

from __future__ import annotations

from contextlib import nullcontext
from typing import Any

import numpy as np
import pandas as pd
import pytest
from analytics_toolkit import sql
from analytics_toolkit.sql.backends.ch.outage_client import OutageClient
from analytics_toolkit.sql.backends.ch.routing import _RoutingClickHouse
from analytics_toolkit.sql.execution.backend_options import backend_operation
from sqlglot import parse_one

from tests.sql._support.outage import Client

_HAS_COPY_ON_WRITE = hasattr(pd.options.mode, "copy_on_write")
_COPY_MODES = [False, True] if _HAS_COPY_ON_WRITE else [False]


def _copy_mode(enabled: bool) -> Any:
    return pd.option_context("mode.copy_on_write", enabled) if _HAS_COPY_ON_WRITE else nullcontext()


@pytest.mark.parametrize("copy_on_write", _COPY_MODES)
@pytest.mark.parametrize("driver", ["http", "native"])
def test_relay_renames_axes_and_shares_each_bounded_frame(
    outage: Any, monkeypatch: pytest.MonkeyPatch, copy_on_write: bool, driver: str
) -> None:
    cluster, configure = outage
    configure(driver=driver)
    for host in cluster.hosts:
        cluster.create(
            host,
            "CREATE TABLE db.relay (left UInt64, right UInt64, absent UInt64 DEFAULT 7) "
            "ENGINE=MergeTree ORDER BY tuple()",
        )
    frames = [
        pd.DataFrame({"right": [1, 2], "left": [9, 8]}, index=pd.Index([4, 6], name="source")),
        pd.DataFrame({"right": [3], "left": [7]}, index=pd.Index([10], name="source")),
    ]
    before = [frame.copy(deep=True) for frame in frames]
    client = sql.get_sql_connection("ch")
    monkeypatch.setattr(
        client._client, "query_df_stream", lambda *args, **kwargs: nullcontext(iter(frames))
    )
    forwarded = []
    original = OutageClient.insert_df

    def insert(
        writer: OutageClient, table: str, frame: pd.DataFrame, column_names: Any, **kwargs: Any
    ) -> None:
        source = frames[len(forwarded)]
        assert frame is not source
        assert list(frame.columns) == column_names == ["left", "right"]
        assert frame.index.equals(source.index)
        for position in range(len(source.columns)):
            assert np.shares_memory(
                frame.iloc[:, position].to_numpy(copy=False),
                source.iloc[:, position].to_numpy(copy=False),
            )
        forwarded.append(frame)
        original(writer, table, frame, column_names, **kwargs)

    monkeypatch.setattr(OutageClient, "insert_df", insert)
    statement = parse_one(
        "INSERT INTO db.relay (left, right) SELECT right, left FROM db.events",
        read=_RoutingClickHouse,
    )
    with _copy_mode(copy_on_write), backend_operation() as state:
        client._relay_insert(statement, state)
    assert len(forwarded) == len(frames)
    assert cluster.tables[("h1", "db.relay")].rows == [(1, 9), (2, 8), (3, 7)]
    for actual, expected in zip(frames, before):
        pd.testing.assert_frame_equal(actual, expected)


@pytest.mark.parametrize("copy_on_write", _COPY_MODES)
@pytest.mark.parametrize("driver", ["http", "native"])
def test_relay_failure_keeps_source_frame_reusable_and_closes_delivery(
    outage: Any, monkeypatch: pytest.MonkeyPatch, copy_on_write: bool, driver: str
) -> None:
    _cluster, configure = outage
    configure(driver=driver)
    frame = pd.DataFrame({"source_name": [3, 4]})
    before = frame.copy(deep=True)
    client = sql.get_sql_connection("ch")
    monkeypatch.setattr(
        client._client, "query_df_stream", lambda *args, **kwargs: nullcontext(iter([frame]))
    )
    failure = ConnectionError("delivery interrupted before acceptance")
    deliveries = []
    closed = []
    original_insert = OutageClient.insert_df
    original_close = Client.close

    def insert(writer: OutageClient, *args: Any, **kwargs: Any) -> None:
        deliveries.append(writer)
        if len(deliveries) == 1:
            raise failure
        original_insert(writer, *args, **kwargs)

    def close(writer: Client) -> None:
        closed.append(writer)
        original_close(writer)

    monkeypatch.setattr(OutageClient, "insert_df", insert)
    monkeypatch.setattr(Client, "close", close)
    statement = parse_one(
        "INSERT INTO db.events (id) SELECT id FROM db.events", read=_RoutingClickHouse
    )
    with _copy_mode(copy_on_write):
        with backend_operation() as state, pytest.raises(ConnectionError) as caught:
            client._relay_insert(statement, state)
        assert caught.value is failure
        assert len(deliveries) == 1
        assert deliveries[0].closed
        assert len(closed) == 1
        pd.testing.assert_frame_equal(frame, before)
        with backend_operation() as state:
            client._relay_insert(statement, state)
    assert len(deliveries) == 2
    assert deliveries[0] is not deliveries[1]
    assert deliveries[1].closed
    assert len(closed) == 2
    pd.testing.assert_frame_equal(frame, before)
