"""Exercise exact-text dispatch and aggregate validation at the backend boundary."""

from types import SimpleNamespace

import pytest
from analytics_toolkit.sql.backends import native_copy_validation, native_text_dispatch
from analytics_toolkit.sql.backends.ch.native_source_carrier import StringCarrier
from analytics_toolkit.sql.backends.native_copy_pending import require_supported_native_text_copy
from analytics_toolkit.sql.backends.native_copy_validation import (
    native_copy_query,
    validate_native_copy,
)
from analytics_toolkit.sql.connection.errors import InvalidSqlInputError
from sqlglot import exp, parse_one

from .native_copy_semantics import ScalarEngine


@pytest.mark.parametrize("width", [3, 40])
def test_exact_encoding_width_is_checked_after_encoding(monkeypatch, width):
    envelope = '{"value":["bool",true]}'
    monkeypatch.setattr(
        native_text_dispatch,
        "import_module",
        lambda module: SimpleNamespace(native_text_expression=lambda *args: f"'{envelope}'"),
    )
    engine = ScalarEngine("trino", [1])
    try:
        if width < len(envelope):
            with pytest.raises(InvalidSqlInputError, match="not lossless"):
                validate_native_copy(
                    engine.adapter(),
                    engine,
                    "checkpoint",
                    {"payload": "BOOLEAN"},
                    {"payload": f"VARCHAR({width})"},
                )
        else:
            validate_native_copy(
                engine.adapter(),
                engine,
                "checkpoint",
                {"payload": "BOOLEAN"},
                {"payload": f"VARCHAR({width})"},
            )
            projection = native_copy_query(
                engine.adapter(), "checkpoint", {"payload": "BOOLEAN"}, {"payload": "VARCHAR"}
            )
            assert envelope in projection
        assert all("AS BOOLEAN" not in query for query in engine.queries)
    finally:
        engine.close()


def test_exact_encoding_source_validity_is_required_before_population(monkeypatch):
    monkeypatch.setattr(
        native_text_dispatch,
        "import_module",
        lambda module: SimpleNamespace(
            native_text_expression=lambda *args: "'encoded'",
            validation_condition=lambda column, source: f"{column} > 0",
        ),
    )
    engine = ScalarEngine("trino", [-1])
    try:
        with pytest.raises(InvalidSqlInputError, match="not lossless"):
            validate_native_copy(
                engine.adapter(),
                engine,
                "checkpoint",
                {"payload": "TIMESTAMP(6)"},
                {"payload": "VARCHAR"},
            )
    finally:
        engine.close()


@pytest.mark.parametrize("target", ["String", "Nullable(String)"])
@pytest.mark.parametrize("source", ["Float64", "String"])
def test_encoded_null_is_checked_even_for_nonnull_source_and_matching_metadata(
    monkeypatch, source, target
):
    # Unpatched SDK float NaN becomes Python None before typed-text conversion;
    # the SQL source itself remains a nonnull float value.
    monkeypatch.setattr(
        native_text_dispatch,
        "import_module",
        lambda module: SimpleNamespace(native_text_expression=lambda *args: "NULL"),
    )
    engine = ScalarEngine("ch", ["NaN"])
    try:
        if target == "String":
            with pytest.raises(InvalidSqlInputError, match="not lossless"):
                validate_native_copy(
                    engine.adapter(),
                    engine,
                    "checkpoint",
                    {"payload": source},
                    {"payload": target},
                )
        else:
            validate_native_copy(
                engine.adapter(),
                engine,
                "checkpoint",
                {"payload": source},
                {"payload": target},
            )
        assert engine.queries
    finally:
        engine.close()


def test_encoded_nonnull_carrier_does_not_inherit_raw_source_sql_null(monkeypatch):
    monkeypatch.setattr(
        native_text_dispatch,
        "import_module",
        lambda module: SimpleNamespace(native_text_expression=lambda *args: "'None'"),
    )
    engine = ScalarEngine("ch", [None])
    try:
        validate_native_copy(
            engine.adapter(),
            engine,
            "checkpoint",
            {"payload": "Nullable(Float64)"},
            {"payload": "String"},
        )
    finally:
        engine.close()


def test_clickhouse_transport_context_reaches_exact_encoder(monkeypatch):
    received = []

    def encode(column, source, *, context=None):
        received.append((column, source, context))
        return "'carrier'"

    monkeypatch.setattr(
        native_text_dispatch,
        "import_module",
        lambda module: SimpleNamespace(native_text_expression=encode),
    )
    adapter = SimpleNamespace(backend="ch", quote_identifier=lambda name: f'"{name}"')
    context = {"driver": "native", "client_settings": {"strings_as_bytes": True}}
    require_supported_native_text_copy(
        adapter, {"payload": "Tuple(name String)"}, {"payload": "String"}, context=context
    )
    query = native_copy_query(
        adapter,
        "checkpoint",
        {"payload": "Tuple(name String)"},
        {"payload": "String"},
        context=context,
    )
    frozen = {
        **context,
        "_native_copy_path": ("payload",),
        "_selected_source_column": "payload",
    }
    assert received == [
        ('"payload"', "Tuple(name String)", context),
        ('"payload"', "Tuple(name String)", frozen),
    ]
    assert received[1][2] is not context
    assert context == {"driver": "native", "client_settings": {"strings_as_bytes": True}}
    assert "'carrier'" in query


