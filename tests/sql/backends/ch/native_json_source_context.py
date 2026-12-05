"""Metadata receipt follows the stock native JSON timestamp codec selector."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from analytics_toolkit.sql.backends.native_text_context import bind_native_text_context
from clickhouse_driver.columns import datetimecolumn

from tests.sql.backends.ch._support.exact_transport import native_context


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
