"""Execute native validation predicates against fake, backend-local scalar engines."""

from __future__ import annotations

import datetime as dt
import math
import re
import sqlite3
from decimal import ROUND_DOWN, Decimal
from ipaddress import IPv4Address, IPv6Address
from types import SimpleNamespace
from uuid import UUID

import pytest
from analytics_toolkit.sql.backends.native_copy_validation import (
    native_copy_query,
    validate_native_copy,
)
from analytics_toolkit.sql.connection.errors import InvalidSqlInputError
from sqlglot import exp, parse_one

from tests.sql._support.ch_native_casts import native_cast
from tests.sql.backends.native_copy_carriers import install_ip_primitives


def _regex(value, pattern, replacement):
    if value is None:
        return None
    replacement = replacement.replace("\\\\", "\\")
    replacement = re.sub(r"\$(\d)", r"\\g<\1>", replacement)
    return re.sub(pattern, replacement, value)


def _boolean(value):
    if not isinstance(value, str):
        return value != 0
    values = {
        "true": True,
        "t": True,
        "1": True,
        "yes": True,
        "on": True,
        "false": False,
        "f": False,
        "0": False,
        "no": False,
        "off": False,
    }
    return values[value.strip().lower()]


def _timestamp(value, precision):
    timestamp = dt.datetime.fromisoformat(value)
    quantum = 10 ** max(0, 6 - precision)
    micros = round(timestamp.microsecond / quantum) * quantum
    timestamp = timestamp.replace(microsecond=0) + dt.timedelta(microseconds=micros)
    return timestamp.isoformat(sep=" ", timespec="microseconds")


def _floating(value):
    number = float(value)
    if math.isnan(number):
        return "NaN"
    if math.isinf(number):
        return "Infinity" if number > 0 else "-Infinity"
    return number


