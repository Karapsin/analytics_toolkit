"""Execute generated GP exact-text SQL over primitive fake backend functions."""

from __future__ import annotations

import base64
import datetime as dt
import json
import re
import sqlite3
import struct
import uuid
from decimal import Decimal
from functools import lru_cache

import pytest
from analytics_toolkit.sql.backends.gp.native_text_encoding import (
    native_text_expression,
    source_carrier_type,
    validation_condition,
)
from analytics_toolkit.sql.backends.native_scalars import (
    ExactArray,
    ExactInterval,
    JsonDocument,
    NativeDecimalNaN,
    NativeFloatNaN,
)
from analytics_toolkit.sql.core.exact_values import decode_value, encode_value, typed_text
from sqlglot import exp, parse_one
from zoneinfo import ZoneInfo


class OrderedConcat:
    def __init__(self):
        self.rows = []
        self.separator = ""

    def step(self, value, separator, *ordering):
        if value is not None:
            self.separator = separator
            keys = tuple(
                -value if reverse else value
                for value, reverse in zip(ordering[::2], ordering[1::2])
            )
            self.rows.append((keys, value))

    def finalize(self):
        return self.separator.join(value for _keys, value in sorted(self.rows))


class NativeTextEngine:
    """Primitive GP binary/JSON/array functions, rather than an encoder mock."""

    def __init__(self, value):
        self.value = value
        self.connection = sqlite3.connect(":memory:")
        functions = {
            "to_json": (
                1,
                lambda value: json.dumps(value, ensure_ascii=False, separators=(",", ":")),
            ),
            "float8send": (1, self._send_float),
            "get_byte": (2, lambda value, index: value[index]),
            "native_div": (2, lambda left, right: left // right),
            "encode": (2, self._encode),
            "chr": (1, chr),
            "array_ndims": (1, lambda value: len(self._array(value).dimensions) or None),
            "native_array_length": (
                2,
                lambda value, rank: self._dimension(value, rank, lower=False),
            ),
            "array_lower": (2, lambda value, rank: self._dimension(value, rank, lower=True)),
            "native_subscript": (-1, self._subscript),
            "native_cast": (2, self._cast),
            "convert_from": (2, lambda value, _encoding: value.decode("utf-8")),
            "current_setting": (1, lambda _name: "UTF8"),
            "pg_column_size": (1, lambda value: None if value is None else 1),
            "bpcharsend": (1, lambda value: value.encode("utf-8")),
            "charsend": (1, lambda value: value.encode("utf-8") if value else b"\x00"),
            "lpad": (3, lambda value, size, fill: str(value).rjust(size, fill)[:size]),
            "native_extract": (2, self._extract),
            "native_to_char": (2, self._to_char),
            "native_zone": (2, self._utc),
            "native_timestamp_difference": (
                2,
                lambda left, right: (
                    dt.datetime.fromisoformat(left) - dt.datetime.fromisoformat(right)
                ).total_seconds(),
            ),
            "native_date_clock": (
                2,
                lambda day, clock: (
                    day + "T" + dt.time.fromisoformat(clock).replace(tzinfo=None).isoformat()
                ),
            ),
            "isfinite": (1, lambda value: value not in {"infinity", "-infinity"}),
            "regexp_replace": (
                3,
                lambda value, pattern, replacement: re.sub(pattern, replacement, value, count=1),
            ),
            "split_part": (
                3,
                lambda value, separator, index: [*value.split(separator), ""][index - 1],
            ),
        }
        for name, (arity, function) in functions.items():
            self.connection.create_function(name, arity, function)
        self.connection.create_function("btrim", 2, lambda value, chars: value.strip(chars))
        self.connection.create_function(
            "translate",
            3,
            lambda value, chars, _replacement: value.translate(str.maketrans("", "", chars)),
        )
        self.connection.create_aggregate("native_ordered_concat", -1, OrderedConcat)

    @staticmethod
    def _array(value):
        return decode_value(json.loads(value))

    def _dimension(self, value, rank, *, lower):
        if not value.startswith("["):
            return len(value.split()) if rank == 1 else None
        array = self._array(value)
        dimensions = array.lower_bounds if lower else array.dimensions
        return dimensions[rank - 1] if rank <= len(dimensions) else None

    def _subscript(self, value, *indexes):
        array = self._array(value)
        offset = 0
        for index, length, lower in zip(indexes, array.dimensions, array.lower_bounds):
            offset = offset * length + index - lower
        return self._bind(array.values[offset])

    @staticmethod
    def _send_float(value):
        return (
            bytes.fromhex(value[6:])
            if isinstance(value, str) and value.startswith("float:")
            else struct.pack(">d", float(value))
        )

    @staticmethod
    def _encode(value, encoding):
        return value.hex() if encoding == "hex" else base64.encodebytes(value).decode("ascii")

    @staticmethod
    def _cast(value, native):
        if value is None:
            return None
        if native.upper() in {"DOUBLE", "DOUBLE PRECISION", "REAL"}:
            return value
        if native.upper() == "TEXT":
            return str(value)
        if native.upper() in {"BIGINT", "INT", "INTEGER"}:
            return int(value)
        if native.upper().startswith("TIMESTAMP") and isinstance(value, str) and len(value) == 10:
            return value + "T00:00:00"
        return value

    @staticmethod
    def _bind(value):  # noqa: PLR0911 -- separate native primitive carrier bindings.
        if isinstance(value, ExactArray):
            return json.dumps(encode_value(value), ensure_ascii=False)
        if isinstance(value, float):
            return "float:" + struct.pack(">d", value).hex()
        if isinstance(value, Decimal):
            return format(value, "f")
        if isinstance(value, (dt.date, dt.time)):
            return value.isoformat()
        if isinstance(value, uuid.UUID):
            return str(value)
        if isinstance(value, ExactInterval):
            return "interval:" + json.dumps([value.months, value.days, value.microseconds])
        return value

    @staticmethod
    def _utc(value, zone):
        if value in {"infinity", "-infinity"}:
            return value
        parsed = dt.datetime.fromisoformat(value)
        if parsed.tzinfo is None:
            return parsed.replace(tzinfo=ZoneInfo(zone)).astimezone(dt.timezone.utc).isoformat()
        return parsed.astimezone(ZoneInfo(zone)).replace(tzinfo=None).isoformat()

    @staticmethod
    def _extract(field, value):
        if field == "EPOCH" and isinstance(value, (int, float)):
            return value
        if value in {"infinity", "-infinity"}:
            return 0
        if value.startswith("interval:"):
            return NativeTextEngine._interval_field(field, value)
        if field == "YEAR":
            year = int(re.match(r"[+-]?[0-9]+", value).group())
            return year if year > 0 else year - 1
        parsed = (
            dt.time.fromisoformat(value)
            if ":" in value and "T" not in value
            else dt.datetime.fromisoformat(value)
        )
        if field == "MICROSECONDS":
            return parsed.second * 1000000 + parsed.microsecond
        if field == "TIMEZONE":
            return int(parsed.utcoffset().total_seconds())
        raise AssertionError((field, value))

    @staticmethod
    def _interval_field(field, value):
        months, days, micros = json.loads(value[len("interval:") :])
        years = (1 if months >= 0 else -1) * (abs(months) // 12)
        hours = (1 if micros >= 0 else -1) * (abs(micros) // 3600000000)
        remaining = micros - hours * 3600000000
        minutes = (1 if remaining >= 0 else -1) * (abs(remaining) // 60000000)
        return {
            "YEAR": years,
            "MONTH": months - years * 12,
            "DAY": days,
            "HOUR": hours,
            "MINUTE": minutes,
            "MICROSECONDS": remaining - minutes * 60000000,
        }[field]

    @staticmethod
    def _to_char(value, pattern):
        parsed = dt.datetime.fromisoformat(value)
        pattern = pattern.replace('"', "")
        replacements = {
            "%Y": f"{parsed.year:04d}",
            "%m": f"{parsed.month:02d}",
            "%d": f"{parsed.day:02d}",
            "%H": f"{parsed.hour:02d}",
            "%M": f"{parsed.minute:02d}",
            "%S": f"{parsed.second:02d}",
            "%f": f"{parsed.microsecond:06d}",
        }
        for token, text in replacements.items():
            pattern = pattern.replace(token, text)
        return pattern

    @staticmethod
    def _calendar_node(node):
        if isinstance(node, exp.Extract):
            node.replace(
                exp.Anonymous(
                    this="native_extract",
                    expressions=[exp.Literal.string(node.this.this), node.expression.copy()],
                )
            )
        elif isinstance(node, exp.TimeToStr):
            node.replace(
                exp.Anonymous(
                    this="native_to_char",
                    expressions=[node.this.copy(), node.args["format"].copy()],
                )
            )
        elif isinstance(node, exp.AtTimeZone):
            node.replace(
                exp.Anonymous(
                    this="native_zone",
                    expressions=[node.this.copy(), node.args["zone"].copy()],
                )
            )
        elif isinstance(node, exp.Sub) and all(
            isinstance(item.unnest(), exp.Anonymous) and item.unnest().name == "native_zone"
            for item in (node.this, node.expression)
        ):
            node.replace(
                exp.Anonymous(
                    this="native_timestamp_difference",
                    expressions=[node.this.copy(), node.expression.copy()],
                )
            )
        elif (
            isinstance(node, exp.Add)
            and isinstance(node.this, exp.Anonymous)
            and node.this.name == "native_cast"
            and node.this.expressions[1].this == "DATE"
        ):
            node.replace(
                exp.Anonymous(
                    this="native_date_clock",
                    expressions=[node.this.copy(), node.expression.copy()],
                )
            )
        else:
            return False
        return True

    @staticmethod
    def _subscript_node(node):
        indexes = []
        base = node
        while isinstance(base, exp.Bracket):
            indexes[0:0] = list(base.expressions)
            base = base.this
        return exp.Anonymous(
            this="native_subscript",
            expressions=[base.copy(), *(item.copy() for item in indexes)],
        )

    @staticmethod
    def _primitive_node(node):
        if NativeTextEngine._calendar_node(node):
            return True
        if isinstance(node, exp.ByteString):
            # SQLGlot already decodes PostgreSQL E-string escapes on parsing.
            node.replace(exp.Literal.string(node.this))
        elif isinstance(node, exp.Cast):
            node.replace(
                exp.Anonymous(
                    this="native_cast",
                    expressions=[
                        node.this.copy(),
                        exp.Literal.string(node.to.sql(dialect="postgres")),
                    ],
                )
            )
        elif isinstance(node, exp.Dot) and isinstance(node.expression, exp.Anonymous):
            node.replace(node.expression.copy())
        elif isinstance(node, exp.ArraySize):
            node.replace(
                exp.Anonymous(
                    this="native_array_length",
                    expressions=[node.this.copy(), node.expression.copy()],
                )
            )
        elif isinstance(node, exp.Div):
            node.replace(
                exp.Anonymous(
                    this="native_div", expressions=[node.this.copy(), node.expression.copy()]
                )
            )
        else:
            return False
        return True

    def execute(self, source_type, **context):
        expression = native_text_expression('"payload"', source_type, **context)
        assert expression is not None
        return self._execute(expression)

    def validate(self, source_type, **context):
        condition = validation_condition('"payload"', source_type, **context)
        assert condition is not None
        return bool(self._execute(condition))

    def _execute(self, expression, column_name="payload"):
        tree = self._parsed_sql(expression, column_name).copy()
        for node in reversed(list(tree.walk())):
            if self._primitive_node(node):
                continue
            self._table_node(node)
        statement = tree.sql(dialect="sqlite")
        return self.connection.execute(statement, (self._bind(self.value),)).fetchone()[0]

    @staticmethod
    @lru_cache(maxsize=128)
    def _parsed_sql(expression, column_name="payload"):
        identifier = exp.to_identifier(column_name, quoted=True).sql(dialect="postgres")
        tree = parse_one(
            "SELECT " + expression + f" FROM (SELECT ? AS {identifier}) AS input", read="postgres"
        )
        for node in reversed(list(tree.find_all(exp.Dot))):
            if node.this.name == "pg_catalog" and isinstance(node.expression, exp.Func):
                function = node.expression
                if isinstance(function, exp.Explode):
                    function = exp.Anonymous(this="unnest", expressions=[function.this.copy()])
                node.replace(function.copy())
        for table in list(tree.find_all(exp.Table)):
            if table.db == "pg_catalog" and isinstance(table.this, exp.Explode):
                table.replace(
                    exp.Unnest(
                        expressions=[table.this.this.copy()], alias=table.args["alias"].copy()
                    )
                )
        return parse_one(tree.sql(dialect="postgres"), read="postgres")

    def _table_node(self, node):
        if isinstance(node, exp.Bracket) and not isinstance(node.parent, exp.Bracket):
            node.replace(self._subscript_node(node))
        elif (
            isinstance(node, exp.Table)
            and isinstance(node.this, exp.Anonymous)
            and node.this.name.lower() == "generate_subscripts"
        ):
            rank = int(node.this.expressions[1].this)
            index_name = node.alias_column_names[0]
            alias_name = node.alias
            values = self.value
            indexes = (
                range(
                    values.lower_bounds[rank - 1],
                    values.lower_bounds[rank - 1] + values.dimensions[rank - 1],
                )
                if rank <= len(values.dimensions)
                else []
            )
            selects = [
                exp.select(exp.Literal.number(index).as_(index_name)) for index in reversed(indexes)
            ]
            query = selects[0] if selects else exp.select(exp.Null().as_(index_name)).where("FALSE")
            for select in selects[1:]:
                query = exp.Union(this=query, expression=select, distinct=False)
            node.replace(
                exp.Subquery(this=query, alias=exp.TableAlias(this=exp.to_identifier(alias_name)))
            )
        elif isinstance(node, exp.GroupConcat) and isinstance(node.this, exp.Order):
            ordering = [
                item
                for ordered in node.this.expressions
                for item in (
                    ordered.this.copy(),
                    exp.Literal.number(int(bool(ordered.args.get("desc")))),
                )
            ]
            node.replace(
                exp.Anonymous(
                    this="native_ordered_concat",
                    expressions=[node.this.this.copy(), node.args["separator"].copy(), *ordering],
                )
            )
        elif isinstance(node, exp.Unnest):
            column_name, alias_name = node.alias_column_names[0], node.alias
            rows = [
                exp.select(exp.convert(self._bind(value)).as_(column_name))
                for value in self.value.values
            ]
            query = rows[0] if rows else exp.select(exp.Null().as_(column_name)).where("FALSE")
            for row in rows[1:]:
                query = exp.Union(this=query, expression=row, distinct=False)
            node.replace(
                exp.Subquery(this=query, alias=exp.TableAlias(this=exp.to_identifier(alias_name)))
            )

    def close(self):
        self.connection.close()


@pytest.mark.parametrize(
    ("native", "value"),
    [
        ("BOOLEAN", True),
        ("BOOLEAN", False),
        ("BOOLEAN", None),
        ("INTEGER", 2**31 - 1),
        ("NUMERIC(12,4)", Decimal("-12.3400")),
        ("TEXT", 'quote"\\\nя'),
        ("CHARACTER(5)", "a    "),
        ("BYTEA", b"\x00\xffbinary" * 20),
        ("JSON", JsonDocument('{"x": [1, null]}')),
        ("OID", 2**32 - 1),
        ("NAME", "native_identifier"),
        ("CIDR", "192.0.2.0/24"),
        ("829", "08:00:2b:01:02:03"),
        ("705", "an untyped SQL literal"),
        ("INET", "192.0.2.1"),
        ("UUID", uuid.UUID("d247769c-e42f-4254-a57a-a43cb7decb7b")),
        ('"char"', ""),
        ('"char"', "A"),
        ("TIME WITH TIME ZONE", dt.time.fromisoformat("04:05:06.123456-03:00")),
        ("INTERVAL", ExactInterval(-13, 2, -11045123456)),
        ("INTERVAL DAY TO SECOND(6)", ExactInterval(0, 0, 7730941132799123456)),
        ("INTERVAL", ExactInterval(2147483647, 2147483647, 2**63 - 1)),
        ("INTERVAL", ExactInterval(-2147483648, -2147483648, -(2**63))),
        ("DOUBLE PRECISION", 1.5),
        ("DOUBLE PRECISION", -0.0),
        ("DOUBLE PRECISION", float("inf")),
        ("DOUBLE PRECISION", -float("inf")),
        ("DOUBLE PRECISION", 5e-324),
        (
            "DOUBLE PRECISION",
            NativeFloatNaN(struct.unpack(">d", bytes.fromhex("fff8000000000042"))[0]),
        ),
    ],
)
def test_gp_native_text_sql_matches_exact_source_carrier(native, value):
    engine = NativeTextEngine(value)
    try:
        actual = engine.execute(native)
        assert actual == typed_text(value, source_backend="gp", source_type=native)
    finally:
        engine.close()


@pytest.mark.parametrize(
    ("native", "value"),
    [
        ("INTEGER[]", ExactArray((), (), ())),
        ("INTEGER[]", ExactArray((1, None, -2, 3), (2, 2), (-1, 3))),
        ("BOOLEAN[]", ExactArray((True, None, False), (3,), (0,))),
        ("TEXT[]", ExactArray(('a"', "я", None), (3,), (-2,))),
        ("pg_catalog._name", ExactArray(("native_identifier", None), (2,), (1,))),
        ('"pg_catalog"."oid"[]', ExactArray((2**32 - 1, None), (2,), (-1,))),
        ("CIDR[]", ExactArray(("192.0.2.0/24", None), (2,), (1,))),
        ("pg_catalog._bpchar", ExactArray(("a    ", None), (2,), (1,))),
        ("1002", ExactArray(("", "A", None), (3,), (1,))),
        ("BYTEA[]", ExactArray((b"\x00\xffbinary" * 20, None), (2,), (1,))),
        ("JSONB[]", ExactArray((JsonDocument("null"), JsonDocument('{"a":1}'), None), (3,), (1,))),
        (
            "UUID[]",
            ExactArray((uuid.UUID("d247769c-e42f-4254-a57a-a43cb7decb7b"), None), (2,), (1,)),
        ),
        (
            "DOUBLE PRECISION[]",
            ExactArray(
                (
                    NativeFloatNaN(struct.unpack(">d", bytes.fromhex("fff8000000000042"))[0]),
                    -0.0,
                    None,
                ),
                (3,),
                (1,),
            ),
        ),
        ("NUMERIC[]", ExactArray((NativeDecimalNaN(Decimal("NaN")), None), (2,), (1,))),
        ("NUMERIC[]", ExactArray((Decimal("1.20"), None), (2,), (1,))),
        (
            "NUMERIC[]",
            ExactArray(
                (Decimal("1E-7"), Decimal("-1.00E-9"), Decimal("0E-7"), Decimal("0.0000010")),
                (4,),
                (1,),
            ),
        ),
        ("DATE[]", ExactArray((dt.date(1, 2, 3), None), (2,), (1,))),
        (
            "TIMESTAMP[]",
            ExactArray((dt.datetime.fromisoformat("2024-02-03T04:05:06.123456"), None), (2,), (0,)),
        ),
        (
            "TIMESTAMP WITH TIME ZONE[]",
            ExactArray(
                (dt.datetime.fromisoformat("2024-02-03T04:05:06.123456-03:00"), None), (2,), (-1,)
            ),
        ),
    ],
)
def test_gp_native_array_sql_preserves_flat_cells_dimensions_and_bounds(native, value):
    engine = NativeTextEngine(value)
    try:
        assert engine.execute(native) == typed_text(value, source_backend="gp", source_type=native)
    finally:
        engine.close()


@pytest.mark.parametrize(
    ("native", "database_array", "driver_list"),
    [
        ("TIME WITH TIME ZONE[]", ExactArray((), (), ()), []),
        (
            "TIME WITH TIME ZONE[]",
            ExactArray((dt.time.fromisoformat("04:05:06.123456-03:00"), None), (2,), (-2,)),
            [dt.time.fromisoformat("04:05:06.123456-03:00"), None],
        ),
        (
            "TIME WITH TIME ZONE[]",
            ExactArray((dt.time.fromisoformat("04:05:06+00:00"), None), (1, 2), (1, 1)),
            [[dt.time.fromisoformat("04:05:06+00:00"), None]],
        ),
        (
            "1040",
            ExactArray(("08:00:2b:01:02:03", None), (1, 2), (1, 1)),
            [["08:00:2b:01:02:03", None]],
        ),
        ("1006", ExactArray(("1", "-2", None), (3,), (-2,)), [1, -2, None]),
        ("1013", ExactArray(("4294967295", None), (1, 2), (1, 1)), [[4294967295, None]]),
    ],
)
def test_gp_arrays_preserve_legacy_psycopg_list_carrier(native, database_array, driver_list):
    engine = NativeTextEngine(database_array)
    try:
        assert engine.execute(native) == typed_text(
            driver_list, source_backend="gp", source_type=native
        )
        assert engine.validate(native)
    finally:
        engine.close()


@pytest.mark.parametrize("native", ["TIME WITH TIME ZONE[]", "1040", "1006", "1013"])
def test_gp_driver_array_guard_rejects_multidimensional_bound_prefix(native):
    engine = NativeTextEngine(ExactArray((None,), (1, 1), (1, 3)))
    try:
        assert not engine.validate(native)
    finally:
        engine.close()


def test_gp_encoder_leaves_unresolved_native_declarations_unsupported():
    assert native_text_expression('"payload"', '"private"."opaque"') is None
    assert native_text_expression('"payload"', '"private"."opaque"[]') is None
    assert native_text_expression('"payload"', "INTEGER[][]") is None


@pytest.mark.parametrize(
    ("native", "expected"),
    [
        ("NAME", "NAME"),
        ("pg_catalog._cidr", "CIDR[]"),
        ("VARCHAR[]", "VARCHAR[]"),
        ("NAME(2)", None),
        ("NAME WITH TIME ZONE", None),
        ("NAME; SELECT 1", None),
    ],
)
def test_gp_source_carrier_aliases_respect_catalog_identity_and_grammar(native, expected):
    assert source_carrier_type(native) == expected


@pytest.mark.parametrize(
    ("value", "resolved"),
    [(1.5, "DOUBLE PRECISION"), (ExactArray((1.5, None), (2,), (1,)), "REAL[]")],
)
@pytest.mark.parametrize("source_type", ['"private"."float_domain"', '"private\\schema"."a"b"'])
def test_gp_domain_encoder_keeps_original_metadata_label(value, resolved, source_type):
    engine = NativeTextEngine(value)
    try:
        assert engine.execute(source_type, resolved_type=resolved) == typed_text(
            value, source_backend="gp", source_type=source_type
        )
    finally:
        engine.close()


@pytest.mark.parametrize("value", ["not a built-in carrier", "null", "(,)", None])
def test_gp_proven_raw_text_decoder_retains_domain_output(value):
    engine = NativeTextEngine(value)
    try:
        # A custom type→TEXT cast may differ from its actual driver typeoutput.
        engine.connection.create_function("native_cast", 2, lambda _value, _kind: "custom cast")
        assert engine.execute('"private"."opaque"', raw_text=True) == value
    finally:
        engine.close()
    assert validation_condition('"payload"', '"private"."opaque"', raw_text=True) is None
    assert validation_condition('"payload"', '"private"."binary"', resolved_type="BYTEA") == "FALSE"


@pytest.mark.parametrize("native", ["INT2VECTOR[]", "OIDVECTOR[]"])
@pytest.mark.parametrize("vector", ["1 2", ""])
def test_gp_vector_array_guard_rejects_cells_old_integer_decoder_cannot_parse(native, vector):
    engine = NativeTextEngine(ExactArray((vector, None), (2,), (1,)))
    try:
        assert not engine.validate(native)
    finally:
        engine.close()


def test_gp_top_binary_text_policy_differs_from_nested_binary_encoding():
    assert validation_condition('"payload"', "BYTEA") == "FALSE"
    assert validation_condition('"payload"', "BYTEA[]") is None
    assert validation_condition('"payload"', "TEXT") is None
    assert native_text_expression('"payload"', "BYTEA[]") is not None
