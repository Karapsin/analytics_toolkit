"""Actual HTTP writers accept pandas integer carriers without full-frame copies."""

from __future__ import annotations

import numpy as np
import pandas as pd
import pytest
from analytics_toolkit.sql.backends.ch.http_bigint import PythonIntegerColumn
from analytics_toolkit.sql.backends.ch.http_codec import ExactHTTPClient, exact_http_type
from analytics_toolkit.sql.backends.ch.routing import ChClusterRouting, ClusterRoutingClient
from analytics_toolkit.sql.backends.ch.validation_rows import dataframe_rows
from clickhouse_connect.datatypes.registry import get_from_name
from clickhouse_connect.driver.insert import InsertContext

from tests.sql.backends.ch._support.routed_dataframe_transport import (
    HTTPInsertEndpoint,
    decoded_columns,
    publish_dataframe,
)


@pytest.mark.parametrize("native", ["Int128", "UInt128", "Int256", "UInt256"])
@pytest.mark.parametrize("routed", [False, True])
def test_actual_wide_integer_writer_accepts_nullable_pandas_integer_carriers(native, routed):
    values = [1, None, 3]
    frame = pd.DataFrame({"value": pd.array(values, dtype="Int64")})
    before = frame.copy(deep=True)
    assert isinstance(dataframe_rows(frame)[0][0], np.integer)
    assert dataframe_rows(frame)[1][0] is pd.NA
    endpoint = publish_dataframe({"value": f"Nullable({native})"}, frame, routed=routed)
    assert decoded_columns(endpoint) == [values]
    pd.testing.assert_frame_equal(frame, before)


@pytest.mark.parametrize("native", ["Int128", "UInt128", "Int256", "UInt256"])
@pytest.mark.parametrize("routed", [False, True])
def test_actual_wide_integer_writer_preserves_full_python_integer_domain(native, routed):
    bits = 128 if "128" in native else 256
    unsigned = native.startswith("U")
    upper = 2 ** (bits if unsigned else bits - 1) - 1
    lower = 0 if unsigned else -(2 ** (bits - 1))
    values = [lower, 2**100 + 1, upper]
    frame = pd.DataFrame({"value": pd.Series(values, dtype=object)})
    endpoint = publish_dataframe({"value": native}, frame, routed=routed)
    assert decoded_columns(endpoint) == [values]
    assert frame["value"].tolist() == values


@pytest.mark.parametrize("routed", [False, True])
def test_nested_wide_integer_codec_normalizes_only_its_own_leaf_values(routed):
    values = [[np.int64(7), pd.NA, 2**200]]
    frame = pd.DataFrame({"value": values, "ordinary": ["untouched"]})
    endpoint = publish_dataframe(
        {"value": "Array(Nullable(Int256))", "ordinary": "String"}, frame, routed=routed
    )
    assert decoded_columns(endpoint) == [[[7, None, 2**200]], ["untouched"]]
    assert isinstance(frame.iloc[0, 0][0], np.integer)
    assert frame.iloc[0, 0][1] is pd.NA


@pytest.mark.parametrize("routed", [False, True])
@pytest.mark.parametrize("invalid", [None, pd.NA, 2**255])
def test_wide_integer_encoder_still_rejects_invalid_nonnullable_tail(routed, invalid):
    raw = HTTPInsertEndpoint({"value": "Int256"})
    exact = ExactHTTPClient(raw)
    client = (
        ClusterRoutingClient(exact, routing=ChClusterRouting("core", "rand()"), database="db")
        if routed
        else exact
    )
    frame = pd.DataFrame({"value": pd.Series([np.int64(1), invalid], dtype=object)})
    error = OverflowError if invalid is not None and invalid is not pd.NA else ValueError
    with pytest.raises(error):
        client.insert_df("db.events", frame, column_names=["value"], column_type_names=["Int256"])
    assert raw.payloads == []


def test_integer_column_view_is_lazy_and_does_not_copy_or_convert_other_values():
    reads = []

    class Source:
        def __len__(self):
            return 1_000_000

        def __getitem__(self, index):
            reads.append(index)
            return np.int64(index)

    source = Source()
    view = PythonIntegerColumn(source, nullable=False)
    sliced = view[10:20][::2]
    assert len(view) == 1_000_000
    assert len(sliced) == 5
    assert reads == []
    assert sliced[-1] == 18
    assert reads == [18]
    assert type(sliced[0]) is int
    marker = object()
    wide = 2**200 + 1
    unchanged = PythonIntegerColumn([marker, wide], nullable=False)
    assert unchanged[0] is marker
    assert unchanged[1] is wide


def test_repeated_bigint_codec_cloning_keeps_registry_and_writer_stable():
    original = get_from_name("Int256")
    first = exact_http_type(original)
    second = exact_http_type(first)
    assert not hasattr(original, "_atk_integer_writer")
    context = InsertContext("db.events", ["value"], [second])
    context.start_column("value")
    for datatype in (first, second):
        result = bytearray()
        datatype.write_column([np.int64(7)], result, context)
        assert result == (7).to_bytes(32, "little", signed=True)
    plain = get_from_name("String")
    adapted = exact_http_type(plain)
    assert adapted.write_column_data.__func__ is plain.write_column_data.__func__
