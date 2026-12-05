"""Native JSON replay rejects unsupported leaves and preserves codec wrappers."""

from __future__ import annotations

import json

import pytest
from analytics_toolkit.sql.backends.ch import native_json_native_writer as writer
from analytics_toolkit.sql.backends.ch.native_text_encoding import _Encoder
from clickhouse_driver.columns.service import get_column_by_spec
from clickhouse_driver.reader import read_binary_bytes

from tests.sql.backends.ch._support.exact_transport import BinaryNativeSource, native_context
from tests.sql.backends.ch.native_json_native_writer import (
    NativeWriterExpressionEngine,
    _native_writer_readback,
    _profile_and_prepare,
    _source_carrier,
)


@pytest.mark.parametrize("native", ["LowCardinality(String)", "Nullable(String)"])
def test_native_json_wrapped_string_sql_preserves_actual_prepared_writer_value(native):
    source = _source_carrier("String", "2024-01-01")
    prepared = _profile_and_prepare(source)
    replayed, members = _native_writer_readback(prepared)
    encoder = _Encoder({"driver": "native"})
    encoded = writer.native_json_writer_leaf_sql("payload", native, encoder=encoder)
    assert encoded is not None
    result = NativeWriterExpressionEngine(source["value"]).run(encoder.finish(encoded))
    assert json.loads(result) == replayed["value"] == "2024-01-01"
    assert members == {"value": ("String",)}


@pytest.mark.parametrize("native", ["Nothing", "Nullable(Nothing)"])
def test_native_json_null_leaf_matches_actual_writer_omission(native):
    encoder = _Encoder({"driver": "native"})
    encoded = writer.native_json_writer_leaf_sql("payload", native, encoder=encoder)
    assert encoded is not None
    assert NativeWriterExpressionEngine(None).run(encoder.finish(encoded)) == "null"
    assert _native_writer_readback({"value": None}) == ({}, {})


@pytest.mark.parametrize("native", ["UUID", "Nullable(UUID)", "Array(UUID)"])
def test_native_json_unknown_scalar_and_array_never_receive_native_certification(native):
    assert writer.native_json_writer_leaf_sql("payload", native, encoder=_Encoder({})) is None


def test_native_json_numeric_array_propagates_child_certification_failure(monkeypatch):
    original = writer.native_json_writer_leaf_sql

    def unsupported_child(value, native, *, encoder):
        return None if native == "Int64" else original(value, native, encoder=encoder)

    monkeypatch.setattr(writer, "native_json_writer_leaf_sql", unsupported_child)
    # A numeric wrapper must not publish SQL if its nested codec was rejected.
    assert writer._array_text("payload", "Nullable(Int64)", _Encoder({})) is None


class _BytesSource(BinaryNativeSource):
    def read_strings(self, count, encoding=None):
        values = tuple(read_binary_bytes(self) for _ in range(count))
        return tuple(value.decode(encoding) for value in values) if encoding else values


def test_native_json_bytes_string_mode_is_not_certified_as_python_text():
    context = native_context()
    context.client_settings = {**context.client_settings, "strings_as_bytes": True}
    codec = get_column_by_spec("String", {"context": context})
    assert codec.read_data(1, _BytesSource(b"\x04text")) == (b"text",)
    assert (
        writer.native_json_writer_leaf_sql(
            "payload", "String", encoder=_Encoder({"driver": "native", "strings_as_bytes": True})
        )
        is None
    )
