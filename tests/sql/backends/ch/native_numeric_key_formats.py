"""Mapping identity follows decoded numeric formats before physical codecs."""

from __future__ import annotations

import json
import struct

import pytest
from analytics_toolkit.sql.backends.ch.native_text_encoding import _Encoder
from analytics_toolkit.sql.backends.ch.native_text_key_context import (
    key_hashable_condition,
    key_identity_expression,
    key_nan_condition,
)
from analytics_toolkit.sql.core.exact_values import encode_value
from clickhouse_connect.datatypes.registry import get_from_name

from tests.sql.backends.ch._support.exact_transport import http_query_context, http_source
from tests.sql.backends.ch.native_text_opaque import OpaqueExpressionEngine


class NumericFormatEngine(OpaqueExpressionEngine):
    def function(self, name, values):
        if name == "reinterpretasint64":
            return ((values[0] + 2**63) % 2**64) - 2**63
        return super().function(name, values)


@pytest.mark.parametrize(
    ("native", "payload", "database_value"),
    [("Int64", struct.pack("<q", 7), 7), ("Nullable(Int64)", b"\x01" + struct.pack("<q", 0), None)],
)
def test_numeric_string_keys_preserve_semantic_str_before_string_bytes_codec(
    native, payload, database_value
):
    context = {
        "driver": "http",
        "registered_formats": {"int64": "string"},
        "strings_as_bytes": True,
    }
    carrier = get_from_name(native).read_column(
        http_source(payload), 1, http_query_context(query_formats={"Int64": "string"})
    )[0]
    encoder = _Encoder(context)
    expression = key_identity_expression("payload", native, encoder)
    assert json.loads(NumericFormatEngine(database_value).run(expression)) == encode_value(carrier)
    assert key_hashable_condition("payload", native, encoder) == "true"
    assert key_nan_condition("payload", native, encoder) == "false"


def test_signed_uint_key_does_not_reapply_unrelated_int64_string_format():
    context = {"driver": "http", "registered_formats": {"uint64": "signed", "int64": "string"}}
    encoder = _Encoder(context)
    expression = key_identity_expression("payload", "UInt64", encoder)
    assert "arrayFold" not in expression
    assert json.loads(NumericFormatEngine(2**64 - 1).run(expression)) == ["int", "-1"]


def test_string_formatted_nan_key_is_an_ordinary_hashable_string():
    encoder = _Encoder({"driver": "http", "registered_formats": {"float64": "string"}})
    carrier = get_from_name("Float64").read_column(
        http_source(struct.pack("<d", float("nan"))),
        1,
        http_query_context(query_formats={"Float64": "string"}),
    )[0]
    assert carrier == "nan"
    assert key_hashable_condition("payload", "Float64", encoder) == "true"
    assert key_nan_condition("payload", "Float64", encoder) == "false"
