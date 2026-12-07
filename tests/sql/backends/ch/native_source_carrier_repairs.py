"""Reviewed nontext carrier boundaries retain prior conversion semantics."""

from __future__ import annotations

import pytest
from analytics_toolkit.sql.backends import get_backend_adapter
from analytics_toolkit.sql.backends.ch.native_source_carrier import nontext_carrier
from analytics_toolkit.sql.backends.ch.native_text_read_formats import effective_source_carrier
from analytics_toolkit.sql.backends.native_copy_precision import native_copy_expression
from analytics_toolkit.sql.backends.native_copy_validation import native_copy_condition
from analytics_toolkit.sql.backends.type_resolution import ResolvedColumn
from analytics_toolkit.sql.connection.errors import InvalidSqlInputError
from sqlglot import exp, parse_one

from tests.sql.backends.native_copy_carriers import CarrierProofEngine


@pytest.mark.parametrize("encoding", ["utf-16-le", "shift_jis"])
@pytest.mark.parametrize("native", ["String", "SimpleAggregateFunction(any, String)"])
def test_unknown_source_encoding_cannot_be_substituted_with_utf8(encoding, native):
    with pytest.raises(InvalidSqlInputError, match="explicit SQL conversion"):
        nontext_carrier(
            "payload",
            native,
            "Int64",
            {
                "driver": "native",
                "strings_encoding": encoding,
            },
        )


@pytest.mark.parametrize("value", [b"42", b"0042", b"-17"])
def test_unpadded_binary_integer_values_keep_the_accepted_authoritative_conversion(value):
    context = {"driver": "http", "fixed_strings_as_bytes": True}
    native = f"FixedString({len(value)})"
    mapping = ResolvedColumn("Int64", target_backend="ch", source_type=native, source_backend="ch")
    expected = mapping.convert(value)
    assert expected == int(value)
    adapter = get_backend_adapter("ch")
    expression = native_copy_expression(adapter, "payload", native, "Int64", context=context)
    predicate = native_copy_condition(adapter, "payload", native, "Int64", context=context)
    engine = CarrierProofEngine(value)
    assert engine.run(predicate) is True
    assert engine.run(f"CAST({expression} AS Int64)") == expected


def test_nullable_ipv6_never_constructs_a_nullable_array_expression():
    _value, proof = nontext_carrier(
        "payload",
        "Nullable(String)",
        "Nullable(IPv6)",
        {
            "driver": "native",
            "strings_encoding": "utf-8",
        },
    )
    calls = list(parse_one(proof, read="clickhouse").find_all(exp.Split))
    assert len(calls) == 1
    assert isinstance(calls[0].this, exp.Coalesce)
    assert calls[0].this.expressions[0].this == ""


@pytest.mark.parametrize(
    "wrapper",
    [
        "SimpleAggregateFunction(max, UInt64)",
        "Nullable(SimpleAggregateFunction(max, UInt64))",
    ],
)
def test_signed_read_format_unwraps_storage_aliases(wrapper):
    semantic, expression = effective_source_carrier(
        "payload",
        wrapper,
        {
            "driver": "http",
            "registered_formats": {"uint64": "signed"},
        },
    )
    assert semantic == ("Nullable(Int64)" if wrapper.startswith("Nullable") else "Int64")
    assert expression == "reinterpretAsInt64(payload)"
