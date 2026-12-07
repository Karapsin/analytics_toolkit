"""Discarded setup pages bypass only exact returned-value conversion."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from analytics_toolkit.sql.backends.trino.exact_reads import _ExactCursor, _ExactReadError
from analytics_toolkit.sql.backends.trino.execution import _execute_and_consume


def test_discarded_pages_do_not_invoke_exact_decoders_and_final_reads_still_do():
    values = [[("unrepresentable timestamp",)], [("opaque map key",)], []]
    calls = []

    def execute(statement):
        calls.append(statement)

    def fetch(size):
        calls.append(size)
        return values.pop(0)

    cursor = _ExactCursor(SimpleNamespace(execute=execute, fetchmany=fetch))
    _execute_and_consume(cursor, "SELECT discarded_native_values")
    assert calls == ["SELECT discarded_native_values", 1000, 1000, 1000]
    assert cursor._mapper is None
    values.append([("still requires exact decoding",)])
    with pytest.raises(_ExactReadError, match="native result type signatures"):
        cursor.fetchmany(1000)
