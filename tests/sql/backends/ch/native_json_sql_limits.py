"""Wide native JSON temporal projection stays within unchanged engine SQL budgets."""

from __future__ import annotations

import struct

import pytest
from analytics_toolkit.sql.backends.calendar_ticks import days_from_civil
from analytics_toolkit.sql.backends.ch.native_codec import read_column
from analytics_toolkit.sql.backends.ch.native_json_timezone import pytz_transition_metadata
from analytics_toolkit.sql.backends.ch.native_text_encoding import native_text_expression
from analytics_toolkit.sql.backends.type_resolution import resolve_profile
from analytics_toolkit.sql.backends.value_profiles import ColumnProfile
from analytics_toolkit.sql.core.exact_values import ExactTemporal
from sqlglot import exp

from tests.sql.backends.ch._support.exact_transport import native_context
from tests.sql.backends.ch.native_json_temporal_source import NativeJsonTemporalEngine
from tests.sql.backends.ch.native_text_opaque import NativeJSONBuffer, StoredVariant


class ScopeCheckingEngine(NativeJsonTemporalEngine):
    def __init__(self, value):
        super().__init__(value)
        self.bound_names = set()

    def evaluate(self, node, environment):
        if isinstance(node, exp.Lambda):
            self.bound_names.update(identifier.name.casefold() for identifier in node.expressions)
        return super().evaluate(node, environment)


_NATIVE = "DateTime64(9, 'Europe/Berlin')"
_ZONE = "Europe/Berlin"


def _string(value):
    raw = value.encode()
    assert len(raw) < 128
    return bytes([len(raw)]) + raw


def _wide_source_wire(ticks):
    names = [f"field{index}" for index in range(len(ticks))]
    prefix = struct.pack("<Q", 2) + bytes([len(names)])
    prefix += b"".join(_string(name) for name in names)
    state = struct.pack("<Q", 2) + b"\x01" + _string(_NATIVE) + struct.pack("<Q", 0)
    prefix += state * len(names)
    values = b"".join(b"\x00" + struct.pack("<q", value) for value in ticks)
    return prefix + values + struct.pack("<Q", 0)


@pytest.mark.parametrize("column", ["payload", "_atk_text_1", "_ATK_TEXT_1"])
def test_six_json_timestamp_fields_share_metadata_and_preserve_actual_source_values(column):
    specifications = [
        ((2024, 3, 31), 3600, -1),
        ((2024, 10, 27), 5400, 0),
        ((1900, 1, 1), 0, 0),
        ((2040, 7, 1), 43200, 0),
        ((2020, 1, 1), 0, 0),
        ((1970, 1, 1), 0, -1001),
    ]
    ticks = [
        (days_from_civil(*day) * 86400 + seconds) * 10**9 + fraction
        for day, seconds, fraction in specifications
    ]
    source = read_column(native_context(), "JSON", 1, NativeJSONBuffer(_wide_source_wire(ticks)))[0]
    profile = ColumnProfile(native_type="JSON", source_backend="ch")
    profile.add(source)
    mapping = resolve_profile(
        profile, "ch", source_type="JSON", source_backend="ch", authoritative_type="String"
    )
    names = [f"field{index}" for index in range(len(ticks))]
    context = {"driver": "native", "json_paths": {(column,): dict.fromkeys(names, (_NATIVE,))}}
    expression = native_text_expression(f"`{column}`", "JSON", context=context)
    assert expression is not None
    assert len(expression.encode()) < 262144
    first = pytz_transition_metadata(_ZONE)[0]
    literal = f"tuple(toInt64({first[0]}), toInt32({first[1]}))"
    assert expression.count(literal) == 1
    stored = {
        name: StoredVariant(_NATIVE, ExactTemporal(value, 9, _ZONE))
        for name, value in zip(names, ticks)
    }
    engine = ScopeCheckingEngine(stored)
    engine.environment = {column: stored}
    assert engine.run(expression) == mapping.convert(dict(sorted(source.items())))
    # Semantic equality above is accompanied by a direct lexical capture check.
    assert column.casefold() not in engine.bound_names
