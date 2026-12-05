"""One-row metadata probes have a deadline and an independent catalog fallback."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from analytics_toolkit.sql.metadata import column_names


@pytest.mark.parametrize("reason", ["failure", "deadline"])
def test_failed_or_expired_probe_closes_client_before_metadata_only_fallback(monkeypatch, reason):
    calls = []
    clients = [
        SimpleNamespace(
            close=lambda: calls.append("close-probe"), cancel=lambda: calls.append("cancel")
        ),
        SimpleNamespace(close=lambda: calls.append("close-metadata")),
    ]

    class Deadline:
        def __init__(self, seconds, callback):
            assert seconds == 5.0
            self.callback = callback

        def start(self):
            if reason == "deadline":
                self.callback()

        def cancel(self):
            calls.append("stop-deadline")

    def probe(*args, **kwargs):
        calls.append("probe")
        if reason == "failure":
            message = "probe failed"
            raise RuntimeError(message)
        return ("stale",)

    def metadata(*args, **kwargs):
        calls.append("metadata")
        return {"fresh": "INTEGER"}

    monkeypatch.setattr(column_names, "Timer", Deadline)
    monkeypatch.setattr(
        column_names,
        "get_connection_config",
        lambda key: SimpleNamespace(backend="gp", connection_key=key),
    )
    monkeypatch.setattr(column_names, "get_sql_connection", lambda key: clients.pop(0))
    monkeypatch.setattr(
        column_names,
        "get_backend_adapter",
        lambda backend: SimpleNamespace(
            get_table_column_names=probe, get_table_column_types=metadata
        ),
    )
    assert column_names.table_column_names("gp", "public.orders") == ("fresh",)
    assert calls.index("close-probe") < calls.index("metadata")
    assert calls[-1] == "close-metadata"
    assert calls.count("probe") == calls.count("metadata") == 1
    assert ("cancel" in calls) == (reason == "deadline")
