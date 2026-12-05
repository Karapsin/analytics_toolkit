"""Mixed native loads reuse private conversions and preserve callback isolation."""

from __future__ import annotations

from contextlib import nullcontext
from decimal import Decimal
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest
from analytics_toolkit.sql.dml.load import native_assignment, type_validation
from psycopg2.extensions import AsIs

_HAS_COPY_ON_WRITE = hasattr(pd.options.mode, "copy_on_write")
_COPY_MODES = [False, True] if _HAS_COPY_ON_WRITE else [False]


def copy_mode(enabled):
    # Older supported pandas releases have only the ordinary copy behavior.
    return pd.option_context("mode.copy_on_write", enabled) if _HAS_COPY_ON_WRITE else nullcontext()


@pytest.mark.parametrize("copy_on_write", _COPY_MODES)
def test_private_mixed_conversion_reuses_buffers_without_mutating_caller(
    monkeypatch, copy_on_write
):
    index = pd.Index([9, 2], name="selected_row")
    opaque = AsIs("'10.0.0.0/24'::cidr")
    frame = pd.DataFrame(
        {
            "network": [opaque, None],
            "amount": [123.0, 456.0],
            "id": pd.Series([2**53 + 1, 2], index=index, dtype=object),
        },
        index=index,
    )
    frame.columns.name = "selected_columns"
    buffers = []

    def allocate(*args, **kwargs):
        values = np.empty(*args, **kwargs)
        buffers.append(values)
        return values

    monkeypatch.setattr(type_validation, "np", SimpleNamespace(empty=allocate))
    with copy_mode(copy_on_write):
        converted, metadata = native_assignment.convert_local_dataframe(
            frame, {"network": "CIDR", "amount": "NUMERIC(5, 0)", "id": "BIGINT"}, "gp"
        )
        assert len(buffers) == 2
        assert all(
            np.shares_memory(converted[name].to_numpy(copy=False), values)
            for name, values in zip(("amount", "id"), buffers)
        )
        assert converted.index.equals(index)
        assert converted.columns.equals(frame.columns)
        assert converted.columns.name == "selected_columns"
        assert converted.iloc[0, 0] is opaque
        assert converted["amount"].tolist() == [Decimal(123), Decimal(456)]
        assert converted["id"].tolist() == [2**53 + 1, 2]
        assert [item["column"] for item in metadata] == ["amount", "id"]
        frame.loc[9, "id"] = 100
        frame.loc[9, "amount"] = 999.0
        assert converted.loc[9, "id"] == 2**53 + 1
        assert converted.loc[9, "amount"] == Decimal(123)
        converted.loc[2, "id"] = 200
        assert frame.loc[2, "id"] == 2


@pytest.mark.parametrize("copy_on_write", _COPY_MODES)
def test_injected_mixed_converter_retains_existing_alias_isolation(copy_on_write):
    index = pd.Index([9], name="selected_row")
    opaque = AsIs("'10.0.0.0/24'::cidr")
    frame = pd.DataFrame({"network": [opaque], "id": [1]}, index=index)
    retained = pd.DataFrame({"id": pd.Series([9], index=index, dtype=object)}, index=index)
    metadata = [{"column": "id"}]
    calls = []

    def converter(values, schema, backend, *, destination_timezone):
        calls.append((values.columns.tolist(), schema, backend, destination_timezone))
        return retained, metadata

    with copy_mode(copy_on_write):
        converted, actual_metadata = native_assignment.convert_local_dataframe(
            frame, {"network": "CIDR", "id": "BIGINT"}, "gp", converter=converter
        )
        assert calls == [(["id"], {"id": "BIGINT"}, "gp", None)]
        assert actual_metadata is metadata
        assert converted.iloc[0, 0] is opaque
        retained.loc[9, "id"] = 7
        assert converted.loc[9, "id"] == 9
        assert frame.loc[9, "id"] == 1
