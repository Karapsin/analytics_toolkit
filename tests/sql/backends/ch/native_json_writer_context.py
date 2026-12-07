"""Freeze JSON writer metadata only on the historical decoded replay route."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from analytics_toolkit.sql.backends import native_text_context
from analytics_toolkit.sql.backends.ch import native_json_replay
from analytics_toolkit.sql.connection.errors import InvalidSqlInputError


@pytest.mark.parametrize("decoded", [False, True])
def test_writer_receipt_is_bound_only_for_decoded_paired_json(monkeypatch, decoded):
    config = SimpleNamespace(backend="ch", driver="http")
    cache = {"native_decoded_replay": decoded}
    metadata = {"json_writer_serializer": "python", "json_writer_format": "native"}
    called = []
    monkeypatch.setitem(native_text_context._CAPTURERS, "ch", lambda *a: {"driver": "http"})

    def capture(driver, *, connection=None, config=None):
        called.append(driver)
        return dict(metadata)

    monkeypatch.setattr(native_json_replay, "capture_json_writer_metadata", capture)
    context = native_text_context.bind_native_text_context(
        cache,
        config,
        object(),
        {"payload": "Array(JSON)"},
        source_types={"payload": "Array(JSON)"},
    )
    assert called == (["http"] if decoded else [])
    assert context == ({"driver": "http", **metadata} if decoded else {"driver": "http"})
    assert (
        native_text_context.bind_native_text_context(
            cache,
            config,
            object(),
            {"payload": "Array(JSON)"},
            source_types={"payload": "Array(JSON)"},
        )
        == context
    )
    metadata["json_writer_serializer"] = "orjson"
    if decoded:
        with pytest.raises(InvalidSqlInputError, match="encoding context differs"):
            native_text_context.bind_native_text_context(
                cache,
                config,
                object(),
                {"payload": "Array(JSON)"},
                source_types={"payload": "Array(JSON)"},
            )
    else:
        assert (
            native_text_context.bind_native_text_context(
                cache,
                config,
                object(),
                {"payload": "Array(JSON)"},
                source_types={"payload": "Array(JSON)"},
            )
            == context
        )
        assert called == []


def test_unpaired_json_source_does_not_capture_unused_writer_policy(monkeypatch):
    monkeypatch.setitem(native_text_context._CAPTURERS, "ch", lambda *a: {"driver": "http"})
    monkeypatch.setattr(
        native_json_replay,
        "capture_json_writer_metadata",
        lambda *a: pytest.fail("A text target never invokes the JSON writer"),
    )
    result = native_text_context.bind_native_text_context(
        {"native_decoded_replay": True},
        SimpleNamespace(backend="ch", driver="http"),
        object(),
        {"payload": "String"},
        source_types={"payload": "JSON"},
    )
    assert result == {"driver": "http", "target_driver": "http", "target_strings_encoding": "utf-8"}
