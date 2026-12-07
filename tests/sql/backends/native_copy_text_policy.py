"""Native text proofs follow decoded profiles before the actual target writer."""

from __future__ import annotations

from io import BytesIO
from types import SimpleNamespace

import pytest
from analytics_toolkit.sql.backends.ch.native_codec import read_column
from analytics_toolkit.sql.backends.native_copy_validation import validate_native_copy
from analytics_toolkit.sql.backends.type_resolution import ColumnProfile, resolve_profile
from analytics_toolkit.sql.connection.errors import InvalidSqlInputError
from clickhouse_driver.bufferedreader import BufferedSocketReader
from clickhouse_driver.bufferedwriter import BufferedSocketWriter
from clickhouse_driver.columns.service import write_column
from sqlglot import exp, parse_one

from tests.sql.backends.ch._support.exact_transport import native_context
from tests.sql.backends.ch._support.native_text_engine import NativeTextEngine


class TextProofEngine(NativeTextEngine):
    def __init__(self, value):
        super().__init__(value)
        self.queries = []

    def evaluate(self, node, environment):
        def evaluate(item):
            return self.evaluate(item, environment)

        if isinstance(node, exp.Case):
            return self.case(node, environment)
        if isinstance(node, exp.Is) and isinstance(node.expression, exp.Null):
            return evaluate(node.this) is None
        if isinstance(node, exp.And):
            return evaluate(node.this) and evaluate(node.expression)
        if isinstance(node, exp.Or):
            return evaluate(node.this) or evaluate(node.expression)
        if isinstance(node, exp.Length):
            value = evaluate(node.this)
            return len(value.encode("utf-8") if isinstance(value, str) else value)
        return super().evaluate(node, environment)

    def case(self, node, environment):
        for branch in node.args["ifs"]:
            if self.evaluate(branch.this, environment):
                return self.evaluate(branch.args["true"], environment)
        return self.evaluate(node.args["default"], environment)

    def count_source_rows(self, connection, query, **kwargs):
        assert connection is self
        self.queries.append(query)
        predicate = parse_one(query, read="clickhouse").args["where"].this
        return int(bool(self.evaluate(predicate, self.environment)))

    def adapter(self):
        return SimpleNamespace(
            backend="ch",
            quote_identifier=lambda name: f'"{name}"',
            count_source_rows=self.count_source_rows,
        )


def _legacy_assignment(raw, source_type, target_type, *, encoding="cp1251", bytes_mode=False):
    codec = native_context()
    codec.client_settings = {
        **codec.client_settings,
        "strings_encoding": encoding,
        "strings_as_bytes": bytes_mode,
    }
    wire = bytes([len(raw)]) + raw if source_type == "String" else raw
    stream = BytesIO(wire)
    reader = BufferedSocketReader(SimpleNamespace(recv_into=stream.readinto), 256)
    carrier = read_column(codec, source_type, 1, reader)[0]
    profile = ColumnProfile(native_type=source_type, source_backend="ch")
    profile.add(carrier)
    mapping = resolve_profile(
        profile,
        "ch",
        source_type=source_type,
        source_backend="ch",
        authoritative_type=target_type,
    )
    output = BytesIO()
    writer = BufferedSocketWriter(SimpleNamespace(sendall=output.write), 256)
    writer_type = target_type if target_type.startswith("FixedString") else "String"
    write_column(codec, "payload", writer_type, [mapping.convert(carrier)], writer)
    writer.flush()
    return carrier, profile, output.getvalue()


def test_cp1251_old_profile_width_precedes_actual_native_fixed_string_writer():
    carrier, profile, wire = _legacy_assignment(b"\xe0\xe1", "String", "FixedString(4)")
    assert carrier == "\u0430\u0431"
    assert profile.maximum_byte_length == 4
    assert wire == b"\xe0\xe1\x00\x00"
    with pytest.raises(ValueError, match="FixedString"):
        _legacy_assignment(b"\xe0\xe1", "String", "FixedString(3)")


@pytest.mark.parametrize(
    ("source", "raw", "target", "encoding", "bytes_mode"),
    [
        ("String", b"\xe0\xe1", "FixedString(4)", "cp1251", False),
        ("FixedString(4)", b"\xe0\xe1\x00\x00", "FixedString(4)", "cp1251", False),
        ("String", b"\x98", "FixedString(1)", "cp1251", False),
        ("String", b"\xd0\x98", "FixedString(2)", "cp1251", False),
        ("String", b"\xe0\xe1", "FixedString(2)", "cp1251", True),
        ("String", b"\xff", "FixedString(1)", "utf-8", False),
    ],
)
def test_fixed_string_native_proof_accepts_the_same_decoded_carrier_as_old_authority(
    source, raw, target, encoding, bytes_mode
):
    carrier, _profile, wire = _legacy_assignment(
        raw, source, target, encoding=encoding, bytes_mode=bytes_mode
    )
    expected = carrier.encode(encoding) if isinstance(carrier, str) else carrier
    assert wire == expected.ljust(int(target[len("FixedString(") : -1]), b"\0")
    engine = TextProofEngine(raw)
    validate_native_copy(
        engine.adapter(),
        engine,
        "checkpoint",
        {"payload": source},
        {"payload": target},
        context={"driver": "native", "strings_encoding": encoding, "strings_as_bytes": bytes_mode},
    )
    assert engine.queries


@pytest.mark.parametrize("target", ["FixedString(3)", "VARCHAR(1)", "CHAR(1)"])
def test_native_cp1251_proof_rejects_width_the_old_unicode_profile_rejected(target):
    with pytest.raises(ValueError, match=r"(?:FixedString|text length)"):
        _legacy_assignment(b"\xe0\xe1", "String", target)
    engine = TextProofEngine(b"\xe0\xe1")
    with pytest.raises(InvalidSqlInputError, match="not lossless"):
        validate_native_copy(
            engine.adapter(),
            engine,
            "checkpoint",
            {"payload": "String"},
            {"payload": target},
            context={"driver": "native", "strings_encoding": "cp1251"},
        )


@pytest.mark.parametrize("target", ["VARCHAR(2)", "CHAR(2)"])
def test_native_cp1251_character_width_matches_old_profile_instead_of_stored_byte_count(target):
    carrier, profile, wire = _legacy_assignment(b"\xe0\xe1", "String", target)
    assert carrier == "\u0430\u0431"
    assert profile.maximum_text_length == 2
    assert wire == b"\x02\xe0\xe1"
    engine = TextProofEngine(b"\xe0\xe1")
    validate_native_copy(
        engine.adapter(),
        engine,
        "checkpoint",
        {"payload": "String"},
        {"payload": target},
        context={"driver": "native", "strings_encoding": "cp1251"},
    )
