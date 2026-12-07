"""Exact source arrays and nested cursor wrappers retain driver-local decoding."""

from __future__ import annotations

from datetime import date
from types import SimpleNamespace

import pytest
from analytics_toolkit.sql.backends.gp import source_codecs
from analytics_toolkit.sql.backends.gp.labeled_portal import _LabeledPortalCursor
from analytics_toolkit.sql.execution.metadata_cancellation import _MetadataConnection
from analytics_toolkit.sql.execution.observation import _ObservedConnection
from psycopg2 import extensions


def test_boolean_and_text_arrays_keep_sql_null_distinct_from_text():
    boolean = source_codecs._array_decoder(16)('{"t","f",NULL}', object())
    assert boolean.values == (True, False, None)
    text = source_codecs._array_decoder(25)('{"NULL",NULL,"plain text"}', object())
    assert text.values == ("NULL", None, "plain text")


def test_array_scalar_delegation_uses_the_real_driver_cursor_and_registered_type(monkeypatch):
    class DriverCursor:
        pass

    cursor = DriverCursor()
    calls = []

    def decode(value, selected):
        calls.append((value, selected))
        return date.fromisoformat(value)

    monkeypatch.setattr(extensions, "cursor", DriverCursor)
    monkeypatch.setattr(extensions, "string_types", {1082: decode})
    result = source_codecs._array_decoder(1082)('{"2026-01-01",NULL}', cursor)
    assert result.values == (date(2026, 1, 1), None)
    assert calls == [("2026-01-01", cursor)]


@pytest.mark.parametrize("labeled_outer", [False, True])
def test_exact_registration_unwraps_metadata_labeled_and_observed_cursors(
    monkeypatch, labeled_outer
):
    raw = object()
    observed = _ObservedConnection(raw, SimpleNamespace())
    wrapped = (
        _LabeledPortalCursor(_MetadataConnection(observed), raw, "/* label */")
        if labeled_outer
        else _MetadataConnection(_LabeledPortalCursor(observed, raw, "/* label */"))
    )
    registered = []
    monkeypatch.setattr(
        extensions, "register_type", lambda caster, target: registered.append((caster, target))
    )
    source_codecs.prepare_exact_source_cursor(object(), wrapped)
    assert registered
    assert all(target is raw for _caster, target in registered)
    assert {oid for caster, _target in registered for oid in caster.values} >= {
        114,
        3802,
        1083,
        1186,
        1700,
        700,
        701,
        1000,
        1182,
    }
