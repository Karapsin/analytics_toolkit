"""Release regressions for native writer receipts and fail-closed JSON replay."""

from __future__ import annotations

import importlib
import json
from types import SimpleNamespace

import pytest
from analytics_toolkit.sql.backends.ch.native_json_replay import (
    _scalar,
    capture_json_writer_metadata,
    capture_target_string_metadata,
    native_json_replay_expression,
)
from analytics_toolkit.sql.backends.ch.native_text_encoding import _Encoder
from analytics_toolkit.sql.connection.errors import InvalidSqlInputError
from sqlglot import parse_one

from tests.sql.backends.ch.native_json_replay import ReplayEngine


@pytest.mark.parametrize("has_client", [False, True])
def test_native_writer_receipts_use_effective_destination_encoding(has_client):
    config = SimpleNamespace(settings={"strings_encoding": "cp1251"})
    client = (
        SimpleNamespace(
            _target=SimpleNamespace(
                context=SimpleNamespace(client_settings={"strings_encoding": "ascii"})
            )
        )
        if has_client
        else None
    )
    expected = "ascii" if has_client else "cp1251"
    assert capture_target_string_metadata("native", client, config) == {
        "target_driver": "native",
        "target_strings_encoding": expected,
    }
    assert capture_json_writer_metadata("native", client, config) == {
        "json_writer_serializer": "native_v2",
        "json_writer_format": "native",
        "json_writer_encoding": expected,
    }


def test_missing_http_json_codec_rejects_replay_instead_of_guessing_writer(monkeypatch):
    original = importlib.import_module

    def load(name, *args):
        if name == "clickhouse_connect.datatypes.dynamic":
            raise ImportError(name)
        return original(name, *args)

    monkeypatch.setattr(importlib, "import_module", load)
    assert capture_json_writer_metadata("http") == {
        "json_writer_serializer": "unsupported",
        "json_writer_format": "native",
    }


@pytest.mark.parametrize(("value", "expected"), [(None, "null"), (2**64 - 1, "-1")])
def test_nullable_signed_reader_format_is_applied_before_json_writer(value, expected):
    encoder = _Encoder({"driver": "http", "read_formats": {"uint64": "signed"}})
    expression = _scalar("payload", "Nullable(UInt64)", "python", encoder)
    assert expression is not None
    assert ReplayEngine(value).run(encoder.finish(expression)) == expected


def test_nullable_unsupported_json_child_cannot_be_certified():
    encoder = _Encoder({"driver": "http"})
    assert _scalar("payload", "Nullable(UUID)", "python", encoder) is None


def test_typed_json_unsupported_writer_requires_explicit_conversion():
    context = {
        "driver": "http",
        "native_decoded_replay": True,
        "json_writer_serializer": "python",
        "json_paths": {("payload",): {"id": ("UUID",)}},
    }
    with pytest.raises(InvalidSqlInputError, match="Typed JSON replay requires explicit SQL"):
        native_json_replay_expression("payload", "JSON(id UUID)", "JSON", context=context)


@pytest.mark.parametrize("value", [float("inf"), -float("inf")])
def test_legacy_json_writer_rejects_nonfinite_numbers(value):
    encoder = _Encoder({"driver": "http", "_native_legacy_json_writer": True})
    expression = _scalar("payload", "Float64", "python", encoder)
    with pytest.raises(ValueError, match="Legacy JSON rejects nonfinite"):
        ReplayEngine(value).run(encoder.finish(expression))


def test_legacy_positional_reader_cannot_silently_write_an_object():
    class LegacyGuardEngine(ReplayEngine):
        def function(self, name, values):
            if name == "tojsonstring":
                return json.dumps(values[0])
            return super().function(name, values)

    expression = native_json_replay_expression(
        "payload",
        "Object('json')",
        "Object('json')",
        context={"driver": "native", "native_decoded_replay": True, "named_tuples_as_map": False},
    )
    with pytest.raises(ValueError, match="Legacy Object decoder requires dictionary"):
        LegacyGuardEngine({"id": 1}).run(
            parse_one(expression, read="clickhouse").this.sql(dialect="clickhouse")
        )
