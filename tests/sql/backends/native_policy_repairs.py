"""Compare shared native policy repairs with actual decoded writer boundaries."""

from __future__ import annotations

import math
from types import SimpleNamespace

import pytest
from analytics_toolkit.sql.backends import native_copy_validation, native_text_context, nested_types
from analytics_toolkit.sql.backends.ch import (
    codec_registry,
    native_json_replay,
    native_json_timezone_descriptor,
)
from analytics_toolkit.sql.backends.ch.numeric_text import convert_numeric_text
from analytics_toolkit.sql.backends.native_copy_budget import require_native_query_size
from analytics_toolkit.sql.backends.native_copy_precision import native_copy_expression
from analytics_toolkit.sql.backends.native_copy_source import native_copy_source
from analytics_toolkit.sql.backends.native_copy_validation import (
    native_copy_condition,
    native_copy_query,
    validate_native_copy,
)
from analytics_toolkit.sql.backends.native_text_projection import preproject_native_text
from analytics_toolkit.sql.backends.nested_types import nested_descriptor
from analytics_toolkit.sql.connection.errors import InvalidSqlInputError
from sqlglot import exp, parse_one

from tests.sql.backends.native_copy_semantics import ScalarEngine, _sqlite_expression
from tests.sql.backends.native_nested_copy import _evaluate


def _adapter(backend):
    return SimpleNamespace(backend=backend, quote_identifier=lambda name: f'"{name}"')


def _rows(engine, query):
    tree = parse_one(
        query, read={"gp": "postgres", "ch": "clickhouse", "trino": "trino"}[engine.backend]
    )
    for node in reversed(list(tree.walk())):
        replacement = _sqlite_expression(node, engine.backend)
        if replacement is not node:
            node.replace(replacement)
    return engine.connection.execute(tree.sql(dialect="sqlite")).fetchall()


def test_nullable_boolean_integer_publication_preserves_null_not_zero():
    engine = ScalarEngine("ch", [None, True, False])
    try:
        source, target = {"payload": "Nullable(Bool)"}, {"payload": "Nullable(Int8)"}
        validate_native_copy(engine.adapter(), engine, "checkpoint", source, target)
        assert _rows(engine, native_copy_query(engine.adapter(), "checkpoint", source, target)) == [
            (None,),
            (1,),
            (0,),
        ]
    finally:
        engine.close()


def test_clickhouse_numeric_text_preserves_negative_zero_sign():
    engine = ScalarEngine("ch", ["-0.0"])
    try:
        query = native_copy_query(
            engine.adapter(), "checkpoint", {"payload": "String"}, {"payload": "Float64"}
        )
        actual = float(_rows(engine, query)[0][0])
        expected = convert_numeric_text("-0.0", "Float64")[1]
        assert math.copysign(1, actual) == math.copysign(1, expected) == -1
    finally:
        engine.close()


def test_clickhouse_float32_text_validates_original_double_magnitude():
    value = "3.4028235e38"
    with pytest.raises(ValueError, match="finite value"):
        convert_numeric_text(value, "Float32")
    engine = ScalarEngine("ch", [value])
    try:
        with pytest.raises(InvalidSqlInputError, match="not lossless"):
            validate_native_copy(
                engine.adapter(),
                engine,
                "checkpoint",
                {"payload": "String"},
                {"payload": "Float32"},
            )
    finally:
        engine.close()


def test_trino_finite_overflow_is_not_explicit_infinity_admission():
    engine = ScalarEngine("trino", ["1e1000"])
    try:
        with pytest.raises(InvalidSqlInputError, match="not lossless"):
            validate_native_copy(
                engine.adapter(),
                engine,
                "checkpoint",
                {"payload": "VARCHAR"},
                {"payload": "DOUBLE"},
            )
    finally:
        engine.close()


def test_trino_bigint_exclusive_limit_uses_parseable_decimal_literal():
    condition = native_copy_condition(_adapter("trino"), "payload", "BOOLEAN", "BIGINT")
    tree = parse_one(condition, read="trino")
    assert "DECIMAL '9223372036854775808'" in condition
    assert all(
        int(item.this) <= 2**63 - 1
        for item in tree.find_all(exp.Literal)
        if item.is_int and not item.is_string and not isinstance(item.parent, exp.Neg)
    )


