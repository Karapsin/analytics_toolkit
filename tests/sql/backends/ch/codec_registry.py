"""The actual used SDK classes, not fresh clients or unrelated registrations, matter."""

from __future__ import annotations

from io import BytesIO
from struct import pack

import pytest
from analytics_toolkit.sql.backends.ch.codec_registry import used_codec_registry_issue
from analytics_toolkit.sql.backends.ch.http_codec import exact_http_type
from clickhouse_connect.datatypes import registry
from clickhouse_connect.datatypes.base import TypeDef
from clickhouse_connect.datatypes.numeric import UInt64
from clickhouse_connect.datatypes.string import String
from clickhouse_connect.driver.insert import InsertContext
from clickhouse_driver.columns import service
from clickhouse_driver.columns.intcolumn import UInt64Column

from tests.sql.backends.ch._support.exact_transport import (
    http_query_context,
    http_source,
    http_type_or_unsupported,
    native_context,
)


@pytest.fixture(autouse=True)
def _isolated_http_type_cache(monkeypatch):
    monkeypatch.setattr(registry, "type_cache", {})


class ShiftedHTTP(UInt64, registered=False):
    def _read_column_binary(self, source, num_rows, context, *state):
        return [
            value + 1 for value in super()._read_column_binary(source, num_rows, context, *state)
        ]


class ShiftedNative(UInt64Column):
    def after_read_items(self, items, nulls_map=None):
        return tuple(value + 1 for value in items)


def test_used_http_registry_class_is_not_trusted_after_client_refresh(monkeypatch):
    monkeypatch.setitem(registry.type_map, "UInt64", ShiftedHTTP)
    monkeypatch.delitem(registry.type_cache, "UInt64", raising=False)
    actual = registry.get_from_name("UInt64")
    assert list(actual.read_column(http_source(pack("<Q", 1)), 1, http_query_context())) == [2]
    assert "UInt64" in used_codec_registry_issue("http", ["UInt64"])
    monkeypatch.delitem(registry.type_cache, "UInt64")
    assert "UInt64" in used_codec_registry_issue("http", ["UInt64"])


def test_used_native_registry_class_changes_the_decoded_value(monkeypatch):
    monkeypatch.setitem(service.column_by_type, "UInt64", ShiftedNative)
    codec = service.get_column_by_spec("UInt64", {"context": native_context()})
    assert codec.read_data(1, BytesIO(pack("<Q", 1))) == (2,)
    assert "UInt64" in used_codec_registry_issue("native", ["UInt64"])


@pytest.mark.parametrize("driver", ["http", "native"])
@pytest.mark.parametrize(
    "native",
    [
        "Array(Nullable(UInt64))",
        "Tuple(id UInt64, text String)",
        "Map(String, UInt64)",
        "Nested(id UInt64)",
        "SimpleAggregateFunction(sum, UInt64)",
    ],
)
def test_recursive_used_leaf_override_is_guarded(monkeypatch, driver, native):
    if driver == "http":
        monkeypatch.setattr(registry, "type_cache", {})
        monkeypatch.setitem(registry.type_map, "UInt64", ShiftedHTTP)
    else:
        monkeypatch.setitem(service.column_by_type, "UInt64", ShiftedNative)
    assert "UInt64" in used_codec_registry_issue(driver, [native])


def test_actual_cached_composite_child_class_is_guarded(monkeypatch):
    monkeypatch.setattr(registry, "type_cache", {})
    original = registry.get_from_name("Array(UInt64)")
    original.element_type = ShiftedHTTP(TypeDef((), (), ()))
    # Neither the live primitive registry nor its primitive cache is overridden.
    assert registry.type_map["UInt64"] is UInt64
    assert type(registry.type_cache["UInt64"]) is UInt64
    assert "UInt64" in used_codec_registry_issue("http", ["Array(UInt64)"])


def test_unused_http_override_does_not_instantiate_or_inspect_user_class(monkeypatch):
    class Unused(UInt64, registered=False):
        def __init__(self, *args, **kwargs):
            pytest.fail("unused custom codec was instantiated")

    monkeypatch.setitem(registry.type_map, "UInt64", Unused)
    monkeypatch.delitem(registry.type_cache, "UInt64", raising=False)
    assert used_codec_registry_issue("http", ["String"]) is None
    assert "UInt64" in used_codec_registry_issue("http", ["UInt64"])