@pytest.mark.parametrize("options", [{"resolved_type": "DOUBLE PRECISION"}, {"raw_text": True}])
def test_gp_domain_wire_policy_reaches_both_encoder_and_source_validation(monkeypatch, options):
    received = {"encoding": [], "validation": []}

    def encode(column, source, **kwargs):
        received["encoding"].append((column, source, kwargs))
        return "'domain-carrier'"

    def validate(column, source, **kwargs):
        received["validation"].append((column, source, kwargs))
        return "TRUE"

    monkeypatch.setattr(
        native_text_dispatch,
        "import_module",
        lambda module: SimpleNamespace(
            native_text_expression=encode, validation_condition=validate
        ),
    )
    context = {"gp_types": {"analytics.float_domain": options, "other_domain": {"raw_text": True}}}
    source = {"payload": "analytics.float_domain"}
    target = {"payload": "TEXT"}
    engine = ScalarEngine("gp", [1])
    try:
        expected = ('"payload"', "analytics.float_domain", options)
        require_supported_native_text_copy(engine.adapter(), source, target, context=context)
        assert received["encoding"] == [expected]
        received["encoding"].clear()
        validate_native_copy(
            engine.adapter(), engine, "checkpoint", source, target, context=context
        )
        assert received["validation"] == [expected]
        assert received["encoding"]
        assert all(call == expected for call in received["encoding"])
        received["encoding"].clear()
        query = native_copy_query(engine.adapter(), "checkpoint", source, target, context=context)
        assert received["encoding"] == [expected]
        assert "'domain-carrier'" in query
    finally:
        engine.close()


def test_missing_encoder_never_enables_native_cast_as_exact_text(monkeypatch):
    def missing(module):
        raise ModuleNotFoundError(name=module)

    monkeypatch.setattr(native_text_dispatch, "import_module", missing)
    adapter = SimpleNamespace(backend="ch", quote_identifier=lambda name: name)
    with pytest.raises(InvalidSqlInputError, match="cannot fall back to Python"):
        require_supported_native_text_copy(
            adapter, {"payload": "Array(Int64)"}, {"payload": "String"}
        )
    with pytest.raises(InvalidSqlInputError, match="cannot fall back to Python"):
        require_supported_native_text_copy(adapter, {"payload": "Int64"}, {"payload": "String"})


def test_encoder_dependency_failure_is_not_hidden_as_unsupported(monkeypatch):
    def missing(module):
        raise ModuleNotFoundError(name="encoder_dependency")

    monkeypatch.setattr(native_text_dispatch, "import_module", missing)
    with pytest.raises(ModuleNotFoundError) as raised:
        native_text_dispatch.native_text_copy_expression(
            SimpleNamespace(backend="ch"), "payload", "Array(Int64)", "String"
        )
    assert raised.value.name == "encoder_dependency"


def test_nontext_and_unknown_backend_do_not_load_encoders(monkeypatch):
    def unexpected(module):
        pytest.fail("nontext targets must not load an encoder")

    monkeypatch.setattr(native_text_dispatch, "import_module", unexpected)
    assert (
        native_text_dispatch.native_text_copy_expression(
            SimpleNamespace(backend="ch"), "payload", "Bool", "FixedString(8)"
        )
        is None
    )
    adapter = SimpleNamespace(backend="other")
    assert (
        native_text_dispatch.native_text_copy_expression(adapter, "payload", "Bool", "TEXT") is None
    )
    assert native_text_dispatch.native_text_copy_condition(adapter, "payload", "Bool") is None


@pytest.mark.parametrize("target", ["String", "FixedString(8)"])
def test_unsupported_clickhouse_string_codec_cannot_bypass_exact_encoder(monkeypatch, target):
    monkeypatch.setattr(
        native_text_dispatch,
        "import_module",
        lambda module: SimpleNamespace(native_text_expression=lambda *args, **kwargs: None),
    )
    adapter = SimpleNamespace(backend="ch", quote_identifier=lambda name: name)
    with pytest.raises(InvalidSqlInputError, match="cannot fall back to Python"):
        require_supported_native_text_copy(
            adapter,
            {"payload": "String"},
            {"payload": target},
            context={"driver": "native", "strings_encoding": "cp1251"},
        )


def test_clickhouse_fixed_string_width_uses_decoded_carrier_before_assignment(monkeypatch):
    # HTTP invalid-UTF8 String payload b'\xff' decodes to hex text 'ff'.
    monkeypatch.setattr(
        native_text_dispatch,
        "import_module",
        lambda module: SimpleNamespace(native_text_expression=lambda *args: "'ff'"),
    )
    monkeypatch.setattr(
        native_copy_validation,
        "string_carrier",
        lambda *args: StringCarrier("'ff'", "'wire'", "FALSE"),
    )
    engine = ScalarEngine("ch", ["raw-wire"])
    try:
        with pytest.raises(InvalidSqlInputError, match="not lossless"):
            validate_native_copy(
                engine.adapter(),
                engine,
                "checkpoint",
                {"payload": "String"},
                {"payload": "FixedString(1)"},
            )
        validate_native_copy(
            engine.adapter(),
            engine,
            "checkpoint",
            {"payload": "String"},
            {"payload": "FixedString(2)"},
        )
        query = native_copy_query(
            engine.adapter(), "checkpoint", {"payload": "String"}, {"payload": "FixedString(2)"}
        )
        assert "'ff'" in query
    finally:
        engine.close()


