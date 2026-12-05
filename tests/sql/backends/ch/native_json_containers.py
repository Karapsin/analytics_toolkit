"""Native JSON tuples become lists only when their runtime descendants contain dicts."""

from __future__ import annotations

import struct

import pytest
from analytics_toolkit.sql.backends.ch.native_codec import read_column
from analytics_toolkit.sql.backends.ch.native_text_encoding import native_text_expression
from analytics_toolkit.sql.backends.type_resolution import resolve_profile
from analytics_toolkit.sql.backends.value_profiles import ColumnProfile
from analytics_toolkit.sql.core.exact_values import encode_value

from tests.sql.backends.ch._support.exact_transport import native_context
from tests.sql.backends.ch.native_text_opaque import (
    NativeJSONBuffer,
    OpaqueExpressionEngine,
    StoredVariant,
    _native_json_wire,
)


@pytest.mark.parametrize(
    ("member", "wire_value", "database_value", "expected_tag"),
    [
        (
            "Tuple(Map(String, Int64), Int64)",
            struct.pack("<Q", 1) + b"\x01x" + struct.pack("<qq", 7, 8),
            ({"x": 7}, 8),
            "array",
        ),
        ("Tuple(Array(Map(String, Int64)), Int64)", struct.pack("<Qq", 0, 8), ([], 8), "tuple"),
        (
            "Tuple(Array(Map(String, Int64)), Int64)",
            struct.pack("<QQq", 1, 0, 8),
            ([{}], 8),
            "array",
        ),
    ],
)
def test_native_json_tuple_normalization_matches_actual_source_dict_presence(
    member, wire_value, database_value, expected_tag
):
    wire = _native_json_wire(
        ("z", 0), ("marker", 0), dynamic_type=member, dynamic_payload=wire_value, discriminator=1
    )
    carrier = read_column(native_context(), "JSON", 1, NativeJSONBuffer(wire))[0]
    assert encode_value(carrier["z"])[0] == expected_tag
    profile = ColumnProfile(native_type="JSON", source_backend="ch")
    profile.add(carrier)
    mapping = resolve_profile(
        profile, "ch", source_type="JSON", source_backend="ch", authoritative_type="String"
    )
    context = {
        "driver": "native",
        "json_paths": {("payload",): {"z": (member,), "marker": ("Int64",)}},
    }
    expression = native_text_expression("payload", "JSON", context=context)
    assert expression is not None
    stored = {"z": StoredVariant(member, database_value), "marker": StoredVariant("Int64", 0)}
    assert OpaqueExpressionEngine(stored).run(expression) == mapping.convert(
        dict(sorted(carrier.items()))
    )
