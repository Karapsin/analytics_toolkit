"""Native snapshots encode text before connector precision can narrow sources."""

from __future__ import annotations

import pytest
from analytics_toolkit.sql.backends import native_text_projection as projection
from analytics_toolkit.sql.connection.errors import InvalidSqlInputError
from sqlglot import parse_one

from tests.sql.backends.trino.native_temporal_wire import WireExpressionEngine
from tests.sql.backends.trino.native_text_temporal import NativeTimestamp


class Adapter:
    backend = "trino"

    @staticmethod
    def quote_identifier(value):
        return '"' + value.replace('"', '""') + '"'

    def __getattr__(self, name):
        message = f"Projection planning must not access driver data: {name}"
        raise AssertionError(message)


def _selected(query, values):
    tree = parse_one(query, read="trino")
    engine = WireExpressionEngine()
    return {item.alias: engine.evaluate(item.this, values) for item in tree.expressions}


def test_non_trino_projection_is_an_independent_metadata_copy():
    adapter = Adapter()
    adapter.backend = "gp"
    schema = {"payload": "TIMESTAMP(12)"}
    result = projection.preproject_native_text(
        adapter, "SELECT payload FROM source", schema, {"payload": "TEXT"}
    )
    assert result.query == "SELECT payload FROM source"
    assert result.storage_types == schema
    assert result.storage_types is not schema
    assert result.encoded_columns == ()
    assert result.wire_columns == ()
    assert result.validity_columns == {}


def test_plain_nontext_columns_keep_original_query_and_native_metadata():
    result = projection.preproject_native_text(
        Adapter(), "SELECT 1 AS payload", {"payload": "BIGINT"}, {}
    )
    assert result.query == "SELECT 1 AS payload"
    assert result.storage_types == {"payload": "BIGINT"}
    assert result.encoded_columns == ()
    assert result.wire_columns == ()


@pytest.mark.parametrize(
    ("native", "value"),
    [
        ("TIMESTAMP(12)", NativeTimestamp.from_wire("1969-12-31 23:59:59.123456789012")),
        (
            "ARRAY(TIMESTAMP(12))",
            [NativeTimestamp.from_wire("2001-02-03 04:05:06.123456789012"), None],
        ),
        (
            "ROW(stamp TIMESTAMP(12), raw VARBINARY, document JSON)",
            (NativeTimestamp.from_wire("2001-02-03 04:05:06.123456789012"), b"\x00\xff", None),
        ),
        (
            "MAP(TIMESTAMP(12),ARRAY(TIME(12)))",
            {
                NativeTimestamp.from_wire("2001-02-03 04:05:06.123456789012"): [
                    "12:30:45.123456789012",
                    None,
                ]
            },
        ),
    ],
)
def test_projection_snapshots_text_and_typed_temporals_from_one_original_query(native, value):
    original = "SELECT * FROM SOURCE_SENTINEL"
    types = {"as_text": native, "as_native": native, "ordinary": "BIGINT"}
    result = projection.preproject_native_text(
        Adapter(), original, types, {"as_text": "VARCHAR", "as_native": native}
    )
    assert result.query.count(original) == 1
    assert result.encoded_columns == ("as_text",)
    assert result.wire_columns == ("as_native",)
    assert result.storage_types["as_text"] == "VARCHAR"
    assert result.storage_types["as_native"] == "VARCHAR"
    assert result.storage_types["ordinary"] == "BIGINT"
    rows = _selected(result.query, {"as_text": value, "as_native": value, "ordinary": 7})
    assert isinstance(rows["as_text"], str)
    assert isinstance(rows["as_native"], str)
    restored = projection.restore_native_wire_query(
        Adapter(), "SELECT * FROM owned_stage", types, result.wire_columns
    )
    actual = _selected(restored, rows)
    assert actual["as_native"] == value
    assert actual["as_text"] == rows["as_text"]
    assert actual["ordinary"] == 7
    assert types == {"as_text": native, "as_native": native, "ordinary": "BIGINT"}


def test_invalid_carrier_persists_false_sidecar_without_evaluating_encoder(monkeypatch):
    monkeypatch.setattr(
        projection,
        "native_text_copy_expression",
        lambda *_args, **_kwargs: "CAST(CAST('invalid' AS BIGINT) AS VARCHAR)",
    )
    monkeypatch.setattr(
        projection,
        "native_text_copy_condition",
        lambda _adapter, _value, native, **_kwargs: "FALSE" if native == "BOOLEAN" else "TRUE",
    )
    sources = {"payload": "BOOLEAN", "_ATK_SOURCE_VALID_0": "BIGINT"}
    targets = {"payload": "VARCHAR", "_atk_source_valid_0_": "BIGINT"}
    result = projection.preproject_native_text(
        Adapter(), "SELECT * FROM SOURCE_SENTINEL", sources, targets
    )
    assert result.validity_columns == {"payload": "_atk_source_valid_0__"}
    assert result.storage_types["_atk_source_valid_0__"] == "BOOLEAN"
    row = _selected(result.query, {"payload": True, "_ATK_SOURCE_VALID_0": 1})
    assert row["payload"] is None
    assert row["_atk_source_valid_0__"] is False


