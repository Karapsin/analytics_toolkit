"""Standard HTTP formats change source carriers before native type proofs."""

from __future__ import annotations

import re
import struct

import pytest
from analytics_toolkit.sql.backends import native_copy_source
from analytics_toolkit.sql.backends.ch.http_codec import exact_http_type
from analytics_toolkit.sql.backends.ch.native_source_carrier import (
    requires_native_carrier_checkpoint,
)
from analytics_toolkit.sql.backends.native_copy_precision import native_copy_expression
from analytics_toolkit.sql.backends.native_copy_validation import validate_native_copy
from analytics_toolkit.sql.connection.errors import InvalidSqlInputError
from clickhouse_connect.datatypes.registry import get_from_name

from tests.sql.backends.ch._support.exact_transport import http_query_context, http_source
from tests.sql.backends.native_copy_carriers import CarrierProofEngine, _old_mapping


class ReadFormatProofEngine(CarrierProofEngine):
    def function(self, name, values):
        value = values[0] if values else None
        if name == "reinterpretasint64":
            return None if value is None else (int(value) + 2**63) % 2**64 - 2**63
        if name in {"translateutf8", "translate"}:
            return None if value is None else value.translate(str.maketrans(values[1], values[2]))
        if name == "replaceregexpall":
            return (
                None if value is None else re.sub(values[1], values[2].replace("\\\\", "\\"), value)
            )
        if name in {"tostring", "replaceregexpone"} and value is None:
            return None
        return super().function(name, values)


def _carrier(native, wire, family, mode):
    return exact_http_type(get_from_name(native), exact_source_values=True).read_column(
        http_source(wire), 1, http_query_context(query_formats={family: mode})
    )[0]


def test_uint64_signed_decoder_is_validated_as_signed_before_unsigned_assignment():
    source = "UInt64"
    raw = 2**64 - 1
    carrier = _carrier(source, struct.pack("<Q", raw), "UInt64", "signed")
    assert carrier == -1
    with pytest.raises(ValueError, match=r"(?:range|integer|schema)"):
        _old_mapping(carrier, source, source)
    context = {"driver": "http", "registered_formats": {"uint64": "signed"}}
    assert requires_native_carrier_checkpoint(source, source, context)
    engine = ReadFormatProofEngine(raw)
    with pytest.raises(InvalidSqlInputError, match="not lossless"):
        validate_native_copy(
            engine.adapter(),
            engine,
            "checkpoint",
            {"payload": source},
            {"payload": source},
            context=context,
        )
    expression = native_copy_expression(
        engine.adapter(), "payload", source, "Int64", context=context
    )
    assert engine.run(expression) == carrier


def test_nullable_numeric_string_none_cannot_bypass_numeric_policy_as_sql_null():
    source = "Nullable(Int32)"
    carrier = _carrier(source, b"\x01" + struct.pack("<i", 0), "Int32", "string")
    assert carrier == "None"
    with pytest.raises(ValueError, match=r"(?:integer|numeric|schema)"):
        _old_mapping(carrier, source, source).convert(carrier)
    context = {"driver": "http", "registered_formats": {"int32": "string"}}
    assert requires_native_carrier_checkpoint(source, source, context)
    engine = ReadFormatProofEngine(None)
    with pytest.raises(InvalidSqlInputError, match="not lossless"):
        validate_native_copy(
            engine.adapter(),
            engine,
            "checkpoint",
            {"payload": source},
            {"payload": source},
            context=context,
        )


def test_nullable_big_integer_string_mode_preserves_real_sql_null():
    source = "Nullable(Int128)"
    carrier = _carrier(source, b"\x01" + bytes(16), "Int128", "string")
    assert carrier is None
    assert _old_mapping(carrier, source, source).convert(carrier) is None
    context = {"driver": "http", "registered_formats": {"int128": "string"}}
    engine = ReadFormatProofEngine(None)
    validate_native_copy(
        engine.adapter(),
        engine,
        "checkpoint",
        {"payload": source},
        {"payload": source},
        context=context,
    )
    expression = native_copy_expression(
        engine.adapter(), "payload", source, source, context=context
    )
    assert engine.run(expression) is None


def test_float_string_nan_uses_text_policy_instead_of_declared_float_fit(monkeypatch):
    source, target = "Float64", "Nullable(Float64)"
    carrier = _carrier(source, struct.pack("<d", float("nan")), "Float64", "string")
    assert carrier == "nan"
    with pytest.raises(ValueError, match=r"(?:numeric|finite|floating|schema)"):
        _old_mapping(carrier, source, target).convert(carrier)
    # The formatter has separate exact IEEE/driver tests; this seam isolates
    # the common proof's obligation to use its effective String output.
    monkeypatch.setattr(
        native_copy_source, "effective_source_carrier", lambda *args: ("String", "'nan'")
    )
    context = {"driver": "http", "registered_formats": {"float64": "string"}}
    assert requires_native_carrier_checkpoint(source, target, context)
    engine = ReadFormatProofEngine(float("nan"))
    with pytest.raises(InvalidSqlInputError, match="not lossless"):
        validate_native_copy(
            engine.adapter(),
            engine,
            "checkpoint",
            {"payload": source},
            {"payload": target},
            context=context,
        )


def test_signed_mode_admission_recurses_without_forcing_safe_signed_target():
    context = {"driver": "http", "registered_formats": {"uint64": "signed"}}
    assert requires_native_carrier_checkpoint("Array(UInt64)", "Array(UInt64)", context)
    assert requires_native_carrier_checkpoint("Map(UInt64,String)", "Map(UInt128,String)", context)
    assert not requires_native_carrier_checkpoint("Array(UInt64)", "Array(Int64)", context)
