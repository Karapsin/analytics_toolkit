"""Legacy Object replay follows its real Tuple decoder and JSON text writer."""

from __future__ import annotations

import json
from io import BytesIO
from types import SimpleNamespace

import pytest
from analytics_toolkit.sql.backends.ch.insert import normalize_typed_row
from analytics_toolkit.sql.backends.ch.native_codec import read_column
from analytics_toolkit.sql.backends.ch.native_json_replay import native_json_replay_expression
from analytics_toolkit.sql.backends.ch.native_text_encoding import native_text_expression
from analytics_toolkit.sql.backends.type_resolution import ResolvedColumn
from clickhouse_driver.bufferedwriter import BufferedSocketWriter
from clickhouse_driver.columns.service import get_column_by_spec
from clickhouse_driver.writer import write_binary_str, write_binary_uint8
from sqlglot import exp

from tests.sql.backends.ch._support.exact_transport import BinaryNativeSource, native_context
from tests.sql.backends.ch.native_json_replay import ReplayEngine
from tests.sql.backends.ch.native_text_opaque import OpaqueExpressionEngine


class LegacyEngine(ReplayEngine):
    def evaluate(self, node, environment):
        string_cast = getattr(exp, "CastToStrType", None)
        if (string_cast is not None and isinstance(node, string_cast)) or (
            isinstance(node, exp.Cast) and "Object" in node.args["to"].sql(dialect="clickhouse")
        ):
            return json.loads(self.evaluate(node.this, environment))
        return super().evaluate(node, environment)


def legacy_source(*, mapping):
    context = native_context()
    context.settings = {**context.settings, "allow_experimental_object_type": mapping}
    spec = "Tuple(`a.b` Int64, n Nullable(Int64), s String)"
    chunks = []
    output = BufferedSocketWriter(SimpleNamespace(sendall=chunks.append), 1024)
    get_column_by_spec(spec, {"context": context}).write_data([(7, None, "x")], output)
    output.flush()
    prefix = BytesIO()
    write_binary_uint8(0, prefix)
    write_binary_str(spec, prefix)
    prefix.write(b"".join(chunks))
    source = read_column(context, "Object('json')", 1, BinaryNativeSource(prefix.getvalue()))[0]
    assert source == ({"`a.b`": 7, "n": None, "s": "x"} if mapping else (7, None, "x"))
    return source


def context(mapping):
    return {
        "driver": "native",
        "named_tuples_as_map": mapping,
        "native_decoded_replay": True,
        "json_writer_serializer": "native_v2",
        "json_paths": {
            ("payload",): {
                "`a.b`": ("Int64",),
                "n": ("Nullable(Int64)",),
                "s": ("String",),
            }
        },
    }


def test_legacy_object_replay_preserves_dictionary_nulls_and_literal_dotted_keys():
    carrier = legacy_source(mapping=True)
    prepared = normalize_typed_row(
        ("payload",), (carrier,), {"payload": "Object('json')"}, native_transport=True
    )[0]
    expression = native_json_replay_expression(
        "payload", "Object('json')", "Object('json')", context=context(True)
    )
    assert expression is not None
    assert "JSONAllPaths" not in expression
    assert LegacyEngine({key.strip("`"): value for key, value in carrier.items()}).run(
        expression
    ) == json.loads(prepared)


@pytest.mark.parametrize("mapping", [False, True])
def test_legacy_object_tagged_text_matches_real_selected_tuple_carrier(mapping):
    carrier = legacy_source(mapping=mapping)
    expected = ResolvedColumn(
        "String", target_backend="ch", source_type="Object('json')", source_backend="ch"
    ).convert(carrier)
    expression = native_text_expression("payload", "Object('json')", context=context(mapping))
    assert expression is not None
    assert "JSONAllPaths" not in expression
    stored = (
        {key.strip("`"): value for key, value in carrier.items()}
        if mapping
        else dict(zip(("a.b", "n", "s"), carrier))
    )
    assert OpaqueExpressionEngine(stored).run(expression) == expected
