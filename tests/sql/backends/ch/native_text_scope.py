"""Metadata admission follows paired nested text destinations."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from analytics_toolkit.sql.backends.ch.native_dynamic_metadata import pending_dynamic_columns
from analytics_toolkit.sql.backends.ch.native_json_metadata import (
    pending_json_columns,
    require_stable_json_carriers,
)
from analytics_toolkit.sql.backends.ch.native_text_scope import (
    text_conversion_paths,
    text_source_context,
)
from analytics_toolkit.sql.backends.native_text_context import resolved_native_text_context
from analytics_toolkit.sql.connection.errors import InvalidSqlInputError


@pytest.mark.parametrize(
    ("source", "target", "expected_json", "expected_dynamic"),
    [
        ("JSON", "String", True, False),
        ("Array(JSON)", "String", True, False),
        ("Array(JSON)", "Array(String)", True, False),
        ("Nullable(Tuple(JSON))", "Nullable(Tuple(String))", True, False),
        ("Map(String, Tuple(value JSON))", "Map(String, Tuple(value String))", True, False),
        ("Tuple(JSON, Int64)", "Tuple(String, Int64)", True, False),
        ("Array(Dynamic)", "Array(String)", False, True),
        ("Map(String, Dynamic)", "Map(String, String)", False, True),
        ("Array(JSON)", "Array(JSON)", False, False),
        ("Array(JSON)", "Map(String, String)", False, False),
        ("Tuple(JSON)", "Tuple(String, String)", False, False),
        ("Int64", "String", False, False),
    ],
)
def test_metadata_scope_follows_corresponding_text_children(
    source, target, expected_json, expected_dynamic
):
    adapter = SimpleNamespace(backend="ch")
    sources, targets = {"payload": source}, {"payload": target}
    context = {"driver": "http"}
    assert pending_json_columns(adapter, sources, targets, context) == (
        {"payload"} if expected_json else set()
    )
    assert pending_dynamic_columns(adapter, sources, targets, context) == (
        {"payload"} if expected_dynamic else set()
    )


def test_metadata_scope_does_not_probe_unrelated_backends_or_native_dynamic():
    sources, targets = {"payload": "Array(Dynamic)"}, {"payload": "Array(String)"}
    assert pending_dynamic_columns(SimpleNamespace(backend="gp"), sources, targets, None) == set()
    assert pending_json_columns(SimpleNamespace(backend="gp"), sources, targets, None) == set()
    assert (
        pending_dynamic_columns(
            SimpleNamespace(backend="ch"), sources, targets, {"driver": "native"}
        )
        == set()
    )


def test_rich_json_policy_only_applies_to_corresponding_text_values():
    paths = text_conversion_paths("Tuple(a JSON, b JSON)", "Tuple(a String, b JSON)", ("payload",))
    assert paths == (("payload", "tuple", 1),)
    context = resolved_native_text_context(
        {
            "native_text_context": {"driver": "http"},
            "native_text_scopes": paths,
            "native_json_paths": {
                ("payload", "tuple", 1): {"value": ("Int64",)},
                ("payload", "tuple", 2): {"value": ("Date",)},
            },
        }
    )
    assert context is not None
    require_stable_json_carriers(context)
    context["text_conversion_paths"] = (("payload",),)
    with pytest.raises(InvalidSqlInputError, match="explicit SQL conversion"):
        require_stable_json_carriers(context)


@pytest.mark.parametrize(
    ("source", "target", "expected"),
    [
        ("Array(JSON)", "Array(String)", (("payload", "array"),)),
        (
            "Map(String, JSON)",
            "Map(String, String)",
            (("payload", "mapkey"), ("payload", "mapvalue")),
        ),
        ("Tuple(JSON)", "Tuple(String, String)", ()),
        ("Array(JSON)", "Map(String, String)", ()),
        ("Array(JSON)", "Array(JSON)", ()),
    ],
)
def test_text_metadata_paths_follow_source_container_tokens(source, target, expected):
    assert text_conversion_paths(source, target, ("payload",)) == expected


def test_named_dictionary_text_paths_follow_selected_original_field_indices():
    source, target = "Tuple(a Int64, b JSON)", "Tuple(b String, a String)"
    assert text_conversion_paths(source, target, ("payload",), {"driver": "http"}) == (
        ("payload", "tuple", 2),
        ("payload", "tuple", 1),
    )
    context = {
        "driver": "http",
        "source_columns": {"payload": {"named_tuples_as_map": False}},
    }
    selected = text_source_context("payload", context)
    assert text_conversion_paths(source, target, ("payload",), selected) == (
        ("payload", "tuple", 1),
        ("payload", "tuple", 2),
    )
    assert text_source_context("other", context) is context
    assert "named_tuples_as_map" not in context


def test_named_dictionary_metadata_scope_preserves_missing_field_rejection():
    with pytest.raises(InvalidSqlInputError, match="Row fields must match"):
        text_conversion_paths(
            "Tuple(a Int64, b JSON)",
            "Tuple(c String, a String)",
            ("payload",),
            {"driver": "http"},
        )
