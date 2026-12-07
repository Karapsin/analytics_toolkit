"""Decoded JSON replay precedes metadata fits without changing raw routes."""

from __future__ import annotations

import sys
from types import ModuleType, SimpleNamespace

import pytest
from analytics_toolkit.sql.backends import native_copy_precision, native_copy_validation
from analytics_toolkit.sql.backends.native_copy_precision import native_copy_expression
from analytics_toolkit.sql.backends.native_copy_validation import (
    native_copy_condition,
    validate_native_copy,
)
from analytics_toolkit.sql.connection.errors import InvalidSqlInputError
from sqlglot import exp, parse_one

_BACKEND_MODULE = "analytics_toolkit.sql.backends.ch.native_json_replay"


def _backend(monkeypatch, expression):
    calls = []

    def replay(column, source, target, *, context):
        calls.append((column, source, target, context))
        return expression

    module = ModuleType(_BACKEND_MODULE)
    module.native_json_replay_expression = replay
    monkeypatch.setitem(sys.modules, _BACKEND_MODULE, module)
    return calls


def _adapter(queries):
    def count(connection, query, **kwargs):
        queries.append(query)
        return 0

    return SimpleNamespace(
        backend="ch", quote_identifier=lambda name: f'"{name}"', count_source_rows=count
    )


@pytest.mark.parametrize("flag", [None, False])
def test_raw_json_lane_does_not_invoke_decoded_replay(monkeypatch, flag):
    calls = _backend(monkeypatch, "must not run")
    context = {"driver": "http", "native_decoded_replay": flag}
    adapter = _adapter([])
    assert (
        native_copy_expression(adapter, "payload", "JSON", "JSON", context=context) == '"payload"'
    )
    assert native_copy_condition(adapter, "payload", "JSON", "JSON", context=context) == "TRUE"
    assert not calls


def test_decoded_same_type_json_replay_runs_before_source_views_and_domain_shortcut(monkeypatch):
    replay = 'CAST(\'{"counter":"1"}\' AS JSON)'
    calls = _backend(monkeypatch, replay)

    def unexpected(*args, **kwargs):
        pytest.fail("decoded replay must precede the ordinary native source view")

    monkeypatch.setattr(native_copy_precision, "native_copy_source", unexpected)
    monkeypatch.setattr(native_copy_validation, "native_copy_source", unexpected)
    context = {"driver": "http", "native_decoded_replay": True}
    queries = []
    adapter = _adapter(queries)
    assert native_copy_expression(adapter, "payload", "JSON", "JSON", context=context) == replay
    proof = native_copy_condition(adapter, "payload", "JSON", "JSON", context=context)
    tree = parse_one(proof, read="clickhouse")
    assert not list(tree.find_all(exp.EQ))
    assert "isValidJSON(toJSONString(" in proof
    assert replay in proof
    validate_native_copy(
        adapter, object(), "owned_source", {"payload": "JSON"}, {"payload": "JSON"}, context=context
    )
    assert len(queries) == 1
    assert replay in queries[0]
    assert calls
    assert "_native_copy_path" not in context


@pytest.mark.parametrize("compiler", [native_copy_expression, native_copy_condition])
def test_decoded_json_route_cannot_fall_back_to_raw_when_policy_is_unavailable(
    monkeypatch, compiler
):
    _backend(monkeypatch, None)
    with pytest.raises(InvalidSqlInputError, match="Exact decoded JSON replay is unavailable"):
        compiler(_adapter([]), "payload", "JSON", "JSON", context={"native_decoded_replay": True})


@pytest.mark.parametrize(
    ("native", "path"),
    [
        ("Array(JSON)", ("payload", "array")),
        ("Map(String,JSON)", ("payload", "mapvalue")),
        ("Tuple(JSON,Int64)", ("payload", "tuple", 1)),
    ],
)
def test_same_type_decoded_containers_do_not_bypass_json_child_replay(monkeypatch, native, path):
    replay = 'CAST(\'{"normalized":"1"}\' AS JSON)'
    calls = _backend(monkeypatch, replay)
    queries = []
    adapter = _adapter(queries)
    context = {"driver": "http", "native_decoded_replay": True}
    expression = native_copy_expression(adapter, "payload", native, native, context=context)
    proof = native_copy_condition(adapter, "payload", native, native, context=context)
    assert replay in expression
    assert "isValidJSON(toJSONString(" in proof
    validate_native_copy(
        adapter, object(), "owned_source", {"payload": native}, {"payload": native}, context=context
    )
    assert len(queries) == 1
    assert all(source == target == "JSON" for _column, source, target, _context in calls)
    assert {
        tuple(selected["_native_copy_path"]) for _column, _source, _target, selected in calls
    } == {path}
    assert all(
        selected["_native_nested_conversion"] for _column, _source, _target, selected in calls
    )
