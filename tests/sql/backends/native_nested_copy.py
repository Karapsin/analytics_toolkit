"""Execute recursive container SQL against scalar policy and SDK carrier oracles."""

from __future__ import annotations

import datetime as dt
import re
from dataclasses import dataclass

import pytest
from analytics_toolkit.sql.backends.native_copy_precision import native_copy_expression
from analytics_toolkit.sql.backends.native_copy_validation import native_copy_condition
from analytics_toolkit.sql.backends.native_nested_copy import native_nested_copy
from analytics_toolkit.sql.backends.nested_types import nested_descriptor
from analytics_toolkit.sql.backends.trino.parameters import normalize_value, timestamp_text
from analytics_toolkit.sql.backends.type_resolution import ResolvedColumn, parse_native_type
from analytics_toolkit.sql.connection.errors import InvalidSqlInputError
from analytics_toolkit.sql.core.exact_values import encode_value
from sqlglot import exp, parse_one

from tests.sql.backends.trino.native_temporal_wire import WireExpressionEngine, _protocol
from tests.sql.backends.trino.native_text_encoding import _source
from tests.sql.backends.trino.native_text_temporal import NativeTimestamp


@dataclass
class Adapter:
    backend: str

    @staticmethod
    def quote_identifier(value):
        return '"' + value.replace('"', '""') + '"'


class ContainerExpressionEngine(WireExpressionEngine):
    def __init__(self, backend):
        self.backend = backend

    def evaluate(self, node, variables):  # noqa: C901, PLR0911, PLR0912 -- explicit native builtin dispatch.
        def evaluate(item):
            return self.evaluate(item, variables)

        if isinstance(node, exp.Cast):
            value = evaluate(node.this)
            native = node.args["to"].sql(dialect="clickhouse")
            family = parse_native_type(native).base.name
            if value is None:
                return None
            if family.startswith(("int", "uint")):
                return int(value)
            if family == "map" and self.backend == "ch":
                return list(value.items()) if isinstance(value, dict) else list(value)
            if family == "tuple":
                return tuple(value)
        if isinstance(node, exp.RegexpReplace) and isinstance(
            node.args["replacement"], exp.Literal
        ):
            source = evaluate(node.this)
            if source is None:
                return None
            replacement = evaluate(node.args["replacement"])
            replacement = re.sub(r"\$(\d+)", r"\\g<\1>", replacement)
            return re.sub(evaluate(node.expression), replacement, source)
        if isinstance(node, exp.ArrayDistinct):
            return list(dict.fromkeys(evaluate(node.this)))
        if isinstance(node, exp.ArraySize):
            return len(evaluate(node.this))
        if isinstance(node, exp.Anonymous):
            name = node.name.lower()
            if name in {"at_timezone", "timezone"} and evaluate(node.expressions[0]) is None:
                return None
            if name in {"arraymap", "arrayall"}:
                function, source = node.expressions
                values = evaluate(source)
                variable = function.expressions[0].name
                result = [
                    self.evaluate(function.this, {**variables, variable: item}) for item in values
                ]
                return result if name == "arraymap" else all(result)
            if name not in {"tupleelement", "mapkeys", "mapvalues", "mapfromarrays", "tuple"}:
                return super().evaluate(node, variables)
            values = [evaluate(item) for item in node.expressions]
            if name == "tupleelement":
                return values[0][values[1] - 1]
            if name == "mapkeys":
                return (
                    list(values[0])
                    if isinstance(values[0], dict)
                    else [key for key, _item in values[0]]
                )
            if name == "mapvalues":
                return (
                    list(values[0].values())
                    if isinstance(values[0], dict)
                    else [item for _key, item in values[0]]
                )
            if name == "mapfromarrays":
                return list(zip(*values))
            if name == "tuple":
                return tuple(values)
        return super().evaluate(node, variables)