def _datetime64(value, precision):
    parts = re.fullmatch(r"([0-9-]+ [0-9:]+)(?:[.]([0-9]+))?", value)
    seconds = int(
        (
            dt.datetime.fromisoformat(parts[1]).replace(tzinfo=dt.timezone.utc)
            - dt.datetime(1970, 1, 1, tzinfo=dt.timezone.utc)
        ).total_seconds()
    )
    fraction = parts[2] or ""
    raw = seconds * 10 ** len(fraction) + int(fraction or "0")
    ticks = (abs(raw) * 10**precision // 10 ** len(fraction)) * (-1 if raw < 0 else 1)
    whole, tail = divmod(ticks, 10**precision)
    calendar = (
        dt.datetime(1970, 1, 1, tzinfo=dt.timezone.utc) + dt.timedelta(seconds=whole)
    ).strftime("%Y-%m-%d %H:%M:%S")
    return calendar + ("." + str(tail).rjust(precision, "0") if precision else "")


_CASTERS = {
    "varchar": str,
    "text": str,
    "string": str,
    "bool": _boolean,
    "boolean": _boolean,
    "float32": _floating,
    "float64": _floating,
    "real": _floating,
    "double": _floating,
    "ipv4": lambda value: str(IPv4Address(value)),
    "ipv6": lambda value: str(IPv6Address(value)),
    "uuid": lambda value: str(UUID(value)),
    "date": lambda value: dt.date.fromisoformat(value).isoformat(),
}


def _cast(value, declaration):
    if value is None or (
        isinstance(value, str)
        and value.lower() in {"infinity", "-infinity"}
        and declaration.lower().startswith("timestamp")
    ):
        return value
    if declaration.casefold() in _CASTERS:
        return _CASTERS[declaration.casefold()](value)
    decimal = re.fullmatch(r"Decimal\((\d+),\s*(\d+)\)", declaration, flags=re.IGNORECASE)
    if decimal:
        return format(
            Decimal(str(value)).quantize(Decimal(10) ** -int(decimal[2]), rounding=ROUND_DOWN), "f"
        )
    native_time = re.match(r"DateTime64\((\d+)", declaration, re.IGNORECASE)
    if native_time:
        return _datetime64(value, int(native_time[1]))
    temporal = re.match(r"TIMESTAMP\((\d+)\)", declaration, re.IGNORECASE)
    if temporal:
        return _timestamp(value, int(temporal[1]))
    return native_cast(value, declaration)


def _gp_sqlite_expression(node):
    if isinstance(node, exp.Extract) and node.this.name.upper() == "MICROSECONDS":
        return exp.Anonymous(this="native_microseconds", expressions=[node.expression.copy()])
    if isinstance(node, exp.Interval):
        return exp.Anonymous(this="native_interval_us", expressions=[node.this.copy()])
    if isinstance(node, exp.Sub) and any(
        isinstance(item, exp.Anonymous) and item.name == "native_interval_us"
        for item in node.expression.walk()
    ):
        return exp.Anonymous(
            this="native_sub_microseconds", expressions=[node.this.copy(), node.expression.copy()]
        )
    return None


def _sqlite_expression(node, backend):
    gp_expression = _gp_sqlite_expression(node) if backend == "gp" else None
    if gp_expression is not None:
        return gp_expression
    if (
        isinstance(node, exp.Dot)
        and node.this.name == "pg_catalog"
        and isinstance(node.expression, exp.Func)
    ):
        return node.expression.copy()
    if isinstance(node, exp.ByteString):
        return exp.Literal.string(node.this.replace("\\\\", "\\"))
    if node.key == "isnull" or (
        isinstance(node, exp.Anonymous) and node.name.casefold() == "isnull"
    ):
        operand = node.this if node.key == "isnull" else node.expressions[0]
        return exp.Is(this=operand.copy(), expression=exp.Null())
    if isinstance(node, exp.Cast):
        return exp.Anonymous(
            this="native_cast",
            expressions=[
                node.this.copy(),
                exp.Literal.string(
                    node.to.sql(
                        dialect={"ch": "clickhouse", "gp": "postgres", "trino": "trino"}[backend]
                    )
                ),
            ],
        )
    return node


class ScalarEngine:
    def __init__(self, backend, values):
        self.backend = backend
        self.queries = []
        self.connection = sqlite3.connect(":memory:")
        if backend == "gp":
            # The raw-output guard observes only strict datum nullness, not
            # physical storage size or field-wise composite IS NULL semantics.
            self.connection.create_function(
                "pg_column_size", 1, lambda value: None if value is None else 1
            )
        install_ip_primitives(self.connection)
        self.connection.execute("CREATE TABLE checkpoint(payload)")
        self.connection.executemany(
            "INSERT INTO checkpoint VALUES (?)", [(value,) for value in values]
        )
        for name in ("regexp_replace", "replaceRegexpAll"):
            self.connection.create_function(name, -1, lambda *args: _regex(*args[:3]))
        for name in ("regexp_like", "match"):
            self.connection.create_function(
                name,
                2,
                lambda value, pattern: None if value is None else bool(re.search(pattern, value)),
            )
        for name in ("translate", "translateUTF8"):
            self.connection.create_function(
                name,
                3,
                lambda value, original, converted: (
                    None if value is None else value.translate(str.maketrans(original, converted))
                ),
            )
        self.connection.create_function(
            "concat",
            -1,
            lambda *parts: (
                None
                if any(part is None for part in parts)
                else "".join(str(part) for part in parts)
            ),
        )
        self.connection.create_function(
            "REGEXP",
            2,
            lambda pattern, value: None if value is None else bool(re.search(pattern, value)),
        )
        self.connection.create_function("chr", 1, chr)
        self.connection.create_function(
            "reverse", 1, lambda value: None if value is None else value[::-1]
        )
        self.connection.create_function(
            "reinterpretAsUInt32",
            1,
            lambda value: None if value is None else int.from_bytes(value, "little", signed=False),
        )
        self.connection.create_function(
            "IPv4NumToString", 1, lambda value: None if value is None else str(IPv4Address(value))
        )
        self.connection.create_function("native_cast", 2, _cast)
        self.connection.create_function(
            "toString", -1, lambda value, *timezone: None if value is None else str(value)
        )
        if backend == "ch":
            self.connection.create_function(
                "length",
                1,
                lambda value: (
                    None
                    if value is None
                    else len(value.encode("utf-8") if isinstance(value, str) else value)
                ),
            )
        self.connection.create_function(
            "isFinite", 1, lambda value: None if value is None else math.isfinite(float(value))
        )
        self.connection.create_function(
            "is_finite", 1, lambda value: None if value is None else math.isfinite(float(value))
        )
        self.connection.create_function(
            "is_nan", 1, lambda value: None if value is None else math.isnan(float(value))
        )
        self.connection.create_function(
            "isASCII",
            1,
            lambda value: (
                value is not None
                and (value.isascii() if isinstance(value, (str, bytes)) else False)
            ),
        )
        self.connection.create_function(
            "toInt128", 1, lambda value: None if value is None else int(value)
        )
        self.connection.create_function(
            "intDiv",
            2,
            lambda value, unit: (
                None
                if value is None
                else (abs(value) // abs(unit)) * (-1 if (value < 0) != (unit < 0) else 1)
            ),
        )
        self.connection.create_function(
            "modulo",
            2,
            lambda value, unit: (
                None
                if value is None
                else value
                - (abs(value) // abs(unit)) * (-1 if (value < 0) != (unit < 0) else 1) * unit
            ),
        )
        self.connection.create_function(
            "mod", 2, lambda value, unit: None if value is None else value % unit
        )
        self.connection.create_function(
            "native_microseconds",
            1,
            lambda value: (
                None
                if value is None
                else dt.datetime.fromisoformat(value).second * 1000000
                + dt.datetime.fromisoformat(value).microsecond
            ),
        )
        self.connection.create_function("native_interval_us", 1, float)
        self.connection.create_function(
            "native_sub_microseconds",
            2,
            lambda value, micros: (
                None
                if value is None
                else (
                    dt.datetime.fromisoformat(value) - dt.timedelta(microseconds=micros)
                ).isoformat(sep=" ", timespec="microseconds")
            ),
        )
        self._timestamp_scale = 9
        self.connection.create_function("reinterpret", 2, self._reinterpret)
        self.connection.create_function(
            "isValidUTF8", 1, lambda value: value is not None and isinstance(value, str)
        )

    def count_source_rows(self, connection, query, **kwargs):
        assert connection is self
        self.queries.append(query)
        scales = re.findall(r"DateTime64\((\d+)", query)
        if scales:
            self._timestamp_scale = max(map(int, scales))
        tree = parse_one(
            query, read={"ch": "clickhouse", "trino": "trino", "gp": "postgres"}[self.backend]
        )
        if self.backend in {"ch", "gp", "trino"}:
            for node in reversed(list(tree.walk())):
                replacement = _sqlite_expression(node, self.backend)
                if replacement is not node:
                    node.replace(replacement)
        sql = tree.sql(dialect="sqlite")
        return self.connection.execute(f"SELECT COUNT(*) FROM ({sql})").fetchone()[0]

    def _reinterpret(self, value, native):
        if value is None:
            return None
        assert native == "Int64"
        calendar, _, fraction = value.partition(".")
        seconds = int(
            (dt.datetime.fromisoformat(calendar) - dt.datetime(1970, 1, 1)).total_seconds()  # noqa: DTZ001 -- native timestamp fixture compares naive civil clocks.
        )
        return seconds * 10**self._timestamp_scale + int(
            fraction.ljust(self._timestamp_scale, "0")[: self._timestamp_scale] or "0"
        )

    def adapter(self):
        return SimpleNamespace(
            backend=self.backend,
            quote_identifier=lambda name: '"' + name.replace('"', '""') + '"',
            count_source_rows=self.count_source_rows,
        )

    def close(self):
        self.connection.close()


@pytest.mark.parametrize(("backend", "target"), [("ch", "Int8"), ("trino", "SMALLINT")])
def test_text_integer_validation_preserves_normalized_spelling(backend, target):
    engine = ScalarEngine(
        backend,
        ["+0001", "-0002", "000", "01", None]
        if backend == "trino"
        else ["+0001", "-0002", "000", "01"],
    )
    try:
        source = "String" if backend == "ch" else "VARCHAR"
        validate_native_copy(
            engine.adapter(), engine, "checkpoint", {"payload": source}, {"payload": target}
        )
        assert engine.queries
    finally:
        engine.close()


@pytest.mark.parametrize("values", [[128], [-129], [127, 128]])
def test_native_integer_overflow_rejects_before_wrapping_copy(values):
    engine = ScalarEngine("ch", values)
    try:
        with pytest.raises(InvalidSqlInputError, match="not lossless"):
            validate_native_copy(
                engine.adapter(), engine, "checkpoint", {"payload": "Int64"}, {"payload": "Int8"}
            )
    finally:
        engine.close()


def test_native_integer_text_overflow_rejects_despite_native_wrap():
    engine = ScalarEngine("ch", ["000128"])
    try:
        with pytest.raises(InvalidSqlInputError, match="not lossless"):
            validate_native_copy(
                engine.adapter(), engine, "checkpoint", {"payload": "String"}, {"payload": "Int8"}
            )
    finally:
        engine.close()


def test_native_integer_text_accepts_python_unicode_and_separator_forms():
    engine = ScalarEngine("ch", [" \u0661_\u0662 ", "\u2003-\uff10\uff10\uff10\uff11\u2003"])
    try:
        validate_native_copy(
            engine.adapter(), engine, "checkpoint", {"payload": "String"}, {"payload": "Int8"}
        )
    finally:
        engine.close()


@pytest.mark.parametrize("target", ["BIGINT", "SMALLINT"])
def test_trino_bigint_retains_historical_python_integer_lexical_policy(target):
    engine = ScalarEngine("trino", ["1_2", "\U0001d7cf"])
    try:
        if target == "BIGINT":
            validate_native_copy(
                engine.adapter(), engine, "checkpoint", {"payload": "VARCHAR"}, {"payload": target}
            )
        else:
            with pytest.raises((InvalidSqlInputError, sqlite3.OperationalError)):
                validate_native_copy(
                    engine.adapter(),
                    engine,
                    "checkpoint",
                    {"payload": "VARCHAR"},
                    {"payload": target},
                )
    finally:
        engine.close()


@pytest.mark.parametrize("value", ["_12", "12_", "1__2", "1.0", "\x1c12\x1c"])
def test_native_integer_text_keeps_invalid_grammar_rejected(value):
    engine = ScalarEngine("ch", [value])
    try:
        with pytest.raises((InvalidSqlInputError, sqlite3.OperationalError)):
            validate_native_copy(
                engine.adapter(), engine, "checkpoint", {"payload": "String"}, {"payload": "Int8"}
            )
    finally:
        engine.close()


@pytest.mark.parametrize("text", ["+0001.2300", "123e-2", "0.000e+40"])
def test_decimal_text_compares_numeric_meaning_without_source_spelling(text):
    engine = ScalarEngine("ch", [text])
    try:
        validate_native_copy(
            engine.adapter(),
            engine,
            "checkpoint",
            {"payload": "String"},
            {"payload": "Decimal(9,2)"},
        )
    finally:
        engine.close()


def test_decimal_text_never_uses_target_rounding_as_a_proof():
    engine = ScalarEngine("ch", ["1.231"])
    try:
        with pytest.raises(InvalidSqlInputError, match="not lossless"):
            validate_native_copy(
                engine.adapter(),
                engine,
                "checkpoint",
                {"payload": "String"},
                {"payload": "Decimal(9,2)"},
            )
    finally:
        engine.close()


def test_boolean_numeric_normalization_is_zero_nonzero_not_source_roundtrip():
    engine = ScalarEngine("ch", [-4, 0, 256])
    try:
        validate_native_copy(
            engine.adapter(), engine, "checkpoint", {"payload": "Int64"}, {"payload": "Bool"}
        )
        projection = parse_one(
            native_copy_query(
                engine.adapter(), "checkpoint", {"payload": "Int64"}, {"payload": "Bool"}
            ),
            read="clickhouse",
        )
        assert projection.find(exp.NEQ) is not None
    finally:
        engine.close()


@pytest.mark.parametrize(
    ("backend", "source", "target", "values"),
    [
        ("gp", "TEXT", "SMALLINT", [" +00001 ", "-2", "0"]),
        ("ch", "Decimal(9,2)", "Int8", [1.75, -2.75]),
        ("trino", "DECIMAL(9,2)", "BIGINT", [1.75, -2.75]),
        ("ch", "String", "Decimal(9,2)", ["1.20", "-0.00", "\x1c1.20\x1c"]),
        ("trino", "VARCHAR", "DECIMAL(9,2)", ["1.20", "-0.00"]),
        ("gp", "TEXT", "BOOLEAN", ["true", "off"]),
        ("gp", "TEXT", "NUMERIC", ["NaN", "+inf", "-Infinity"]),
        ("gp", "TEXT", "REAL", ["NaN", "+Infinity", "-inf", "1.5"]),
        ("trino", "BIGINT", "REAL", [16777217]),
        ("trino", "VARCHAR", "BOOLEAN", ["true", "f"]),
        ("trino", "BIGINT", "BOOLEAN", [2, 0, -1]),
        ("ch", "String", "FixedString(8)", ["short", "é"]),
        ("trino", "VARCHAR", "VARCHAR(8)", ["short", "é"]),
        ("ch", "String", "UUID", ["{01234567-89AB-CDEF-0123-456789ABCDEF}"]),
        ("ch", "String", "IPv4", ["192.0.2.1"]),
        ("ch", "Float64", "Float32", ["NaN", "Infinity", "-Infinity", 1.75]),
        ("trino", "VARCHAR", "REAL", ["1.5", "NaN"]),
        ("ch", "String", "Float32", [".5", " \uff11_\uff12.\uff15 "]),
        ("ch", "Nullable(Int64)", "Nullable(UInt8)", [None, 0, 255]),
    ],
)
def test_allowed_scalar_semantics_are_preserved(backend, source, target, values):
    engine = ScalarEngine(backend, values)
    try:
        validate_native_copy(
            engine.adapter(), engine, "checkpoint", {"payload": source}, {"payload": target}
        )
    finally:
        engine.close()


@pytest.mark.parametrize(
    ("backend", "source", "target", "values"),
    [
        ("gp", "DOUBLE PRECISION", "INTEGER", [1.5]),
        ("gp", "INTEGER", "BOOLEAN", [1]),
        ("gp", "TEXT", "REAL", ["+NaN"]),
        ("gp", "TEXT", "NUMERIC", ["+NaN"]),
        ("ch", "String", "Decimal(9,2)", ["NaN"]),
        ("trino", "DOUBLE", "SMALLINT", [1.5]),
        ("trino", "VARCHAR", "BOOLEAN", ["yes"]),
        ("ch", "String", "Bool", ["true"]),
        ("ch", "String", "FixedString(3)", ["éé"]),
        ("trino", "VARCHAR", "VARCHAR(3)", ["four"]),
        ("ch", "Float64", "Float32", [1.0e40]),
        ("ch", "String", "Float32", ["NaN"]),
        ("ch", "String", "Date", ["2024-02-29"]),
        ("ch", "Nullable(Int64)", "UInt8", [None, 1]),
        ("ch", "Int64", "IPv4", [-1]),
    ],
)
def test_disallowed_scalar_semantics_fail_before_native_population(backend, source, target, values):
    engine = ScalarEngine(backend, values)
    try:
        with pytest.raises((InvalidSqlInputError, sqlite3.OperationalError)):
            validate_native_copy(
                engine.adapter(), engine, "checkpoint", {"payload": source}, {"payload": target}
            )
    finally:
        engine.close()


@pytest.mark.parametrize("backend", ["gp", "trino"])
def test_explicit_timestamp_narrowing_truncates_before_the_native_rounding_cast(backend):
    engine = ScalarEngine(backend, ["2024-01-01 00:00:00.123999"])
    try:
        validate_native_copy(
            engine.adapter(),
            engine,
            "checkpoint",
            {"payload": "TIMESTAMP(6)"},
            {"payload": "TIMESTAMP(3)"},
        )
        assert engine.queries
    finally:
        engine.close()


@pytest.mark.parametrize(
    ("scale", "expected"),
    [
        (0, "1969-12-31 23:59:59.000000000"),
        (3, "1969-12-31 23:59:59.999000000"),
        (6, "1969-12-31 23:59:59.999999000"),
    ],
)
def test_clickhouse_precision_narrowing_floors_negative_epoch_ticks(scale, expected):
    engine = ScalarEngine("ch", ["1969-12-31 23:59:59.999999999"])
    source = {"payload": "DateTime64(9, 'UTC')"}
    target = {"payload": f"DateTime64({scale}, 'UTC')"}
    try:
        validate_native_copy(engine.adapter(), engine, "checkpoint", source, target)
        query = native_copy_query(engine.adapter(), "checkpoint", source, target)
        failures = engine.count_source_rows(
            engine, f"SELECT payload FROM ({query}) WHERE payload <> '{expected}'"
        )
        assert failures == 0
    finally:
        engine.close()


def test_clickhouse_precision_narrowing_uses_utc_to_preserve_ambiguous_local_instants():
    adapter = SimpleNamespace(backend="ch", quote_identifier=lambda name: f'"{name}"')
    query = native_copy_query(
        adapter,
        "checkpoint",
        {"payload": "Nullable(DateTime64(9, 'Europe/Berlin'))"},
        {"payload": "Nullable(DateTime64(3, 'Europe/Berlin'))"},
    )
    # Reinterpreting the local 02:30 fold would lose the original UTC offset.
    assert "toString(\"payload\", 'UTC')" in query
    assert "AS Nullable(DateTime64(9, 'UTC'))" in query


def test_trino_aware_precision_narrowing_preserves_instant_and_writer_utc_zone():
    adapter = SimpleNamespace(backend="trino", quote_identifier=lambda name: f'"{name}"')
    query = native_copy_query(
        adapter,
        "checkpoint",
        {"payload": "TIMESTAMP(12) WITH TIME ZONE"},
        {"payload": "TIMESTAMP(3) WITH TIME ZONE"},
    )
    tree = parse_one(query, read="trino")
    assert tree is not None
    assert "at_timezone(\"payload\", 'UTC')" in query
    assert 'timezone("payload")' not in query
