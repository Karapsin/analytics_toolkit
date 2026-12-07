"""Execute native scalar admission proofs at Boolean and exact numeric boundaries."""

from __future__ import annotations

import sqlite3

import pytest
from analytics_toolkit.sql.backends import get_backend_adapter
from analytics_toolkit.sql.backends.native_copy_validation import (
    native_copy_condition,
    native_copy_query,
    validate_native_copy,
)
from analytics_toolkit.sql.connection.errors import InvalidSqlInputError
from sqlglot import parse_one

from tests.sql.backends.native_copy_semantics import ScalarEngine, _sqlite_expression
from tests.sql.backends.native_nested_copy import ContainerExpressionEngine


def copied_values(engine, source, target):
    query = native_copy_query(
        engine.adapter(), "checkpoint", {"payload": source}, {"payload": target}
    )
    tree = parse_one(
        query, read={"gp": "postgres", "ch": "clickhouse", "trino": "trino"}[engine.backend]
    )
    for node in reversed(list(tree.walk())):
        replacement = _sqlite_expression(node, engine.backend)
        if replacement is not node:
            node.replace(replacement)
    return [row[0] for row in engine.connection.execute(tree.sql(dialect="sqlite")).fetchall()]


@pytest.mark.parametrize(
    ("backend", "source", "target"),
    [("gp", "BOOLEAN", "INTEGER"), ("trino", "BOOLEAN", "BIGINT"), ("ch", "Bool", "Int8")],
)
def test_boolean_integer_native_copy_publishes_zero_and_one(backend, source, target):
    engine = ScalarEngine(backend, [False, True, False])
    try:
        validate_native_copy(
            engine.adapter(), engine, "checkpoint", {"payload": source}, {"payload": target}
        )
        assert copied_values(engine, source, target) == [0, 1, 0]
    finally:
        engine.close()


def test_nullable_boolean_copy_preserves_values_and_rejects_null_for_nonnull_target():
    engine = ScalarEngine("ch", [False, True])
    try:
        validate_native_copy(
            engine.adapter(),
            engine,
            "checkpoint",
            {"payload": "Nullable(Bool)"},
            {"payload": "Bool"},
        )
        assert copied_values(engine, "Nullable(Bool)", "Bool") == [0, 1]
        engine.connection.execute("INSERT INTO checkpoint VALUES (NULL)")
        with pytest.raises(InvalidSqlInputError, match="not lossless"):
            validate_native_copy(
                engine.adapter(),
                engine,
                "checkpoint",
                {"payload": "Nullable(Bool)"},
                {"payload": "Bool"},
            )
    finally:
        engine.close()


@pytest.mark.parametrize(
    ("source", "target", "minimum", "maximum"),
    [
        ("Int256", "Int128", -(2**127), 2**127 - 1),
        ("Int256", "UInt128", 0, 2**128 - 1),
    ],
)
def test_wide_integer_native_proof_keeps_exact_inclusive_endpoints(
    source, target, minimum, maximum
):
    adapter = get_backend_adapter("ch")
    context = {}
    condition = native_copy_condition(
        adapter, "payload", source, target, source_sql="payload + 0", context=context
    )
    proof = parse_one(condition, read="clickhouse")
    oracle = ContainerExpressionEngine("ch")
    for value, expected in (
        (minimum, True),
        (maximum, True),
        (minimum - 1, False),
        (maximum + 1, False),
    ):
        assert oracle.evaluate(proof, {"payload": value}) is expected
    projection = (
        parse_one(
            native_copy_query(adapter, "checkpoint", {"payload": source}, {"payload": target}),
            read="clickhouse",
        )
        .expressions[0]
        .this
    )
    assert [oracle.evaluate(projection, {"payload": value}) for value in (minimum, maximum)] == [
        minimum,
        maximum,
    ]
    assert context == {}


@pytest.mark.parametrize(
    ("backend", "source", "target", "value"),
    [
        ("gp", "NUMERIC(10,2)", "INTEGER", 1.5),
        ("trino", "DECIMAL(10,2)", "SMALLINT", -1.5),
        ("gp", "BOOLEAN", "REAL", True),
        ("trino", "BOOLEAN", "DOUBLE", False),
        ("ch", "Bool", "Float64", True),
    ],
)
def test_native_scalar_copy_rejects_unproved_family_or_fractional_conversion(
    backend, source, target, value
):
    engine = ScalarEngine(backend, [value])
    try:
        with pytest.raises(InvalidSqlInputError, match="not lossless"):
            validate_native_copy(
                engine.adapter(), engine, "checkpoint", {"payload": source}, {"payload": target}
            )
    finally:
        engine.close()


@pytest.mark.parametrize(
    ("source", "target", "value"),
    [("Date", "Float64", "2024-02-29"), ("Decimal(10,2)", "IPv4", 1.5)],
)
def test_native_fallback_proof_requires_successful_cast_and_reverse_cast(source, target, value):
    engine = ScalarEngine("ch", [value])
    try:
        with pytest.raises(
            sqlite3.OperationalError, match="user-defined function raised exception"
        ):
            validate_native_copy(
                engine.adapter(), engine, "checkpoint", {"payload": source}, {"payload": target}
            )
    finally:
        engine.close()