def _policies(backend):
    adapter = Adapter(backend)

    def convert(value, source, target):
        result = native_nested_copy(adapter, value, source, target, convert=convert, prove=prove)
        if result is not None:
            return result[0]
        if parse_native_type(source).base.name.startswith("timestamp") and parse_native_type(
            target
        ).base.name.startswith("timestamp"):
            precision = int(parse_native_type(target).base.arguments[0])
            pattern = f"([.][0-9]{{{precision}}})[0-9]+"
            return f"CAST(regexp_replace(CAST({value} AS VARCHAR), '{pattern}', '$1') AS {target})"
        return f"CAST({value} AS {target})"

    def prove(value, source, target):
        result = native_nested_copy(adapter, value, source, target, convert=convert, prove=prove)
        if result is not None:
            return result[1]
        family = parse_native_type(target).base.name
        valid = (
            f"regexp_like({value}, '^[+-]?[0-9]+$')"
            if parse_native_type(source).base.name in {"varchar", "string"}
            and family in {"bigint", "int8", "int32"}
            else "TRUE"
        )
        if family in {"tinyint", "int8"}:
            checked = (
                f"CAST({value} AS BIGINT)"
                if parse_native_type(source).base.name in {"varchar", "string"}
                else value
            )
            valid = f"({valid} AND {checked} BETWEEN -128 AND 127)"
        nullable = backend == "trino" or parse_native_type(target).name == "nullable"
        return (
            f"(({value} IS NULL AND {'TRUE' if nullable else 'FALSE'}) OR "
            f"({value} IS NOT NULL AND ({valid})))"
        )

    return adapter, convert, prove


def _plan(backend, source, target):
    adapter, convert, prove = _policies(backend)
    return native_nested_copy(adapter, "v", source, target, convert=convert, prove=prove)


def _evaluate(expression, value, backend="trino"):
    return ContainerExpressionEngine(backend).evaluate(
        parse_one(expression, read="clickhouse" if backend == "ch" else "trino"), {"v": value}
    )


@pytest.mark.parametrize(
    ("source", "target", "value"),
    [
        (
            "ARRAY(TIMESTAMP(12))",
            "ARRAY(TIMESTAMP(6))",
            [NativeTimestamp.from_wire("1969-12-31 23:59:59.999999999999"), None],
        ),
        (
            'ROW("stamp field" TIMESTAMP(12),items ARRAY(VARCHAR))',
            'ROW("new stamp" TIMESTAMP(6),items ARRAY(BIGINT))',
            (NativeTimestamp.from_wire("2001-02-03 04:05:06.999999999999"), ["01", "-2", None]),
        ),
        (
            "MAP(VARCHAR,ARRAY(TIMESTAMP(12)))",
            "MAP(VARCHAR,ARRAY(TIMESTAMP(6)))",
            {"later": [NativeTimestamp.from_wire("2001-02-03 04:05:06.999999999999"), None]},
        ),
        ("ARRAY(ARRAY(VARCHAR))", "ARRAY(ARRAY(BIGINT))", [[], ["01", None], None]),
    ],
)
def test_nested_native_conversions_match_existing_recursive_python_policy(source, target, value):
    converted, valid = _plan("trino", source, target)
    assert _evaluate(valid, value) is True
    actual = _evaluate(converted, value)
    original = _source(source, _protocol(value, source))
    expected = ResolvedColumn(
        target_type=target, target_backend="trino", source_type=source, source_backend="trino"
    ).convert(original)
    actual_carrier = _source(target, _protocol(actual, target))
    assert encode_value(actual_carrier) == encode_value(expected)


def _writer_protocol(value, native):
    """Round-trip the actual parameter writer's UTC text through the SDK reader."""
    if value is None:
        return None
    kind, fields = nested_descriptor(native)
    if kind == "array":
        return [_writer_protocol(item, fields[0][1]) for item in value]
    if kind == "map":
        return {
            _writer_protocol(key, fields[0][1]): _writer_protocol(item, fields[1][1])
            for key, item in value.items()
        }
    if kind == "row":
        return [_writer_protocol(item, child) for item, (_name, child) in zip(value, fields)]
    if isinstance(value, dt.datetime):
        return timestamp_text(value, int(parse_native_type(native).base.arguments[0]))
    return _protocol(value, native)


