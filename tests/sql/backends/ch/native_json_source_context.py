"""Metadata receipt follows the stock native JSON timestamp codec selector."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from analytics_toolkit.sql.backends import native_text_context
from analytics_toolkit.sql.backends.ch import codec_registry
from analytics_toolkit.sql.backends.native_text_context import bind_native_text_context
from analytics_toolkit.sql.connection.errors import InvalidSqlInputError
from clickhouse_driver.columns import datetimecolumn

from tests.sql.backends.ch._support.exact_transport import native_context
from tests.sql.backends.native_text_context import _config


@pytest.mark.parametrize(
    ("local", "remote", "use_client", "expected"),
    [
        ("Europe/Berlin", "Europe/Berlin", False, ("system", "Europe/Berlin")),
        ("Europe/Berlin", "UTC", False, ("pytz", "UTC")),
        ("Europe/Berlin", "UTC", True, ("system", "Europe/Berlin")),
    ],
)
def test_json_naive_timezone_metadata_matches_actual_stock_column_factory(
    monkeypatch, local, remote, use_client, expected
):
    mode, zone = expected
    monkeypatch.setattr(datetimecolumn, "get_localzone_name_compat", lambda: local)
    context = native_context()
    context.settings = {"use_client_time_zone": use_client}
    context.server_info.get_timezone = lambda: remote
    stock = datetimecolumn.create_datetime_column("DateTime64(9)", {"context": context})
    assert (stock.timezone is None) is (mode == "system")
    actual = bind_native_text_context(
        {},
        SimpleNamespace(backend="ch", driver="native", settings={}),
        SimpleNamespace(context=context),
        {"payload": "String"},
        source_types={"payload": "JSON"},
    )
    assert actual["native_json_naive_timezone_mode"] == mode
    assert actual["native_json_naive_timezone"] == zone
    if stock.timezone is not None:
        assert stock.timezone.zone == zone


def test_json_path_inventory_composes_without_modifying_frozen_decoder_context():
    cache = {
        "native_text_context": {"driver": "http"},
        "native_json_paths": {("payload",): {"a": ("Int64",)}},
    }
    context = native_text_context.resolved_native_text_context(cache)
    assert context == {
        "driver": "http",
        "json_paths": {("payload",): {"a": ("Int64",)}},
    }
    assert cache["native_text_context"] == {"driver": "http"}


def test_checkpoint_retry_checks_used_json_leaf_codecs_before_sdk_context(monkeypatch):
    observed = []

    def issue(driver, selected, *, dynamic_types):
        observed.append((driver, tuple(selected), dynamic_types))
        return "Custom observed JSON leaf codec"

    monkeypatch.setattr(codec_registry, "used_codec_registry_issue", issue)
    with pytest.raises(InvalidSqlInputError, match="observed JSON leaf"):
        bind_native_text_context(
            {"native_json_paths": {("value",): {"a": ("Date",)}}},
            _config("http"),
            object(),
            {"value": "String"},
            source_types={"value": "JSON"},
        )
    assert observed == [("http", ("JSON",), ("Date",))]


def test_native_json_source_timezone_is_metadata_only_and_frozen_across_retries():
    server = SimpleNamespace(get_timezone=lambda: "Europe/Berlin")
    context = SimpleNamespace(settings={}, client_settings={}, server_info=server)
    client = SimpleNamespace(context=context)
    cache = {}
    actual = bind_native_text_context(
        cache, _config(), client, {"value": "String"}, source_types={"value": "JSON"}
    )
    assert actual["native_json_naive_timezone"] == "Europe/Berlin"
    server.get_timezone = lambda: "UTC"
    with pytest.raises(InvalidSqlInputError, match="encoding context differs"):
        bind_native_text_context(
            cache, _config(), client, {"value": "String"}, source_types={"value": "JSON"}
        )
