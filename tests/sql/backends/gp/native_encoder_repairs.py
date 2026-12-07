"""Native GP encoding keeps decoder identity, SQL binding and physical array order."""

from __future__ import annotations

import datetime as dt
import json

import pytest
from analytics_toolkit.sql.backends.gp.native_copy_metadata import source_checkpoint_declarations
from analytics_toolkit.sql.backends.gp.native_source_decoders import capture_source_decoders
from analytics_toolkit.sql.backends.gp.native_text_encoding import native_text_expression
from analytics_toolkit.sql.backends.gp.source_arrays import decode_array_text
from analytics_toolkit.sql.backends.native_scalars import ExactArray
from analytics_toolkit.sql.connection.errors import InvalidSqlInputError
from analytics_toolkit.sql.core.exact_values import encode_value
from psycopg2 import extensions
from sqlglot import exp, parse_one
from zoneinfo import ZoneInfo

from tests.sql.backends.gp.native_copy_metadata import MetadataConnection as DeclarationConnection
from tests.sql.backends.gp.native_source_decoders import MetadataConnection, _custom
from tests.sql.backends.gp.native_text_encoding import NativeTextEngine


def test_bpchar_uses_its_own_decoder_not_the_varchar_oid(monkeypatch):
    monkeypatch.setitem(extensions.string_types, 1043, _custom(1043)[0])
    assert capture_source_decoders(MetadataConnection(), ["bpchar"]) == (
        ("effective", 1042, "STRING"),
    )
    monkeypatch.setitem(extensions.string_types, 1042, _custom(1042)[0])
    with pytest.raises(InvalidSqlInputError, match="OID 1042"):
        capture_source_decoders(MetadataConnection(), ["bpchar"])


def test_declaration_metadata_rejects_a_custom_text_decoder_before_query(monkeypatch):
    monkeypatch.setitem(extensions.string_types, 25, _custom(25)[0])
    connection = DeclarationConnection(("public.domain",))
    with pytest.raises(InvalidSqlInputError, match="OID 25"):
        source_checkpoint_declarations(connection, {"value": "90001"})
    assert connection.calls == []


@pytest.mark.parametrize(
    ("column", "native", "value"),
    [
        ("_atk_i1", "INTEGER[]", ExactArray((30, 10, 20), (3,), (-2,))),
        (
            "_atk_plain_i1",
            "MACADDR[]",
            ExactArray(("08:00:2b:01:02:03", "08:00:2b:01:02:04"), (2,), (1,)),
        ),
    ],
)
def test_generated_subscripts_do_not_shadow_source_columns(column, native, value):
    engine = NativeTextEngine(value)
    try:
        expression = native_text_expression(exp.to_identifier(column, quoted=True).sql(), native)
        actual = json.loads(engine._execute(expression, column_name=column))
        if native == "INTEGER[]":
            assert actual["value"][1] == [["int", "30"], ["int", "10"], ["int", "20"]]
            assert actual["value"][3] == [-2]
        else:
            assert actual["value"][1] == [["str", item] for item in value.values]
    finally:
        engine.close()


@pytest.mark.parametrize(
    ("value", "wire"),
    [
        ("\u2003value\u2003", "{\u2003value\u2003}"),
        ("\u2003NULL\u2003", "{\u2003NULL\u2003}"),
        ("\u2003two words\u2003", '{"\u2003two words\u2003"}'),
    ],
)
def test_unquoted_array_tokens_follow_the_existing_unicode_strip_decoder(value, wire):
    expected = decode_array_text(wire, lambda token: token)
    engine = NativeTextEngine(ExactArray((value,), (1,), (1,)))
    try:
        actual = json.loads(engine.execute("TEXT[]"))["value"][1]
        assert actual == [["null"] if item is None else ["str", item] for item in expected.values]
    finally:
        engine.close()


def test_gp6_microsecond_modulo_uses_an_integer_operand():
    expression = native_text_expression('"payload"', "TIMESTAMP(6)[]")
    tree = parse_one(expression, read="postgres")
    operands = [node.this for node in tree.find_all(exp.Mod) if node.this.find(exp.Extract)]
    assert operands
    assert all(isinstance(operand, exp.Cast) for operand in operands)


def test_date_formatter_selects_the_timezone_free_overload():
    expression = native_text_expression('"payload"', "DATE")
    tree = parse_one(expression, read="postgres")
    functions = [node for node in tree.find_all(exp.Anonymous) if node.name.lower() == "to_char"]
    assert len(functions) == 1
    assert isinstance(functions[0].expressions[0], exp.Cast)
    engine = NativeTextEngine(dt.date(2011, 12, 30))
    try:
        assert engine.execute("DATE") == "2011-12-30"
    finally:
        engine.close()


def test_codec_builtins_are_bound_to_pg_catalog():
    tree = parse_one(native_text_expression('"payload"', "DOUBLE PRECISION[]"), read="postgres")
    calls = [
        node
        for node in tree.find_all(exp.Anonymous)
        if node.name.lower() in {"to_json", "float8send", "encode", "get_byte"}
    ]
    assert calls
    assert all(
        isinstance(node.parent, exp.Dot) and node.parent.this.name == "pg_catalog" for node in calls
    )


def test_timestamp_array_uses_source_statement_timezone_after_commit():
    instants = (
        dt.datetime(2024, 11, 3, 5, 30, tzinfo=dt.timezone.utc),
        dt.datetime(2024, 11, 3, 6, 30, tzinfo=dt.timezone.utc),
    )
    source = ExactArray(instants, (2,), (1,))
    local = tuple(value.astimezone(ZoneInfo("America/New_York")) for value in instants)
    expected = ExactArray(
        tuple(value.replace(tzinfo=dt.timezone(value.utcoffset()), fold=0) for value in local),
        (2,),
        (1,),
    )
    engine = NativeTextEngine(source)
    try:
        actual = json.loads(engine.execute("TIMESTAMPTZ[]", source_timezone="America/New_York"))
        assert actual["value"] == encode_value(expected)
    finally:
        engine.close()