@pytest.mark.parametrize(
    ("source", "target", "value"),
    [
        (
            "ARRAY(TIMESTAMP(12))",
            "ARRAY(TIMESTAMP(6))",
            [
                NativeTimestamp.from_wire("1969-12-31 23:59:59.999999999999"),
                NativeTimestamp.from_wire("2001-02-03 04:05:06.123456789012"),
                None,
            ],
        ),
        (
            "MAP(VARCHAR,TIMESTAMP(12) WITH TIME ZONE)",
            "MAP(VARCHAR,TIMESTAMP(6) WITH TIME ZONE)",
            {
                "negative": NativeTimestamp.from_wire("1969-12-31 23:59:59.999999999999 UTC"),
                "named": NativeTimestamp.from_wire(
                    "2001-02-03 04:05:06.999999999999 America/New_York"
                ),
                "missing": None,
            },
        ),
        (
            'ROW("named stamp" TIMESTAMP(12) WITH TIME ZONE,items ARRAY(TIMESTAMP(12)))',
            'ROW("named stamp" TIMESTAMP(6) WITH TIME ZONE,items ARRAY(TIMESTAMP(6)))',
            (
                NativeTimestamp.from_wire("2001-02-03 04:05:06.999999999999 -03:00"),
                [NativeTimestamp.from_wire("1969-12-31 23:59:59.123456789012"), None],
            ),
        ),
    ],
)
def test_common_native_helpers_preserve_nested_timestamp_conversion_policy(source, target, value):
    adapter = Adapter("trino")
    converted = native_copy_expression(adapter, "payload", source, target, source_sql="v")
    valid = native_copy_condition(adapter, "payload", source, target, source_sql="v")
    assert _evaluate(valid, value) is True
    actual = _evaluate(converted, value)
    original = _source(source, _protocol(value, source))
    expected = ResolvedColumn(
        target_type=target, target_backend="trino", source_type=source, source_backend="trino"
    ).convert(original)
    expected = normalize_value(expected, target)
    expected = _source(target, _writer_protocol(expected, target))
    actual_carrier = _source(target, _protocol(actual, target))
    assert encode_value(actual_carrier) == encode_value(expected)


def test_common_native_map_proof_rejects_timestamp_keys_colliding_after_allowed_truncation():
    adapter = Adapter("trino")
    source, target = "MAP(TIMESTAMP(12),VARCHAR)", "MAP(TIMESTAMP(6),VARCHAR)"
    values = {
        NativeTimestamp.from_wire("2001-02-03 04:05:06.123456789011"): "earlier",
        NativeTimestamp.from_wire("2001-02-03 04:05:06.123456789012"): "later",
    }
    valid = native_copy_condition(adapter, "payload", source, target, source_sql="v")
    assert _evaluate(valid, values) is False


@pytest.mark.parametrize(
    ("value", "accepted"),
    [({"01": "first", "2": "second"}, True), ({"01": "first", "1": "second"}, False)],
)
def test_trino_map_key_conversion_proves_actual_uniqueness_when_metadata_cannot(value, accepted):
    converted, valid = _plan("trino", "MAP(VARCHAR,VARCHAR)", "MAP(BIGINT,VARCHAR)")
    assert "ARRAY_DISTINCT" in parse_one(valid, read="trino").sql().upper()
    assert _evaluate(valid, value) is accepted
    if accepted:
        assert _evaluate(converted, value) == {1: "first", 2: "second"}


