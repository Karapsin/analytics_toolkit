"""Used-codec inspection handles optional SDK modules and composite carriers."""

from __future__ import annotations

from importlib import import_module
from io import BytesIO
from struct import pack

import pytest
from analytics_toolkit.sql.backends.ch import codec_registry as codecs
from clickhouse_connect.datatypes import registry
from clickhouse_connect.datatypes.numeric import Float64
from clickhouse_connect.datatypes.string import String
from clickhouse_driver.columns import service
from clickhouse_driver.columns.intervalcolumn import IntervalDayColumn

from tests.sql.backends.ch._support.exact_transport import (
    http_type_or_unsupported,
    native_context,
)


@pytest.fixture(autouse=True)
def _isolated_http_cache(monkeypatch):
    monkeypatch.setattr(registry, "type_cache", {})


def test_http_optional_module_absence_preserves_other_standard_codec_discovery(monkeypatch):
    original_import = codecs.import_module
    missing = "clickhouse_connect.datatypes.numeric"

    def import_without_optional(name):
        if name == missing:
            raise ModuleNotFoundError(name=missing)
        return original_import(name)

    monkeypatch.setattr(codecs, "import_module", import_without_optional)
    assert codecs._http_original("String") is String


def test_http_transitive_sdk_import_error_is_not_misclassified_as_optional(monkeypatch):
    def broken_dependency(_name):
        raise ModuleNotFoundError(name="required_sdk_dependency")

    monkeypatch.setattr(codecs, "import_module", broken_dependency)
    with pytest.raises(ModuleNotFoundError) as error:
        codecs._http_original("String")
    assert error.value.name == "required_sdk_dependency"


def test_http_cached_nested_checks_actual_array_tuple_carrier():
    nested = registry.get_from_name("Nested(value UInt64)")
    assert nested.tuple_array.element_type.element_types[0].name == "UInt64"
    assert codecs.used_codec_registry_issue("http", ["Nested(value UInt64)"]) is None


@pytest.mark.parametrize(
    "native", ["Point", "Ring", "LineString", "Polygon", "MultiLineString", "MultiPolygon"]
)
def test_http_standard_geometry_checks_its_actual_sdk_carrier(native):
    if http_type_or_unsupported(native, native) is None:
        return
    assert codecs.used_codec_registry_issue("http", [native]) is None


def test_http_geometry_custom_nested_carrier_is_guarded_without_invocation(monkeypatch):
    if http_type_or_unsupported("Point", "Point") is None:
        return
    geometric = import_module("clickhouse_connect.datatypes.geometric")

    class CustomFloat(Float64, registered=False):
        def __init__(self, *_args, **_kwargs):
            pytest.fail("Metadata validation instantiated a custom codec")

    point = registry.get_from_name("Tuple(Float64, Float64)")
    # Existing SDK class, but a used child was replaced after construction.
    custom = object.__new__(CustomFloat)
    monkeypatch.setattr(point, "element_types", (custom, point.element_types[1]))
    monkeypatch.setattr(geometric, "POINT_DATA_TYPE", point)
    assert "Float64" in codecs.used_codec_registry_issue("http", ["Point"])


def test_native_interval_codec_override_changes_actual_value_and_is_guarded(monkeypatch):
    class ShiftedInterval(IntervalDayColumn):
        def after_read_items(self, items, nulls_map=None):
            return tuple(value + 1 for value in items)

    assert codecs.used_codec_registry_issue("native", ["IntervalDay"]) is None
    monkeypatch.setitem(service.column_by_type, "IntervalDay", ShiftedInterval)
    codec = service.get_column_by_spec("IntervalDay", {"context": native_context()})
    assert codec.read_data(1, BytesIO(pack("<q", 7))) == (8,)
    assert "IntervalDay" in codecs.used_codec_registry_issue("native", ["IntervalDay"])


def test_http_dynamic_none_member_is_a_null_sentinel_not_a_codec():
    if http_type_or_unsupported("Dynamic", "Dynamic") is None:
        return
    assert (
        codecs.used_codec_registry_issue("http", ["Dynamic"], dynamic_types=["None", "String"])
        is None
    )


def test_unknown_transport_fails_before_inspecting_or_instantiating_sdk_codecs():
    with pytest.raises(ValueError, match="Expected ClickHouse HTTP or native transport"):
        codecs.used_codec_registry_issue("unknown", ["UInt64"])