def test_identical_fixed_string_declarations_still_validate_expanded_wire_carrier(monkeypatch):
    # A codec expanding one wire byte into two text characters must still
    # prove encoded width even when the native declarations are identical.
    monkeypatch.setattr(
        native_text_dispatch,
        "import_module",
        lambda module: SimpleNamespace(native_text_expression=lambda *args: "'ff'"),
    )
    monkeypatch.setattr(
        native_copy_validation,
        "string_carrier",
        lambda *args: StringCarrier("'ff'", "'wire'", "FALSE"),
    )
    engine = ScalarEngine("ch", ["x"])
    try:
        with pytest.raises(InvalidSqlInputError, match="not lossless"):
            validate_native_copy(
                engine.adapter(),
                engine,
                "checkpoint",
                {"payload": "FixedString(1)"},
                {"payload": "FixedString(1)"},
            )
        assert engine.queries
    finally:
        engine.close()


def test_gp_float_domain_uses_resolved_family_for_conversion_policy():
    engine = ScalarEngine("gp", [1.5])
    context = {"gp_types": {"90001": {"resolved_type": "DOUBLE PRECISION"}}}
    try:
        # GP's historical floating carrier is rejected by integer authority.
        with pytest.raises(InvalidSqlInputError, match="not lossless"):
            validate_native_copy(
                engine.adapter(),
                engine,
                "checkpoint",
                {"payload": "90001"},
                {"payload": "INTEGER"},
                context=context,
            )
        validate_native_copy(
            engine.adapter(),
            engine,
            "checkpoint",
            {"payload": "90001"},
            {"payload": "REAL"},
            context=context,
        )
        assert all("AS 90001" not in query for query in engine.queries)
    finally:
        engine.close()


@pytest.mark.parametrize("values", [["001", "-2", None], [1.5]])
def test_gp_unregistered_domain_uses_raw_text_carrier_grammar(values):
    engine = ScalarEngine("gp", values)
    context = {"gp_types": {"90001": {"raw_text": True}}}
    source, target = {"payload": "90001"}, {"payload": "INTEGER"}
    try:
        if values == [1.5]:
            with pytest.raises(InvalidSqlInputError, match="not lossless"):
                validate_native_copy(
                    engine.adapter(), engine, "checkpoint", source, target, context=context
                )
        else:
            validate_native_copy(
                engine.adapter(), engine, "checkpoint", source, target, context=context
            )
            query = native_copy_query(
                engine.adapter(), "checkpoint", source, target, context=context
            )
            assert "pg_catalog.format('%s', \"payload\")" in query
            assert (
                engine.count_source_rows(engine, f"SELECT * FROM ({query}) WHERE payload IS NULL")
                == 1
            )
        assert all("AS 90001" not in query for query in engine.queries)
    finally:
        engine.close()


def test_gp_custom_registered_decoder_without_metadata_proof_fails_before_count():
    engine = ScalarEngine("gp", [1])
    try:
        with pytest.raises(InvalidSqlInputError, match="custom Greenplum source decoder"):
            validate_native_copy(
                engine.adapter(),
                engine,
                "checkpoint",
                {"payload": "90001"},
                {"payload": "INTEGER"},
                context={"gp_types": {"90001": {}}},
            )
        assert not engine.queries
    finally:
        engine.close()


@pytest.mark.parametrize("value", ["(,)", "()", None])
def test_gp_raw_record_output_distinguishes_all_null_fields_from_sql_null(value):
    engine = ScalarEngine("gp", [value])
    # PostgreSQL record IS NULL tests every field as well as the whole value;
    # the default driver's record text '(,)' is nevertheless a real string.
    engine.connection.create_function(
        "record_is_null", 1, lambda record: record is None or record == "(,)"
    )
    try:
        query = native_copy_query(
            engine.adapter(),
            "checkpoint",
            {"payload": "2249"},
            {"payload": "TEXT"},
            context={"gp_types": {"2249": {"raw_text": True}}},
        )
        assert "pg_catalog.pg_column_size" in query
        expected = "NULL" if value is None else f"'{value}'"
        tree = parse_one(
            f"SELECT * FROM ({query}) WHERE payload IS DISTINCT FROM {expected}", read="postgres"
        )
        for predicate in list(tree.find_all(exp.Is)):
            if isinstance(predicate.expression, exp.Null):
                predicate.replace(
                    exp.Anonymous(this="record_is_null", expressions=[predicate.this.copy()])
                )
        assert engine.count_source_rows(engine, tree.sql(dialect="postgres")) == 0
    finally:
        engine.close()
