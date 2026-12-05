"""JSON replay inventories follow paired nested targets and physical source paths."""

from __future__ import annotations

import pytest
from analytics_toolkit.sql.backends.ch.native_json_replay_scope import (
    replay_json_columns,
    replay_json_paths,
)


@pytest.mark.parametrize(
    ("source", "target", "paths"),
    [
        ("JSON", "JSON", (("payload",),)),
        ("Array(JSON)", "Array(JSON)", (("payload", "array"),)),
        ("Map(String,JSON)", "Map(String,JSON)", (("payload", "mapvalue"),)),
        ("Tuple(Int64,JSON)", "Tuple(Int64,JSON)", (("payload", "tuple", 2),)),
        (
            "Array(Tuple(JSON,Map(String,JSON)))",
            "Array(Tuple(JSON,Map(String,JSON)))",
            (("payload", "array", "tuple", 1), ("payload", "array", "tuple", 2, "mapvalue")),
        ),
        ("Nullable(Tuple(JSON))", "Nullable(Tuple(JSON))", (("payload", "tuple", 1),)),
        ("Array(JSON)", "Array(String)", ()),
        ("Tuple(JSON,Int64)", "Tuple(String,Int64)", ()),
        ("JSON", "String", ()),
        ("String", "JSON", ()),
        ("Map(String,JSON)", "Array(JSON)", ()),
        ("Tuple(JSON)", "Tuple(JSON,JSON)", ()),
    ],
)
def test_json_replay_selects_only_paired_json_targets(source, target, paths):
    assert replay_json_paths(source, target, ("payload",)) == paths


def test_named_dictionary_reorder_keeps_conversion_and_old_admission_paths():
    source, target = "Tuple(a JSON,b Int64)", "Tuple(b JSON,a Int64)"
    # Conversion selects b (source index2) for target JSON, but the old profile
    # also validates a (source index1) positionally against that target.
    assert replay_json_paths(source, target, ("payload",), {"driver": "http"}) == (
        ("payload", "tuple", 1),
    )
    source, target = "Tuple(a JSON,b JSON)", "Tuple(b JSON,a JSON)"
    assert replay_json_paths(source, target, ("payload",), {"driver": "http"}) == (
        ("payload", "tuple", 2),
        ("payload", "tuple", 1),
    )


def test_column_selection_excludes_json_used_only_for_text_or_unpaired_fields():
    sources = {
        "paired": "Map(String,JSON)",
        "text": "Array(JSON)",
        "unpaired": "Tuple(JSON,Int64)",
        "absent": "JSON",
    }
    targets = {
        "paired": "Map(String,JSON)",
        "text": "Array(String)",
        "unpaired": "Tuple(String,Int64)",
    }
    assert replay_json_columns(sources, targets, {"driver": "http"}) == {"paired"}


def test_per_column_tuple_mode_is_selected_before_replay_scope_walk():
    sources = {"payload": "Tuple(a Int64,b JSON)"}
    targets = {"payload": "Tuple(b JSON,a String)"}
    context = {"driver": "http", "source_columns": {"payload": {"named_tuples_as_map": True}}}
    assert replay_json_columns(sources, targets, context) == {"payload"}
    positional = {"driver": "http", "named_tuples_as_map": False}
    assert not replay_json_columns(sources, targets, positional)