def test_nested_lambda_cannot_inherit_unrelated_physical_preencoded_column():
    source, target = "ARRAY(BOOLEAN)", "ARRAY(VARCHAR)"
    context = {"preencoded_text": ("_atk_nested_item",)}
    expression = native_copy_expression(
        _adapter("trino"), "payload", source, target, context=context, source_sql="v"
    )
    actual = _evaluate(expression, [True, None])
    assert actual[1] is None
    assert actual[0] != "true"
    assert '"bool",true' in actual[0]


@pytest.mark.parametrize(
    ("source", "target"),
    [("Tuple(x Int64)", "Tuple(x String)"), ("Array(Tuple(x Int64))", "Array(Tuple(x String))")],
)
def test_http_json_bytes_cannot_be_admitted_as_structured_tuple(source, target):
    with pytest.raises(InvalidSqlInputError, match="binary data"):
        native_copy_expression(
            _adapter("ch"),
            "payload",
            source,
            target,
            context={"driver": "http", "tuple_format": "json"},
        )


def test_clickhouse_logical_storage_alias_uses_effective_signed_carrier():
    effective, source = native_copy_source(
        _adapter("ch"),
        "payload",
        "SimpleAggregateFunction(max, UInt64)",
        context={"driver": "http", "registered_formats": {"uint64": "signed"}},
    )
    assert effective == "Int64"
    assert "reinterpretAsInt64" in source


def test_integer_datetime64_conversion_uses_declared_scale_ticks():
    expression = native_copy_expression(_adapter("ch"), "payload", "Int64", "DateTime64(3)")
    assert "fromUnixTimestamp64Milli" in expression
    assert "* 1)" in expression
    condition = native_copy_condition(_adapter("ch"), "payload", "Int64", "DateTime64(3)")
    assert "10413791999999" in condition


def test_gp_binary_and_json_proof_follow_authoritative_source_family():
    rejected = native_copy_condition(_adapter("gp"), "payload", "TEXT", "BYTEA")
    accepted = native_copy_condition(_adapter("gp"), "payload", "JSON", "JSONB")
    assert "FALSE" in rejected
    assert not list(parse_one(accepted, read="postgres").find_all(exp.EQ))


def test_gp_array_conversion_keeps_every_rank_and_original_bounds():
    adapter = _adapter("gp")
    expression = native_copy_expression(adapter, "_atk_copy_array_i1", "BOOLEAN[]", "TEXT[]")
    proof = native_copy_condition(adapter, "_atk_copy_array_i1", "TEXT[]", "INTEGER[]")
    assert 'pg_catalog.array_dims("_atk_copy_array_i1")' in expression
    assert "'='" in expression
    assert '"bool"' in expression
    assert "_atk_copy_array__i6" in expression
    assert "pg_catalog.generate_subscripts" in proof
    assert "regexp_replace" in proof
    assert parse_one(expression, read="postgres") is not None
    assert parse_one(proof, read="postgres") is not None


def test_trino_null_only_and_nested_text_values_have_connector_safe_types():
    projection = preproject_native_text(
        _adapter("trino"),
        "SELECT * FROM source",
        {"nil": "UNKNOWN", "items": "ARRAY(JSON)"},
        {"nil": "BIGINT", "items": "ARRAY(VARCHAR)"},
    )
    assert projection.converted_types == {"nil": "BIGINT", "items": "ARRAY(VARCHAR)"}
    assert projection.storage_types["nil"] == "BIGINT"
    assert projection.storage_types["items"] == "ARRAY(VARCHAR)"
    assert "json_format" in projection.query


def test_trino_reader_validity_is_checked_on_passthrough_date():
    projection = preproject_native_text(
        _adapter("trino"), "SELECT * FROM source", {"day": "DATE"}, {"day": "DATE"}
    )
    assert "day" in projection.validity_columns
    assert projection.storage_types["day"] == "DATE"


