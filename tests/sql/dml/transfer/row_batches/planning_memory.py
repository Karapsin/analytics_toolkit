"""Keyed planning builds slices as it visits the Cartesian product."""

from __future__ import annotations

from itertools import product

import pytest
from analytics_toolkit.sql.dml.transfer.flow import keys


def test_keyed_slice_construction_consumes_one_product_tuple_at_a_time(monkeypatch):
    events = []
    build = keys.build_transfer_slice

    def visit(*dimensions):
        for index, value in enumerate(product(*dimensions)):
            events.append(("visit", index))
            yield value

    def construct(**kwargs):
        events.append(("build", kwargs["index"]))
        return build(**kwargs)

    monkeypatch.setattr(keys, "product", visit)
    monkeypatch.setattr(keys, "build_transfer_slice", construct)
    _names, _expressions, values, slices, concurrency = keys.normalize_transfer_slices(
        source_sql="select id from events where {a} and {b}",
        transfer_keys=["a", "b"],
        transfer_key_values={"a": [1, 2], "b": ["x", "y"]},
        concurrency=2,
    )

    assert events == [(kind, index) for index in range(4) for kind in ("visit", "build")]
    assert isinstance(slices, list)
    assert [item.values for item in slices] == [(1, "x"), (1, "y"), (2, "x"), (2, "y")]
    assert values == {"a": [1, 2], "b": ["x", "y"]}
    assert concurrency == 2


@pytest.mark.parametrize("duplicates", ["a", "b"])
def test_duplicate_dimension_is_rejected_before_constructing_any_slice(monkeypatch, duplicates):
    def unexpected(**kwargs):
        pytest.fail(f"Constructed a slice before duplicate validation: {kwargs}")

    monkeypatch.setattr(keys, "build_transfer_slice", unexpected)
    values = {"a": [1, 2], "b": [3, 4]}
    values[duplicates] = [1, 1]
    with pytest.raises(ValueError, match="duplicate key tuples"):
        keys.normalize_transfer_slices(
            source_sql="select id from events where {a} and {b}",
            transfer_keys=["a", "b"],
            transfer_key_values=values,
            concurrency=1,
        )
