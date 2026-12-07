"""Release regressions for TZif resource loading and timezone certification errors."""

from __future__ import annotations

import datetime as dt
from io import BytesIO
from types import SimpleNamespace

import pytest
from analytics_toolkit.sql.backends.ch import native_json_timezone_descriptor as metadata
from analytics_toolkit.sql.connection.errors import InvalidSqlInputError
from analytics_toolkit.sql.core.temporal_zones import canonical_named_zone


def test_tzif_resource_loader_handles_absent_system_zoneinfo_modules(monkeypatch):
    calls = []
    expected = b"timezone-resource"

    def load(name):
        calls.append(name)
        if name == "zoneinfo._tzpath":
            raise ImportError(name)
        if name == "backports.zoneinfo._tzpath":
            return SimpleNamespace(find_tzfile=lambda _name: None)
        assert name == "backports.zoneinfo._common"
        return SimpleNamespace(load_tzdata=lambda _name: BytesIO(expected))

    monkeypatch.setattr(metadata, "import_module", load)
    assert metadata._tzif_bytes("Europe/Berlin") == expected
    assert calls == ["zoneinfo._tzpath", "backports.zoneinfo._tzpath", "backports.zoneinfo._common"]


def test_timezone_validation_skips_unrepresentable_datetime_edges(monkeypatch):
    edge = -62135596800
    monkeypatch.setattr(metadata, "_rule_probes", lambda _parsed: {edge})
    zone = dt.timezone(-dt.timedelta(hours=1))
    assert metadata._matches_installed_rules(zone, zone) is True


def test_timezone_validation_rejects_fromutc_fold_disagreement(monkeypatch):
    class WrongFold(dt.tzinfo):
        def utcoffset(self, _value):
            return dt.timedelta(0)

        def dst(self, _value):
            return dt.timedelta(0)

        def tzname(self, _value):
            return "UTC"

        def fromutc(self, value):
            return value.replace(fold=1)

    monkeypatch.setattr(metadata, "_rule_probes", lambda _parsed: {0})
    assert metadata._matches_installed_rules(WrongFold(), dt.timezone.utc) is False


def test_timezone_binding_rejects_concurrent_public_zone_replacement(monkeypatch):
    first = canonical_named_zone("UTC")
    replacement = dt.timezone(dt.timedelta(seconds=1))
    selected = iter([first, replacement])
    monkeypatch.setattr(metadata, "canonical_named_zone", lambda _name: next(selected))
    with pytest.raises(InvalidSqlInputError, match="Canonical timezone rules changed"):
        metadata.canonical_timezone_rule_identity("UTC")


def test_unreadable_tzif_resource_fails_before_certifying_timezone(monkeypatch):
    original = OSError("TZif resource unavailable")

    def unavailable(_name):
        raise original

    monkeypatch.setattr(metadata, "_tzif_bytes", unavailable)
    with pytest.raises(InvalidSqlInputError, match="Canonical timezone rules changed") as caught:
        metadata.canonical_timezone_rule_identity("UTC")
    assert caught.value.__cause__ is original