def test_trino_metadata_injectivity_avoids_unnecessary_runtime_distinct_scan():
    _converted, valid = _plan("trino", "MAP(INTEGER,VARCHAR)", "MAP(BIGINT,VARCHAR)")
    assert not list(parse_one(valid, read="trino").find_all(exp.ArrayDistinct))


def test_clickhouse_map_preserves_duplicate_converted_keys_and_entry_order():
    converted, valid = _plan("ch", "Map(String,String)", "Map(Int32,String)")
    pairs = [("01", "first"), ("1", "second")]
    assert _evaluate(valid, pairs, "ch") is True
    assert _evaluate(converted, pairs, "ch") == [(1, "first"), (1, "second")]


@pytest.mark.parametrize(
    ("source", "target", "value", "accepted"),
    [
        ("Array(Int64)", "Array(Int8)", [1, -128, 127], True),
        ("Array(Int64)", "Array(Int8)", [128], False),
        ("Array(Nullable(Int64))", "Array(Int8)", [None], False),
        ("Array(Nullable(Int64))", "Array(Nullable(Int8))", [None, 1], True),
        ("Tuple(Array(Int64),Int64)", "Tuple(Array(Int8),Int8)", ([1], 2), True),
    ],
)
def test_clickhouse_children_keep_scalar_fit_and_nullability_proofs(
    source, target, value, accepted
):
    converted, valid = _plan("ch", source, target)
    assert _evaluate(valid, value, "ch") is accepted
    if accepted:
        assert _evaluate(converted, value, "ch") == value


@pytest.mark.parametrize(
    ("backend", "source", "target", "accepted"),
    [
        ("trino", "ARRAY(BIGINT)", "ARRAY(BIGINT)", True),
        ("ch", "Nullable(Tuple(Int64))", "Nullable(Tuple(Int64))", True),
        ("ch", "Nullable(Tuple(Int64))", "Tuple(Int64)", False),
    ],
)
def test_top_level_container_nullability_is_preserved(backend, source, target, accepted):
    converted, valid = _plan(backend, source, target)
    assert _evaluate(valid, None, backend) is accepted
    if accepted:
        assert _evaluate(converted, None, backend) is None


@pytest.mark.parametrize(
    ("backend", "source", "target"),
    [
        ("gp", "ARRAY(BIGINT)", "ARRAY(BIGINT)"),
        ("trino", "BIGINT", "BIGINT"),
        ("trino", "ARRAY(BIGINT)", "MAP(BIGINT,BIGINT)"),
        ("trino", "BIGINT[]", "BIGINT[]"),
    ],
)
def test_unhandled_shapes_remain_with_existing_scalar_or_backend_policy(backend, source, target):
    assert _plan(backend, source, target) is None


def test_row_arity_change_fails_from_metadata_before_callbacks():
    with pytest.raises(InvalidSqlInputError, match="width"):
        _plan("trino", "ROW(x BIGINT,y BIGINT)", "ROW(x BIGINT)")


@pytest.mark.parametrize(
    ("backend", "source", "target", "expected"),
    [
        ("trino", "ARRAY(VARCHAR)", "ARRAY(BIGINT)", [("array",), ("array",)]),
        ("ch", "Array(String)", "Array(Int64)", [("array",), ("array",)]),
        (
            "trino",
            "ROW(a VARCHAR,b BIGINT)",
            "ROW(a BIGINT,b BIGINT)",
            [("tuple", 1), ("tuple", 1), ("tuple", 2), ("tuple", 2)],
        ),
        (
            "ch",
            "Tuple(String,Int64)",
            "Tuple(Int64,Int64)",
            [("tuple", 1), ("tuple", 1), ("tuple", 2), ("tuple", 2)],
        ),
        (
            "trino",
            "MAP(VARCHAR,VARCHAR)",
            "MAP(BIGINT,VARCHAR)",
            [("mapkey",), ("mapvalue",), ("mapkey",), ("mapvalue",)],
        ),
        (
            "ch",
            "Map(String,String)",
            "Map(Int64,String)",
            [("mapkey",), ("mapvalue",), ("mapkey",), ("mapvalue",)],
        ),
    ],
)
def test_metadata_bind_hook_precedes_each_child_conversion_and_proof(
    backend, source, target, expected
):
    events: list[tuple[str, str, tuple[str | int, ...]]] = []

    def bind(value, path):
        events.append(("bind", value, path))

    def callback(value, _source, _target):
        assert events[-1][0:2] == ("bind", value)
        events.append(("callback", value, events[-1][2]))
        return value

    result = native_nested_copy(
        Adapter(backend), "v", source, target, convert=callback, prove=callback, bind=bind
    )
    assert result is not None
    assert [path for stage, _value, path in events if stage == "callback"] == expected