@pytest.mark.parametrize(
    "context", [{"max_query_size": 10}, {"max_query_size": 100, "target_max_query_size": 10}]
)
def test_clickhouse_statement_budget_rejects_full_utf8_query_before_execution(context):
    adapter = _adapter("ch")
    with pytest.raises(InvalidSqlInputError, match="explicit SQL conversion"):
        native_copy_query(
            adapter, "owned", {"payload": "Int64"}, {"payload": "Int64"}, context=context
        )
    require_native_query_size(adapter, "é" * 5, context)
    with pytest.raises(InvalidSqlInputError, match="query-size budget"):
        require_native_query_size(adapter, "é" * 6, context)


def test_only_clickhouse_positive_statement_budgets_are_enforced():
    for backend, context in [("gp", {"max_query_size": 1}), ("ch", {"max_query_size": 0})]:
        require_native_query_size(_adapter(backend), "SELECT data FROM owned", context)


def test_validation_measures_count_wrapper_before_executing_proof(monkeypatch):
    adapter = _adapter("ch")
    adapter.build_source_count_sql = lambda query, **kwargs: (
        "SELECT COUNT(*) FROM (" + query + ") AS " + "x" * 200
    )
    adapter.count_source_rows = lambda *args, **kwargs: pytest.fail(
        "Oversized proof must not execute"
    )
    monkeypatch.setattr(
        native_copy_validation, "native_copy_condition", lambda *args, **kwargs: "FALSE"
    )
    with pytest.raises(InvalidSqlInputError, match="query-size budget"):
        validate_native_copy(
            adapter,
            object(),
            "owned",
            {"payload": "Int64"},
            {"payload": "Int64"},
            context={"max_query_size": 200},
        )


def test_raw_copy_does_not_inspect_unused_source_or_writer_codecs(monkeypatch):
    def unexpected(*args, **kwargs):
        pytest.fail("Raw SQL semantics do not invoke a decoded carrier")

    monkeypatch.setattr(native_text_context, "require_ch_codec_registry", unexpected)
    monkeypatch.setitem(native_text_context._CAPTURERS, "ch", unexpected)
    cache = {"_native_raw_replay": True, "native_dynamic_types": {("payload",): ("String",)}}
    assert (
        native_text_context.bind_native_text_context(
            cache,
            SimpleNamespace(backend="ch", driver="http"),
            object(),
            {"payload": "String"},
            source_types={"payload": "Dynamic"},
        )
        is None
    )


def test_retry_ignores_unused_http_formats_but_rejects_used_format_changes(monkeypatch):
    formats = {"int64": "native", "date": "native"}
    monkeypatch.setitem(
        native_text_context._CAPTURERS,
        "ch",
        lambda *args: {"driver": "http", "registered_formats": dict(formats)},
    )
    config = SimpleNamespace(backend="ch", driver="http")
    cache = {}
    arguments = (cache, config, object(), {"payload": "String"})
    native_text_context.bind_native_text_context(*arguments, source_types={"payload": "Int64"})
    formats["date"] = "int"
    native_text_context.bind_native_text_context(*arguments, source_types={"payload": "Int64"})
    formats["int64"] = "string"
    with pytest.raises(InvalidSqlInputError, match="Source text encoding context differs"):
        native_text_context.bind_native_text_context(*arguments, source_types={"payload": "Int64"})


def test_json_writer_receipt_binds_independent_target_connection_and_retry(monkeypatch):
    monkeypatch.setitem(native_text_context._CAPTURERS, "ch", lambda *args: {"driver": "http"})
    calls = []

    def capture(driver, *, connection, config):
        calls.append((driver, connection, config))
        return {"json_writer_serializer": connection.serializer}

    monkeypatch.setattr(native_json_replay, "capture_json_writer_metadata", capture)
    source_config = SimpleNamespace(backend="ch", driver="http", settings={})
    target_config = SimpleNamespace(backend="ch", driver="native", settings={})
    source, target = object(), SimpleNamespace(serializer="native_v2")
    cache = {"native_decoded_replay": True}
    native_text_context.bind_native_text_context(
        cache,
        source_config,
        source,
        {"payload": "JSON"},
        source_types={"payload": "JSON"},
        target_config=target_config,
        target_connection=target,
    )
    assert calls == [("native", target, target_config)]
    target.serializer = "python"
    with pytest.raises(
        InvalidSqlInputError, match="Destination JSON writer encoding context differs"
    ):
        native_text_context.bind_native_text_context(
            cache,
            source_config,
            source,
            {"payload": "JSON"},
            source_types={"payload": "JSON"},
            target_config=target_config,
            target_connection=target,
        )


