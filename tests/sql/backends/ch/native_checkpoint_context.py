"""Native checkpoint policy follows the next SDK query, not prior metadata probes."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from analytics_toolkit.sql.backends.ch.native_json_replay import (
    capture_json_writer_metadata,
    capture_target_string_metadata,
)
from analytics_toolkit.sql.backends.native_text_context import bind_native_text_context
from analytics_toolkit.sql.connection.errors import InvalidSqlInputError
from clickhouse_driver import Client


def _client(monkeypatch, **settings):
    client = Client("never-contact.invalid", settings=settings)
    client.connection.context.server_info = SimpleNamespace(get_timezone=lambda: "UTC")

    def forbidden(*_args, **_kwargs):
        pytest.fail("Capturing native decoder defaults must not connect or read source rows")

    monkeypatch.setattr(client.connection, "force_connect", forbidden)
    client.make_query_settings({})
    return client


def _config(**settings):
    return SimpleNamespace(backend="ch", driver="native", settings=settings)


def test_checkpoint_ignores_previous_metadata_query_codec_options(monkeypatch):
    monkeypatch.setenv("TZ", "Europe/Berlin")
    settings = {
        "strings_encoding": "cp1251",
        "allow_experimental_object_type": True,
        "max_query_size": 262144,
    }
    client = _client(monkeypatch, **settings)
    config = _config(**settings)
    cache = {"native_decoded_replay": True}
    schema = {"payload": "JSON(max_dynamic_paths=0)"}
    first = bind_native_text_context(cache, config, client, schema, source_types=schema)
    client.make_query_settings(
        {
            "strings_as_bytes": True,
            "strings_encoding": "utf-8",
            "result_overflow_mode": "throw",
            "allow_experimental_object_type": False,
            "use_client_time_zone": True,
            "max_query_size": 1024,
        }
    )
    second = bind_native_text_context(cache, config, client, schema, source_types=schema)
    assert second == first
    assert first["strings_as_bytes"] is False
    assert first["strings_encoding"] == "cp1251"
    assert first["named_tuples_as_map"] is True
    assert first["native_json_naive_timezone"] == "UTC"
    assert first["native_json_naive_timezone_mode"] == "pytz"
    assert first["max_query_size"] == 262144
    # Capturing policy neither overwrites the old probe nor submits a new query.
    assert client.connection.context.client_settings["strings_as_bytes"] is True
    assert client.connection.context.settings["max_query_size"] == 1024


@pytest.mark.parametrize(
    ("setting", "value"), [("strings_encoding", "ascii"), ("strings_as_bytes", True)]
)
def test_changed_native_source_defaults_still_invalidate_checkpoint(monkeypatch, setting, value):
    client = _client(monkeypatch)
    cache = {}
    schema = {"payload": "JSON"}
    first = bind_native_text_context(cache, _config(), client, schema, source_types=schema)
    client.client_settings[setting] = value
    with pytest.raises(InvalidSqlInputError, match="Source text encoding context differs"):
        bind_native_text_context(cache, _config(), client, schema, source_types=schema)
    assert cache["native_text_context"] == first


def test_changed_native_server_defaults_still_invalidate_checkpoint(monkeypatch):
    monkeypatch.setenv("TZ", "Europe/Berlin")
    client = _client(monkeypatch)
    cache = {}
    schema = {"payload": "JSON"}
    bind_native_text_context(cache, _config(), client, schema, source_types=schema)
    client.settings["use_client_time_zone"] = True
    with pytest.raises(InvalidSqlInputError, match="Source text encoding context differs"):
        bind_native_text_context(cache, _config(), client, schema, source_types=schema)


def test_native_writer_receipts_follow_actual_default_not_config_or_last_query(monkeypatch):
    client = _client(monkeypatch, strings_encoding="cp1251")
    client.make_query_settings({"strings_encoding": "utf-8"})
    config = _config(strings_encoding="utf-8")
    assert (
        capture_json_writer_metadata("native", client, config)["json_writer_encoding"] == "cp1251"
    )
    assert (
        capture_target_string_metadata("native", client, config)["target_strings_encoding"]
        == "cp1251"
    )
    client.client_settings["strings_encoding"] = "ascii"
    client.make_query_settings({})
    assert (
        capture_json_writer_metadata("native", client, config)["json_writer_encoding"]
        == client.connection.context.client_settings["strings_encoding"]
        == "ascii"
    )


def test_changed_independent_native_writer_defaults_still_invalidate_checkpoint(monkeypatch):
    source = _client(monkeypatch)
    target = _client(monkeypatch, strings_encoding="cp1251")
    cache = {"native_decoded_replay": True}
    schema = {"payload": "JSON"}
    options = {"source_types": schema, "target_config": _config(), "target_connection": target}
    first = bind_native_text_context(cache, _config(), source, schema, **options)
    assert first["json_writer_encoding"] == "cp1251"
    target.client_settings["strings_encoding"] = "ascii"
    with pytest.raises(
        InvalidSqlInputError, match="Destination JSON writer encoding context differs"
    ):
        bind_native_text_context(cache, _config(), source, schema, **options)
    assert cache["native_text_context"] == first
