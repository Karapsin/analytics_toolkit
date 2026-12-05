"""Only implemented effective numeric formats pass the native preflight."""

from __future__ import annotations

import pytest
from analytics_toolkit.sql.backends.ch.native_text_formats import (
    require_native_numeric_source_formats,
)
from analytics_toolkit.sql.connection.errors import InvalidSqlInputError


@pytest.mark.parametrize(
    ("native", "family", "mode"),
    [
        ("Array(Nullable(Int64))", "int64", "string"),
        ("UInt64", "uint64", "signed"),
        ("Tuple(value Float64)", "float64", "string"),
        ("SimpleAggregateFunction(sum, Int128)", "int128", "string"),
    ],
)
def test_implemented_numeric_source_carriers_have_explicit_native_views(native, family, mode):
    context = {"driver": "http", "registered_formats": {family: mode}}
    require_native_numeric_source_formats("value", native, context)


@pytest.mark.parametrize(
    "context",
    [
        None,
        {"driver": "native"},
        {"driver": "http"},
        {"driver": "http", "registered_formats": {"int64": "string"}},
    ],
)
def test_unused_or_default_formats_do_not_block_native_conversion(context):
    require_native_numeric_source_formats("value", "Array(String)", context)


def test_dynamic_inventory_and_selected_column_formats_are_checked_without_payloads():
    context = {
        "driver": "http",
        "registered_formats": {},
        "source_columns": {"value": {"registered_formats": {"float64": "string"}}},
        "dynamic_types": {("other",): ("Int64",), ("value", "array"): ("Float64",)},
    }
    require_native_numeric_source_formats("value", "Array(Dynamic)", context)


def test_missing_effective_view_still_fails_before_native_publication(monkeypatch):
    monkeypatch.setattr(
        "analytics_toolkit.sql.backends.ch.native_text_formats.effective_source_carrier",
        lambda *_args: None,
    )
    context = {"driver": "http", "registered_formats": {"float64": "string"}}
    with pytest.raises(InvalidSqlInputError, match="intended source SQL type"):
        require_native_numeric_source_formats("value", "Array(Float64)", context)