@pytest.mark.parametrize("condition", [None, "TRUE"])
def test_trivial_validity_proofs_do_not_add_sidecars(monkeypatch, condition):
    monkeypatch.setattr(
        projection, "native_text_copy_condition", lambda *_args, **_kwargs: condition
    )
    result = projection.preproject_native_text(
        Adapter(), "SELECT true AS payload", {"payload": "BOOLEAN"}, {"payload": "VARCHAR"}
    )
    assert result.encoded_columns == ("payload",)
    assert result.validity_columns == {}
    assert result.storage_types == {"payload": "VARCHAR"}


def test_projection_forwards_original_metadata_and_context(monkeypatch):
    calls: list[tuple[Adapter, str, str, str, dict[str, object]]] = []
    context = {"owned": True}

    def encode(adapter, value, source_type, target_type, **kwargs):
        calls.append((adapter, value, source_type, target_type, kwargs))
        return "'encoded'"

    monkeypatch.setattr(projection, "native_text_copy_expression", encode)
    adapter = Adapter()
    projection.preproject_native_text(
        adapter, "SELECT stamp", {"stamp": "TIMESTAMP(12)"}, {"stamp": "VARCHAR"}, context=context
    )
    assert calls == [
        (adapter, 'native_source."stamp"', "TIMESTAMP(12)", "VARCHAR", {"context": context})
    ]


@pytest.mark.parametrize(
    ("value", "condition", "accepted"),
    [(None, "NULL", True), (True, "NULL", False), (True, "1 = 1", True)],
)
def test_validity_sidecars_normalize_null_input_and_unknown_predicates(
    monkeypatch, value, condition, accepted
):
    monkeypatch.setattr(
        projection, "native_text_copy_condition", lambda *_args, **_kwargs: condition
    )
    result = projection.preproject_native_text(
        Adapter(), "SELECT payload", {"payload": "BOOLEAN"}, {"payload": "VARCHAR"}
    )
    row = _selected(result.query, {"payload": value})
    assert row[result.validity_columns["payload"]] is accepted
    if value is None or not accepted:
        assert row["payload"] is None
    else:
        assert isinstance(row["payload"], str)


def test_missing_text_codec_fails_before_any_database_access():
    with pytest.raises(InvalidSqlInputError, match="codec"):
        projection.preproject_native_text(
            Adapter(), "SELECT payload", {"payload": "GEOMETRY"}, {"payload": "VARCHAR"}
        )


def test_wire_restoration_rejects_unavailable_metadata_policy(monkeypatch):
    monkeypatch.setattr(projection, "restore_expression", lambda *_args: None)
    with pytest.raises(InvalidSqlInputError, match="restoration"):
        projection.restore_native_wire_query(
            Adapter(), "SELECT * FROM owned_stage", {"payload": "TIMESTAMP(12)"}, ("payload",)
        )


def test_without_wire_columns_restoration_preserves_query():
    assert (
        projection.restore_native_wire_query(Adapter(), "SELECT * FROM owned_stage", {}, ())
        == "SELECT * FROM owned_stage"
    )


def test_raw_checkpoint_keeps_exact_temporal_wire_without_python_carrier_rules(monkeypatch):
    def unused(*_args, **_kwargs):
        pytest.fail("The old raw native route did not decode or validate Python carriers")

    monkeypatch.setattr(projection, "native_text_copy_expression", unused)
    monkeypatch.setattr(projection, "native_text_copy_condition", unused)
    native = "TIMESTAMP(12)"
    value = NativeTimestamp.from_wire("2001-02-03 04:05:06.123456789012")
    result = projection.preproject_native_text(
        Adapter(),
        "SELECT payload FROM SOURCE_SENTINEL",
        {"payload": native},
        {"payload": native},
        context={"_native_raw_replay": True},
    )
    assert result.encoded_columns == ()
    assert result.wire_columns == ("payload",)
    assert result.validity_columns == {}
    assert result.storage_types == {"payload": "VARCHAR"}
    stored = _selected(result.query, {"payload": value})
    assert stored == {"payload": "2001-02-03 04:05:06.123456789012"}
    query = projection.restore_native_wire_query(
        Adapter(), "SELECT payload FROM owned_stage", {"payload": native}, result.wire_columns
    )
    assert _selected(query, stored) == {"payload": value}
