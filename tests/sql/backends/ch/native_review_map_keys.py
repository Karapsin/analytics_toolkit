"""Direct exact Map carriers can be hashable OrderedMapPairs tuple keys."""

from __future__ import annotations

import json
import struct

from analytics_toolkit.sql.backends.ch.native_codec import read_column
from analytics_toolkit.sql.backends.ch.native_text_encoding import _Encoder, native_text_expression
from analytics_toolkit.sql.backends.ch.native_text_key_context import (
    key_hashable_condition,
    key_identity_expression,
)
from analytics_toolkit.sql.backends.type_resolution import ResolvedColumn
from analytics_toolkit.sql.core.exact_values import OrderedMapPairs

from tests.sql.backends.ch._support.exact_transport import BinaryNativeSource, native_context
from tests.sql.backends.ch.native_text_opaque import OpaqueExpressionEngine


def test_nested_repeated_map_keys_use_real_hashable_ordered_pair_carrier():
    native = "Map(Tuple(Map(Int64, Int64)), String)"
    wire = struct.pack("<QQqqqq", 1, 2, 1, 1, 10, 20) + b"\x01x"
    carrier = read_column(native_context(), native, 1, BinaryNativeSource(wire))[0]
    inner = OrderedMapPairs(((1, 10), (1, 20)))
    assert carrier == {(inner,): "x"}
    assert isinstance(next(iter(carrier))[0], OrderedMapPairs)
    assert isinstance(hash(next(iter(carrier))), int)
    mapping = ResolvedColumn("String", target_backend="ch", source_type=native, source_backend="ch")
    expression = native_text_expression("payload", native, context={"driver": "native"})
    assert expression is not None
    assert OpaqueExpressionEngine(carrier).run(expression) == mapping.convert(carrier)
    assert json.loads(mapping.convert(carrier))["value"][0] == "map"


def test_ordered_pair_key_identity_matches_an_equal_plain_tuple():
    value = OrderedMapPairs(((1, 10), (1, 20)))
    left, right = _Encoder({"driver": "native"}), _Encoder({"driver": "native"})
    map_identity = key_identity_expression("payload", "Map(Int64, Int64)", left, numeric=True)
    tuple_identity = key_identity_expression(
        "payload", "Tuple(Tuple(Int64, Int64), Tuple(Int64, Int64))", right, numeric=True
    )
    assert map_identity is not None
    assert tuple_identity is not None
    assert OpaqueExpressionEngine(value).run(left.finish(map_identity)) == OpaqueExpressionEngine(
        tuple(value)
    ).run(right.finish(tuple_identity))
    condition = key_hashable_condition(
        "payload", "Map(Int64, Int64)", _Encoder({"driver": "native"})
    )
    assert OpaqueExpressionEngine(value).run(condition) is True
    assert OpaqueExpressionEngine({1: 10}).run(condition) is False
