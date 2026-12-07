"""Metadata inventories use complete, trusted, UTF-8 control values."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from analytics_toolkit.sql.backends.ch import native_dynamic_metadata
from analytics_toolkit.sql.backends.ch.native_dynamic_metadata import collect_dynamic_types
from analytics_toolkit.sql.backends.ch.native_json_metadata import collect_json_types
from analytics_toolkit.sql.backends.ch.native_metadata import native_metadata_rows
from analytics_toolkit.sql.connection.errors import InvalidSqlInputError
from clickhouse_connect.datatypes import registry
from clickhouse_connect.datatypes.string import String


class Adapter:
    backend = "ch"

    @staticmethod
    def quote_identifier(name):
        return "`" + name.replace("`", "``") + "`"


class Metadata:
    def __init__(self, rows):
        self.rows = rows
        self.calls = []
        self.query_limit = 1
        self.encoding = "cp1251"

    def query(self, query, **kwargs):
        self.calls.append((query, kwargs))
        limit = (
            0
            if "LIMIT 18446744073709551615" in query or query.startswith("DESCRIBE")
            else self.query_limit
        )
        rows = self.rows if not limit else self.rows[:limit]
        return SimpleNamespace(result_rows=rows)


def test_http_inventory_disables_client_limit_without_changing_source_defaults():
    connection = Metadata([(b"Int64",), (b"String",), (b"Bool",)])
    result = collect_dynamic_types(
        Adapter(), connection, "owned", {"value": "Dynamic"}, driver="http"
    )
    assert result == {("value",): ("Bool", "Int64", "String")}
    assert connection.query_limit == 1
    assert connection.encoding == "cp1251"
    assert connection.calls[0][1] == {
        "encoding": "utf-8",
        "query_formats": {"String": "bytes"},
        "settings": {"result_overflow_mode": "throw"},
    }


def test_inventory_preserves_native_variant_type_syntax_when_adding_limit():
    connection = Metadata([(b"Array(Dynamic)",)])
    query = (
        "SELECT dynamicType(value) "
        "FROM (SELECT CAST([] AS Variant(Int64, Array(Dynamic))) AS value)"
    )

    assert native_metadata_rows(connection, query, text_columns=(0,), driver="http") == [
        ("Array(Dynamic)",)
    ]
    assert connection.calls[0][0] == f"{query}\nLIMIT {2**64 - 1}"


def test_native_metadata_decodes_raw_utf8_independently_of_cp1251_source():
    connection = Metadata([("я".encode(), b"Int64")])
    result = native_metadata_rows(
        connection, "SELECT metadata", text_columns=(0, 1), driver="native"
    )
    assert result == [("я", "Int64")]
    assert connection.calls[0][1] == {
        "settings": {
            "result_overflow_mode": "throw",
            "strings_as_bytes": True,
            "strings_encoding": "utf-8",
        }
    }
    assert connection.encoding == "cp1251"


def test_inventory_rejects_a_custom_control_string_decoder_before_reading(monkeypatch):
    class CorruptString(String):
        def _read_column_binary(self, *args):
            pytest.fail("Custom metadata decoder must never be invoked")

    monkeypatch.delitem(registry.type_cache, "String", raising=False)
    monkeypatch.setitem(registry.type_map, "String", CorruptString)
    connection = Metadata([(b"value", b"Int64")])
    with pytest.raises(InvalidSqlInputError, match="Custom HTTP SDK row codec"):
        native_metadata_rows(connection, "SELECT metadata", text_columns=(0,), driver="http")
    assert connection.calls == []


def test_json_inventory_does_not_read_an_unrequested_sibling():
    connection = Metadata([(b"x", b"Int64")])
    result = collect_json_types(
        Adapter(),
        connection,
        "owned",
        {"value": "Tuple(used JSON, unused JSON)"},
        driver="http",
        paths=(("value", "tuple", 1),),
    )
    assert result == {("value", "tuple", 1): {"x": ("Int64",)}}
    assert len(connection.calls) == 1
    assert 'tupleElement("value", 1)' in connection.calls[0][0]
    assert 'tupleElement("value", 2)' not in connection.calls[0][0]


def test_legacy_object_inventory_uses_inferred_tuple_describe_not_modern_json_functions():
    connection = Metadata([(b"native_legacy_object", b"Tuple(`a.b` Int64, n Nullable(Int64))")])
    result = collect_json_types(
        Adapter(), connection, "owned", {"payload": "Object('json')"}, driver="native"
    )
    assert result == {("payload",): {"`a.b`": ("Int64",), "n": ("Nullable(Int64)",)}}
    query = connection.calls[0][0]
    assert query.startswith("DESCRIBE TABLE (SELECT")
    assert "describe_extend_object_types = 1" in query
    assert "JSONAllPathsWithTypes" not in query


def test_metadata_recursion_exhaustion_is_an_explicit_prewrite_admission_failure(monkeypatch):
    def exhausted(*_args, **_kwargs):
        raise RecursionError

    monkeypatch.setattr(native_dynamic_metadata, "dynamic_type_sources", exhausted)
    connection = Metadata([])
    with pytest.raises(InvalidSqlInputError, match="explicit SQL conversion before writing"):
        collect_dynamic_types(Adapter(), connection, "owned", {"payload": "Array(Dynamic)"})
    assert connection.calls == []


def test_string_only_control_metadata_does_not_inspect_an_unused_numeric_codec(monkeypatch):
    from clickhouse_connect.datatypes.numeric import UInt64  # noqa: PLC0415 -- selected SDK oracle.

    class CustomNumeric(UInt64):
        def __init__(self, *_args):
            pytest.fail("Unused numeric metadata codec must not be instantiated")

    monkeypatch.delitem(registry.type_cache, "UInt64", raising=False)
    monkeypatch.setitem(registry.type_map, "UInt64", CustomNumeric)
    connection = Metadata([(b"String",)])
    assert native_metadata_rows(
        connection, "SELECT metadata", text_columns=(0,), driver="http"
    ) == [("String",)]
