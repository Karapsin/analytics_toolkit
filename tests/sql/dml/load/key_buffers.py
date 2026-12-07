"""Key preflight retains one owned view and the original global duplicate checks."""

from __future__ import annotations

import numpy as np
import pandas as pd
import pytest
from analytics_toolkit.sql.backends.key_frames import converted_key_column, owned_key_frame
from analytics_toolkit.sql.backends.native_values import dataframe_key_validation_frames
from analytics_toolkit.sql.dml.load.key_validation import validate_source_keys
from analytics_toolkit.sql.dml.load.load_df import _validate_dataframe_key_uniqueness


def test_key_column_converts_each_cell_once_with_a_late_first_change():
    values = [{"key": index} for index in range(5)]
    source = pd.Series(values, dtype=object)
    seen = []
    changed_from = 3

    def convert(value):
        seen.append(value)
        return (value["key"],) if value["key"] >= changed_from else value

    result = converted_key_column(source, convert)

    assert len(seen) == len(values)
    assert all(actual is expected for actual, expected in zip(seen, values))
    assert all(result.iloc[index] is values[index] for index in range(changed_from))
    assert result.iloc[changed_from:].tolist() == [(3,), (4,)]
    assert not np.shares_memory(result.to_numpy(), source.to_numpy())
    result.iloc[0] = "independent"
    assert source.iloc[0] is values[0]


def test_final_key_frame_reuses_only_the_independent_prepared_column_buffers():
    source = pd.DataFrame({"left": ["a", "b"], "right": ["c", "d"]}, dtype=object)
    prepared = {}

    def own(name, values):
        prepared[name] = values.copy(deep=True)
        return prepared[name]

    result = owned_key_frame(source, ["right", "left"], own)

    assert list(result) == ["right", "left"]
    for name in result:
        assert np.shares_memory(result[name].to_numpy(), prepared[name].to_numpy())
        assert not np.shares_memory(result[name].to_numpy(), source[name].to_numpy())


@pytest.mark.parametrize("values", [[], [1, pd.NA]])
def test_unchanged_key_column_preserves_nullable_dtype_and_remains_independent(values):
    source = pd.Series(values, dtype="Int64")
    result = converted_key_column(source, lambda value: value)
    pd.testing.assert_series_equal(result, source)
    assert result is not source
    if len(result):
        result.iloc[0] = 9
        assert source.iloc[0] == 1


@pytest.mark.parametrize(
    ("backend", "native", "keys"),
    [("gp", "INET", ["192.0.2.1", "192.0.2.1/32"]), ("trino", "BIGINT", ["1", "01"])],
)
def test_native_key_views_keep_global_equality_dtype_order_and_independent_buffers(
    monkeypatch, backend, native, keys
):
    index = pd.Index(["first", "last"], name="row")
    frame = pd.DataFrame(
        {
            "key": pd.Series(keys, index=index, dtype="string"),
            "group": pd.Series(["a", "a"], index=index, dtype="string"),
            "unrelated": [10, 20],
        },
        index=index,
    )
    frame.columns.name = "source_names"

    def reject_frame_copy(*_args, **_kwargs):
        pytest.fail("Key views must build their final columns without copying an input frame")

    monkeypatch.setattr(pd.DataFrame, "copy", reject_frame_copy)
    schema = {"key": native, "group": "VARCHAR"}
    (view,) = dataframe_key_validation_frames(
        frame, ["group", "key"], (schema, dict(schema)), backend
    )

    assert list(view.columns) == ["group", "key"]
    assert view["group"].dtype == frame["group"].dtype
    assert view["key"].dtype == object
    pd.testing.assert_index_equal(view.index, frame.index)
    assert view.columns.name == frame.columns.name
    with pytest.raises(ValueError, match="Duplicate key"):
        _validate_dataframe_key_uniqueness(view, ["group", "key"])
    view.loc["first", "group"] = "changed"
    view.index.name = "owned_row"
    view.columns.name = "owned_names"
    assert frame["group"].tolist() == ["a", "a"]
    assert frame.index.name == "row"
    assert frame.columns.name == "source_names"


def test_raw_key_preflight_keeps_late_duplicates_in_one_global_validation(monkeypatch):
    frame = pd.DataFrame({"key": ["first", *(str(value) for value in range(100)), "first"]})
    calls = []

    def validate(keys, names):
        calls.append((len(keys), names))
        _validate_dataframe_key_uniqueness(keys, names)

    def reject_frame_copy(*_args, **_kwargs):
        pytest.fail("Raw key identities must not copy a full dataframe")

    monkeypatch.setattr(pd.DataFrame, "copy", reject_frame_copy)
    with pytest.raises(ValueError, match="Duplicate key"):
        validate_source_keys(frame, ["key"], "gp", validate)
    assert calls == [(102, ["key"])]
    assert frame.iloc[0, 0] == frame.iloc[-1, 0] == "first"


def test_empty_raw_key_view_retains_object_columns_and_row_index():
    frame = pd.DataFrame({"key": pd.Series([], dtype="Int64")})
    frame.index.name = "row"
    captured = []
    validate_source_keys(frame, ["key"], "trino", lambda keys, _names: captured.append(keys))
    assert len(captured) == 1
    assert captured[0]["key"].dtype == object
    pd.testing.assert_index_equal(captured[0].index, frame.index)