def test_unused_native_registry_entry_is_not_invoked(monkeypatch):
    class Unused(UInt64Column):
        def __init__(self, *args, **kwargs):
            pytest.fail("unused custom codec was instantiated")

    monkeypatch.setitem(service.column_by_type, "UInt64", Unused)
    monkeypatch.setitem(service.column_by_type, "String", Unused)
    assert used_codec_registry_issue("native", ["String"]) is None
    assert "UInt64" in used_codec_registry_issue("native", ["UInt64"])


def test_effective_cached_default_codec_leaves_new_unused_override_alone(monkeypatch):
    monkeypatch.setattr(registry, "type_cache", {})
    registry.get_from_name("Array(UInt64)")
    monkeypatch.setitem(registry.type_map, "UInt64", ShiftedHTTP)
    assert used_codec_registry_issue("http", ["Array(UInt64)"]) is None
    monkeypatch.delitem(registry.type_cache, "UInt64")
    # The already-built Array still owns its original child.
    assert used_codec_registry_issue("http", ["Array(UInt64)"]) is None
    assert "UInt64" in used_codec_registry_issue("http", ["UInt64"])


def test_only_relevant_deferred_dynamic_members_are_checked(monkeypatch):
    monkeypatch.setattr(registry, "type_cache", {})
    monkeypatch.setitem(registry.type_map, "UInt64", ShiftedHTTP)
    if http_type_or_unsupported("Dynamic", "Dynamic") is None:
        assert "Dynamic" in used_codec_registry_issue(
            "http", ["Array(Dynamic)"], dynamic_types=["Tuple(id UInt64)"]
        )
        assert used_codec_registry_issue("http", ["String"], dynamic_types=["UInt64"]) is None
        return
    assert used_codec_registry_issue("http", ["Dynamic"], dynamic_types=["String"]) is None
    assert "UInt64" in used_codec_registry_issue(
        "http", ["Array(Dynamic)"], dynamic_types=["Tuple(id UInt64)"]
    )
    assert used_codec_registry_issue("http", ["String"], dynamic_types=["UInt64"]) is None


def test_native_json_deferred_member_registry_is_checked_without_payload(monkeypatch):
    monkeypatch.setitem(service.column_by_type, "UInt64", ShiftedNative)
    assert used_codec_registry_issue("native", ["JSON"], dynamic_types=["String"]) is None
    assert "UInt64" in used_codec_registry_issue(
        "native", ["JSON"], dynamic_types=["Array(UInt64)"]
    )
    assert used_codec_registry_issue("native", ["String"], dynamic_types=["UInt64"]) is None


def test_used_destination_string_writer_override_is_guarded(monkeypatch):
    class CustomWriter(String, registered=False):
        def _write_column_binary(self, values, dest, context):
            return super()._write_column_binary([value + "!" for value in values], dest, context)

    monkeypatch.delitem(registry.type_cache, "String", raising=False)
    monkeypatch.setitem(registry.type_map, "String", CustomWriter)
    datatype = registry.get_from_name("String")
    destination = bytearray()
    context = InsertContext("db.target", ["value"], [datatype])
    datatype.write_column(["1"], destination, context)
    assert destination == b"\x021!"
    assert used_codec_registry_issue("http", ["UInt64"]) is None
    assert "String" in used_codec_registry_issue("http", ["String"])


@pytest.mark.parametrize("driver", ["http", "native"])
def test_default_and_exact_toolkit_codec_classes_are_allowed(driver):
    assert (
        used_codec_registry_issue(
            driver, ["UInt64", "String", "Array(DateTime64(9))", "Map(String, Float64)"]
        )
        is None
    )


def test_connection_local_exact_http_wrappers_keep_supported_class_identity(monkeypatch):
    for native in ("DateTime64(9)", "Float64", "Map(String, Float64)"):
        original = registry.get_from_name(native)
        exact = exact_http_type(original, exact_source_values=True)
        assert type(exact) is type(original)
        monkeypatch.setitem(registry.type_cache, native, exact)
    assert used_codec_registry_issue("http", ["Map(String, Float64)", "DateTime64(9)"]) is None
