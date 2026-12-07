"""Owned snapshots freeze cells once without copying final column buffers again."""

from __future__ import annotations

from types import SimpleNamespace

import numpy as np
import pandas as pd
from analytics_toolkit.sql.core import owned_frames


def test_owned_snapshot_retains_final_column_buffers_and_isolates_nested_values(monkeypatch):
    nested = [1, {"two": 2}]
    frame = pd.DataFrame({"payload": [nested, None], "id": [3, 4]}, index=["b", "a"])
    buffers = {}
    original = pd.DataFrame

    def construct(columns, **kwargs):
        buffers.update({position: series.to_numpy() for position, series in columns.items()})
        return original(columns, **kwargs)

    monkeypatch.setattr(owned_frames, "pd", SimpleNamespace(Series=pd.Series, DataFrame=construct))
    snapshot = owned_frames.freeze_dataframe_values(frame)
    assert snapshot.index.tolist() == ["b", "a"]
    assert snapshot.columns.tolist() == ["payload", "id"]
    assert all(
        np.shares_memory(snapshot.iloc[:, position].to_numpy(), values)
        for position, values in buffers.items()
    )
    nested[1]["two"] = 99
    assert snapshot.iloc[0, 0] == [1, {"two": 2}]
    frame.iloc[0, 1] = 100
    assert snapshot.iloc[0, 1] == 3


def test_fused_inference_snapshot_converts_each_cell_once_and_preserves_opaque_values():
    frame = pd.DataFrame({"value": ["01", "02"], "opaque": [object(), object()]})
    calls = []

    def convert(value):
        calls.append(value)
        return int(value)

    snapshot = owned_frames._freeze_dataframe_values(
        frame, opaque_columns=("opaque",), conversions=(convert, lambda value: value)
    )
    assert calls == ["01", "02"]
    assert snapshot["value"].tolist() == [1, 2]
    assert frame["value"].tolist() == ["01", "02"]
    assert all(snapshot.iloc[row, 1] is frame.iloc[row, 1] for row in range(len(frame)))