def test_saved_gp_source_session_does_not_change_retry_baseline():
    baseline = {"gp_session": {"timezone": "UTC"}}
    cache = {
        "native_text_context": baseline,
        "native_source_session": {"timezone": "America/New_York"},
    }
    assert (
        native_text_context.resolved_native_text_context(cache)["gp_session"]["timezone"]
        == "America/New_York"
    )
    assert baseline == {"gp_session": {"timezone": "UTC"}}


@pytest.mark.parametrize(
    "native", ["Tuple()", "Tuple ( )", "Nullable(Tuple())", "LowCardinality(Tuple( ))"]
)
def test_empty_tuple_descriptor_does_not_require_sdk_parser_support(monkeypatch, native):
    monkeypatch.setattr(
        nested_types,
        "parse_one",
        lambda *args, **kwargs: pytest.fail("The native grammar already parsed an empty Tuple"),
    )
    assert nested_descriptor(native) == ("tuple", [])


def test_discovered_temporal_rules_and_typed_json_do_not_mutate_decoder_baseline(monkeypatch):
    identity = ["rules-one"]
    monkeypatch.setattr(
        native_json_timezone_descriptor,
        "canonical_timezone_rule_identity",
        lambda name: identity[0],
    )
    monkeypatch.setitem(native_text_context._CAPTURERS, "ch", lambda *args: {"driver": "native"})
    config = SimpleNamespace(backend="ch", driver="native")
    cache = {}
    baseline = native_text_context.bind_native_text_context(
        cache, config, object(), {"payload": "String"}, source_types={"payload": "Dynamic"}
    )
    member = "JSON(stamp DateTime64(3, 'Europe/Berlin'))"
    cache["native_dynamic_types"] = {("payload",): (member,)}
    resolved = native_text_context.resolved_native_text_context(cache)
    assert resolved["canonical_timezone_rules"] == {"Europe/Berlin": "rules-one"}
    assert resolved["json_declared_types"][("payload", "dynamic", member)] == {
        "stamp": "DateTime64(3, 'Europe/Berlin')"
    }
    assert baseline == {"driver": "native"}
    native_text_context.bind_native_text_context(
        cache, config, object(), {"payload": "String"}, source_types={"payload": "Dynamic"}
    )
    identity[0] = "rules-two"
    with pytest.raises(InvalidSqlInputError, match="Canonical timezone rules differ"):
        native_text_context.resolved_native_text_context(cache)


@pytest.mark.parametrize("temporal", [False, True])
def test_source_timezone_probe_guards_only_its_actual_string_control_codec(monkeypatch, temporal):
    inspected = []
    commands = []

    def issue(driver, types, **kwargs):
        inspected.append(tuple(types))
        return "Custom metadata String decoder" if tuple(types) == ("String",) else None

    monkeypatch.setattr(codec_registry, "used_codec_registry_issue", issue)
    config = SimpleNamespace(backend="ch", driver="native", settings={})
    connection = SimpleNamespace(command=commands.append)
    sources = {"payload": "JSON" if temporal else "Int64"}
    arguments = ({}, config, connection, {"payload": "Int64"})
    options = {
        "source_types": sources,
        "source_query": "SELECT payload FROM source SETTINGS session_timezone='UTC'",
    }
    if temporal:
        with pytest.raises(InvalidSqlInputError, match="Custom metadata String"):
            native_text_context.bind_native_text_context(*arguments, **options)
        assert ("String",) in inspected
    else:
        native_text_context.bind_native_text_context(*arguments, **options)
        assert ("String",) not in inspected
    assert commands == []
