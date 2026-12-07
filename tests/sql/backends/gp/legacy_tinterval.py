"""Document actual legacy GP TINTERVAL carriers without a database connection."""

from __future__ import annotations

import datetime as dt

import pytest
from analytics_toolkit.sql.core.exact_values import typed_text
from psycopg2 import extensions


@pytest.mark.parametrize("wire", ['["Undefined Range"]', '["-infinity" "infinity"]'])
def test_legacy_tinterval_builtin_caster_has_a_supported_timedelta_carrier(wire):
    # The built-in C interval caster reads only its cursor's caster field, not
    # a connection. Allocate a real cursor object without connecting anywhere.
    cursor = extensions.cursor.__new__(extensions.cursor)
    value = extensions.string_types[704](wire, cursor)
    assert value == dt.timedelta(0)
    assert typed_text(value, source_type="704") == (
        '{"v":1,"backend":"","type":"704","value":["timedelta",0,0,0]}'
    )


def test_legacy_tinterval_finite_iso_output_overflows_the_old_interval_parser():
    cursor = extensions.cursor.__new__(extensions.cursor)
    with pytest.raises(OverflowError, match="interval component too big"):
        extensions.string_types[704](
            '["2024-01-01 00:00:00+00" "2024-01-02 00:00:00+00"]',
            cursor,
        )
