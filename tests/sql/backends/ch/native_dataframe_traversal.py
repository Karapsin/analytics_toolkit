"""Native insert_df skips only a demonstrably redundant pandas row traversal."""

from __future__ import annotations

from itertools import islice
from types import GeneratorType

import pandas as pd
import pytest
from analytics_toolkit.sql.backends.ch.native_client import (
    NativeClickHouseClient,
    _requires_dataframe_iteration_check,
)


class BlockDriver:
    def __init__(self):
        self.calls = 0
        self.count = 0
        self.maximum_block = 0
        self.statements = []

    def execute(self, query, rows, **settings):
        self.calls += 1
        self.statements.append((query, settings))
        assert isinstance(rows, GeneratorType)
        while block := list(islice(rows, 137)):
            self.count += len(block)
            self.maximum_block = max(self.maximum_block, len(block))
        return self.count


@pytest.mark.parametrize(("dtype", "passes"), [("int64", 1), ("object", 1), ("Int64", 2)])
def test_dataframe_insert_keeps_bounded_blocks_without_redundant_plain_traversal(
    monkeypatch, dtype, passes
):
    frame = pd.DataFrame({"id": pd.Series(range(1001), dtype=dtype)})
    original = pd.DataFrame.itertuples
    traversals = []

    def observe(self, *args, **kwargs):
        traversals.append(self)
        return original(self, *args, **kwargs)

    monkeypatch.setattr(pd.DataFrame, "itertuples", observe)
    raw = BlockDriver()
    client = NativeClickHouseClient(raw)
    assert client.insert_df("db.target", frame, ["id"], settings={"max_threads": 2}) == 1001
    assert len(traversals) == passes
    assert all(item is frame for item in traversals)
    assert raw.calls == 1
    assert raw.maximum_block == 137
    assert raw.statements == [
        ("INSERT INTO `db`.`target` (`id`) VALUES", {"settings": {"max_threads": 2}})
    ]
    assert frame["id"].tolist() == list(range(1001))


@pytest.mark.parametrize("source", ["subclass", "instance", "extension"])
def test_late_custom_dataframe_iteration_failure_precedes_submission(monkeypatch, source):
    def late_rows(*_args, **_kwargs):
        yield (1,)
        yield (2,)
        message = "late dataframe iteration error"
        raise ValueError(message)

    if source == "subclass":

        class CustomFrame(pd.DataFrame):
            def itertuples(self, *args, **kwargs):
                return late_rows()

        frame = CustomFrame({"id": [1, 2, 3]})
    elif source == "instance":
        frame = pd.DataFrame({"id": [1, 2, 3]})
        monkeypatch.setattr(frame, "itertuples", late_rows)
    else:
        frame = pd.DataFrame({"id": pd.array([1, 2, 3], dtype="Int64")})

        def late_values(_self):
            yield 1
            yield 2
            message = "late dataframe iteration error"
            raise ValueError(message)

        monkeypatch.setattr(type(frame["id"].array), "__iter__", late_values)
    raw = BlockDriver()
    with pytest.raises(ValueError, match="late dataframe iteration error"):
        NativeClickHouseClient(raw).insert_df("db.target", frame, ["id"])
    assert raw.calls == 0


def test_dataframe_retry_uses_a_fresh_generator_and_keeps_empty_frames():
    frame = pd.DataFrame({"id": [1, 2, 3]})
    raw = BlockDriver()
    client = NativeClickHouseClient(raw)
    assert client.insert_df("db.target", frame, ["id"]) == 3
    assert client.insert_df("db.target", frame, ["id"]) == 6
    assert client.insert_df("db.target", frame.iloc[:0], ["id"]) == 6
    assert raw.calls == 3


def test_unknown_dataframe_storage_preserves_legacy_preflight():
    frame = pd.DataFrame({"id": [1]})
    assert _requires_dataframe_iteration_check(frame) is False
    saved = frame._mgr
    try:
        object.__setattr__(frame, "_mgr", object())
        assert _requires_dataframe_iteration_check(frame) is True
    finally:
        object.__setattr__(frame, "_mgr", saved)