def test_metadata_bind_hook_restores_parent_provenance_after_recursive_lambda_reuse():
    paths: dict[str, tuple[str | int, ...]] = {"v": ()}
    leaves: list[tuple[str | int, ...]] = []

    def build(value, source, target, *, proof=False):
        parent = paths[value]

        def bind(child, token):
            paths[child] = parent + token

        result = native_nested_copy(
            Adapter("trino"),
            value,
            source,
            target,
            convert=build,
            prove=lambda item, left, right: build(item, left, right, proof=True),
            bind=bind,
        )
        if result is not None:
            return result[1 if proof else 0]
        leaves.append(paths[value])
        return "TRUE" if proof else f"CAST({value} AS {target})"

    build("v", "ARRAY(ARRAY(VARCHAR))", "ARRAY(ARRAY(BIGINT))")
    assert leaves
    assert all(path == ("array", "array") for path in leaves)


def test_named_dictionary_tuple_reorders_values_and_binds_original_source_field_indices():
    adapter, convert, prove = _policies("ch")
    paths: list[tuple[str | int, ...]] = []
    result = native_nested_copy(
        adapter,
        "v",
        "Tuple(a Int64,b String)",
        "Tuple(b Int64,a String)",
        convert=convert,
        prove=prove,
        bind=lambda _sql, path: paths.append(path),
        mapping_source=True,
    )
    assert result is not None
    converted, valid = result
    assert _evaluate(converted, (1, "02"), "ch") == (2, "1")
    assert _evaluate(valid, (1, "02"), "ch") is True
    assert paths == [("tuple", index) for index in (2, 2, 1, 1)]


@pytest.mark.parametrize(
    ("value", "accepted"),
    [(("1", 2), True), (("200", 2), True), (("keep", 2), True), (("1", 128), False)],
)
def test_named_dictionary_tuple_validates_destination_order_after_authoritative_prepass(
    value, accepted
):
    adapter, convert, prove = _policies("ch")
    converted, valid = native_nested_copy(
        adapter,
        "v",
        "Tuple(a String,b Int64)",
        "Tuple(b Int8,a String)",
        convert=convert,
        prove=prove,
        mapping_source=True,
    )
    # The authoritative dictionary prepass selects by destination name before
    # profiling its normalized positional tuple.
    assert _evaluate(converted, value, "ch") == (value[1], value[0])
    assert _evaluate(valid, value, "ch") is accepted


def test_positional_named_tuple_carrier_does_not_reorder_by_field_name():
    converted, valid = _plan("ch", "Tuple(a Int64,b String)", "Tuple(b Int64,a String)")
    assert _evaluate(converted, (1, "02"), "ch") == (1, "02")
    assert _evaluate(valid, (1, "02"), "ch") is True


def test_named_dictionary_tuple_rejects_mismatched_destination_names_from_metadata():
    adapter, convert, prove = _policies("ch")
    with pytest.raises(InvalidSqlInputError, match="fields must match"):
        native_nested_copy(
            adapter,
            "v",
            "Tuple(a Int64,b String)",
            "Tuple(c Int64,a String)",
            convert=convert,
            prove=prove,
            mapping_source=True,
        )
