"""Same-alias writes keep row payloads entirely in database-owned storage."""

from __future__ import annotations

from contextlib import nullcontext
from copy import deepcopy
from types import SimpleNamespace

import pytest
from analytics_toolkit import sql
from analytics_toolkit.sql.backends.models import SourceColumn
from analytics_toolkit.sql.backends.trino import native_timestamp_storage
from analytics_toolkit.sql.connection.errors import InvalidSqlInputError
from analytics_toolkit.sql.core import type_resolution
from analytics_toolkit.sql.dml import query_input
from clickhouse_connect.datatypes.registry import get_from_name

from tests.sql._support.query_native_assignment import install_query_native
from tests.sql.backends.ch._support.exact_transport import http_query_context, http_source


@pytest.mark.parametrize("entrypoint", ["create_table", "create_sql_table"])
def test_public_native_self_copy_never_profiles_row_values(monkeypatch, entrypoint):
    rows = [(1,), (2,), (3,)]
    database, _aliases, _connect = install_query_native(monkeypatch, rows, native_type="BIGINT")

    warning = (
        pytest.warns(DeprecationWarning, match="deprecated")
        if entrypoint == "create_sql_table"
        else nullcontext()
    )
    with warning:
        result = getattr(sql, entrypoint)(
            "gp",
            "sandbox.events",
            sql="SELECT payload FROM sandbox.events",
            insert_data=True,
            drop_if_exists=True,
            return_metadata=True,
            retry_cnt=1,
            timeout_increment=0,
        )

    assert result.rows == 3
    assert result.metadata.input_count == 3
    assert database.target.rows == [{"payload": row[0]} for row in rows]
    assert database.python_reads == database.bound_rows == []
    assert len(database.source_evaluations) == 1
    assert set(database.tables) == {("sandbox", "events"), ("sandbox", "source_rows")}


def test_native_self_copy_missing_staging_rejects_before_live_mutation(monkeypatch):
    database, _aliases, _connect = install_query_native(
        monkeypatch, [(1,), (2,)], native_type="BIGINT", staging=False
    )
    original = deepcopy(database.target.rows)

    with pytest.raises(InvalidSqlInputError, match="transfer_staging_schema"):
        sql.create_table(
            "gp",
            "sandbox.events",
            sql="SELECT payload FROM sandbox.events",
            insert_data=True,
            drop_if_exists=True,
            retry_cnt=1,
            timeout_increment=0,
        )

    assert database.target.rows == original
    assert database.live_mutations == []
    assert database.python_reads == database.bound_rows == []


def test_native_query_without_checkpoint_needs_no_staging(monkeypatch):
    database, _aliases, _connect = install_query_native(
        monkeypatch, [(1,), (2,)], native_type="BIGINT", exists=False, staging=False
    )

    result = sql.create_table(
        "gp",
        "sandbox.events",
        sql="SELECT payload FROM sandbox.source_rows",
        insert_data=True,
        return_metadata=True,
        retry_cnt=1,
        timeout_increment=0,
    )

    assert result.rows == 2
    assert database.python_reads == database.bound_rows == []
    assert database.target.rows == [{"payload": 1}, {"payload": 2}]


def test_inferred_timestamp_adaptation_uses_native_checkpoint_without_authoritative_schema(
    monkeypatch,
):
    prepared = SimpleNamespace(
        options=SimpleNamespace(to_db_backend="trino", to_db_key="trino", input_resolution={}),
        schema={"value": "TIMESTAMP(9)"},
        state=SimpleNamespace(),
        frozen=False,
    )
    request = query_input.QueryInputRequest(
        "trino", "trino", "sandbox.events", "SELECT value FROM source"
    )
    captured = []
    monkeypatch.setattr(query_input, "freeze_destination_timezone", lambda *args: None)
    monkeypatch.setattr(
        query_input, "prepare_native_checkpoint", lambda *args: captured.append(args)
    )
    ref = {"connection": object()}
    query_input._prepare_native_query_input(
        prepared,
        request,
        [SourceColumn("value", "TIMESTAMP(12)")],
        ref,
        ref,
    )
    assert prepared.frozen is True
    assert captured == [(prepared, ref)]
    assert prepared.options.input_resolution["query_python_consumer"] is False


def test_native_missing_source_type_fails_before_decoder_metadata_or_mutation(monkeypatch):
    prepared = SimpleNamespace(options=SimpleNamespace(input_resolution={}))
    request = query_input.QueryInputRequest(
        "gp", "gp", "sandbox.events", "SELECT value FROM source"
    )
    monkeypatch.setattr(
        query_input,
        "bind_native_text_context",
        lambda *args, **kwargs: pytest.fail("metadata should not be needed"),
    )
    with pytest.raises(InvalidSqlInputError, match="complete source type metadata"):
        query_input._prepare_native_query_input(
            prepared,
            request,
            [SourceColumn("value", None)],
            {},
            {},
        )


@pytest.mark.parametrize("native", ["Dynamic", "JSON"])
def test_dynamic_text_defers_only_its_guard_until_native_schema_inventory(monkeypatch, native):
    prepared = SimpleNamespace(
        options=SimpleNamespace(to_db_backend="ch", to_db_key="ch", input_resolution={}),
        schema={"value": "String", "id": "Int64"},
        state=SimpleNamespace(),
        frozen=False,
    )
    request = query_input.QueryInputRequest("ch", "ch", "db.events", "SELECT value, id FROM source")
    guards, checkpoints = [], []
    monkeypatch.setattr(
        query_input, "bind_native_text_context", lambda *args, **kwargs: {"driver": "http"}
    )
    monkeypatch.setattr(
        query_input,
        "require_supported_native_text_copy",
        lambda adapter, source, target, **kwargs: guards.append(target),
    )
    monkeypatch.setattr(query_input, "freeze_destination_timezone", lambda *args: None)
    monkeypatch.setattr(
        query_input, "prepare_native_checkpoint", lambda *args: checkpoints.append(args)
    )
    ref = {"connection": object()}
    query_input._prepare_native_query_input(
        prepared,
        request,
        [SourceColumn("value", native), SourceColumn("id", "Int64")],
        ref,
        ref,
    )
    assert guards == [{"id": "Int64"}]
    key = "native_dynamic_columns" if native == "Dynamic" else "native_json_columns"
    assert prepared.options.input_resolution[key] == {"value"}
    assert prepared.frozen is True
    assert checkpoints == [(prepared, ref)]


def test_direct_native_retry_rebinds_source_decoder_before_any_assignment(monkeypatch):
    resolution = {
        "source_schema": [SourceColumn("value", "BIGINT")],
        "native_text_context": {"gp_source_decoders": ("original",)},
    }
    prepared = SimpleNamespace(
        options=SimpleNamespace(
            to_db_backend="gp",
            from_db_key="gp",
            to_db_key="gp",
            source_sql="SELECT value FROM source",
            input_resolution=resolution,
        ),
        schema={"value": "BIGINT"},
    )
    observed = []

    def changed_decoder(cache, config, connection, schema, **kwargs):
        observed.append((cache, connection, schema, kwargs))
        message = "Source decoder changed"
        raise InvalidSqlInputError(message)

    monkeypatch.setattr(query_input, "bind_native_text_context", changed_decoder)
    monkeypatch.setattr(query_input, "require_frozen_configuration", lambda options: None)
    monkeypatch.setattr(query_input, "freeze_destination_timezone", lambda *args: None)
    monkeypatch.setattr(
        query_input, "requires_query_assignment", lambda *args: pytest.fail("Assignment ran first")
    )
    source, target = {"connection": object()}, {"connection": object()}
    with pytest.raises(InvalidSqlInputError, match="Source decoder changed"):
        query_input._reuse_prepared_query_input(prepared, source, target, {})
    assert observed == [
        (
            resolution,
            source["connection"],
            {"value": "BIGINT"},
            {
                "source_types": {"value": "BIGINT"},
                "source_query": "SELECT value FROM source",
                "target_config": query_input.get_connection_config("gp"),
                "target_connection": target["connection"],
            },
        )
    ]


@pytest.mark.parametrize("unrestricted", [True, False])
def test_equal_precision_timestamp_requires_checkpoint_unless_storage_metadata_proves_safe(
    monkeypatch, unrestricted
):
    prepared = SimpleNamespace(
        options=SimpleNamespace(
            to_db_backend="trino",
            to_db_key="trino",
            target_table="catalog.sandbox.events",
            regular_ddl_properties={"format_version": 3},
            input_resolution={},
        ),
        schema={"value": "TIMESTAMP(9)"},
        state=SimpleNamespace(),
        frozen=False,
    )
    request = query_input.QueryInputRequest(
        "trino", "trino", "catalog.sandbox.events", "SELECT value FROM source"
    )
    metadata, checkpoints = [], []

    def storage(connection, schema, **kwargs):
        metadata.append((connection, schema, kwargs))
        return unrestricted

    monkeypatch.setattr(native_timestamp_storage, "native_timestamp_storage_unrestricted", storage)
    monkeypatch.setattr(type_resolution, "requires_adaptive_resolution", lambda *args: False)
    monkeypatch.setattr(query_input, "freeze_destination_timezone", lambda *args: None)
    monkeypatch.setattr(
        query_input, "prepare_native_checkpoint", lambda *args: checkpoints.append(args)
    )
    ref = {"connection": object()}
    query_input._prepare_native_query_input(
        prepared, request, [SourceColumn("value", "TIMESTAMP(9)")], ref, ref
    )
    assert prepared.frozen is not unrestricted
    assert checkpoints == ([] if unrestricted else [(prepared, ref)])
    assert metadata == [
        (
            ref["connection"],
            prepared.schema,
            {"table": "catalog.sandbox.events", "cache": {}, "properties": {"format_version": 3}},
        )
    ]


def test_direct_timestamp_retry_rejects_lost_unrestricted_storage_proof(monkeypatch):
    prepared = SimpleNamespace(
        options=SimpleNamespace(
            to_db_backend="trino",
            to_db_key="trino",
            target_table="catalog.sandbox.events",
            regular_ddl_properties=None,
            input_resolution={"query_python_consumer": False},
        ),
        schema={"value": "TIMESTAMP(9)"},
    )
    monkeypatch.setattr(query_input, "require_frozen_configuration", lambda *args: None)
    monkeypatch.setattr(
        native_timestamp_storage,
        "native_timestamp_storage_unrestricted",
        lambda *args, **kwargs: False,
    )
    monkeypatch.setattr(
        query_input,
        "freeze_destination_timezone",
        lambda *args: pytest.fail("Storage drift must fail before further submission"),
    )
    ref = {"connection": object()}
    with pytest.raises(InvalidSqlInputError, match="no longer permits direct"):
        query_input._reuse_prepared_query_input(prepared, ref, ref, {})


def test_direct_ch_string_copy_preserves_old_raw_lane_without_a_checkpoint():
    original = "SELECT payload FROM source_evaluated_once"
    prepared = SimpleNamespace(
        options=SimpleNamespace(
            to_db_backend="ch",
            source_sql=original,
            input_resolution={
                "source_schema": [SourceColumn("payload", "String")],
                "native_text_context": {"driver": "http"},
            },
        ),
        schema={"payload": "String"},
    )
    query = query_input.direct_native_query_sql(prepared)
    assert query == original
    assert "native_checkpoint" not in prepared.options.input_resolution
    expected = get_from_name("String").read_column(
        http_source(b"\x01\xff"), 1, http_query_context()
    )[0]
    assert expected == "ff"
    # The old metadata-fit route never used this different decoder result.
    assert expected != b"\xff"


@pytest.mark.parametrize("backend", ["gp", "trino"])
def test_direct_projection_leaves_other_backend_native_queries_intact(backend):
    prepared = SimpleNamespace(
        options=SimpleNamespace(to_db_backend=backend, source_sql="SELECT value FROM source")
    )
    assert query_input.direct_native_query_sql(prepared) == "SELECT value FROM source"


@pytest.mark.parametrize(
    ("native", "context"),
    [
        ("FixedString(1)", {"driver": "native", "strings_encoding": "utf-8"}),
        ("FixedString(1)", {"driver": "native", "strings_encoding": "cp1251"}),
        ("FixedString(1)", {"driver": "http", "fixed_strings_as_bytes": True}),
        ("FixedString(1)", {"driver": "http", "fixed_strings_as_bytes": False}),
        ("Array(FixedString(1))", {"driver": "native", "strings_encoding": "cp1251"}),
    ],
)
@pytest.mark.parametrize("overlap", [False, True])
def test_equal_fixed_type_keeps_raw_disjoint_and_decoded_self_replay_routes(
    monkeypatch, native, context, overlap
):
    prepared = SimpleNamespace(
        options=SimpleNamespace(to_db_backend="ch", to_db_key="ch", input_resolution={}),
        schema={"value": native},
        state=SimpleNamespace(),
        frozen=False,
    )
    request = query_input.QueryInputRequest(
        "ch", "ch", "db.events", "SELECT value FROM source", force_freeze=overlap
    )
    checkpoints = []
    monkeypatch.setattr(query_input, "bind_native_text_context", lambda *args, **kwargs: context)
    monkeypatch.setattr(type_resolution, "requires_adaptive_resolution", lambda *args: False)
    monkeypatch.setattr(query_input, "freeze_destination_timezone", lambda *args: None)
    monkeypatch.setattr(
        query_input, "prepare_native_checkpoint", lambda *args: checkpoints.append(args)
    )
    ref = {"connection": object()}
    query_input._prepare_native_query_input(
        prepared, request, [SourceColumn("value", native)], ref, ref
    )
    assert prepared.frozen is overlap
    assert prepared.options.input_resolution["native_decoded_replay"] is overlap
    assert checkpoints == ([(prepared, ref)] if overlap else [])


@pytest.mark.parametrize(
    ("backend", "source_type", "target_type", "context"),
    [
        ("gp", "704", "TEXT", {"gp_types": {"704": {}}}),
        ("ch", "String", "String", {"driver": "native", "strings_encoding": "shift_jis"}),
    ],
)
def test_owner_chosen_unsupported_codecs_fail_before_checkpoint_or_target_work(
    monkeypatch, backend, source_type, target_type, context
):
    prepared = SimpleNamespace(
        options=SimpleNamespace(to_db_backend=backend, to_db_key=backend, input_resolution={}),
        schema={"value": target_type},
    )
    request = query_input.QueryInputRequest(
        backend, backend, "sandbox.events", "SELECT value FROM source", force_freeze=True
    )
    monkeypatch.setattr(query_input, "bind_native_text_context", lambda *args, **kwargs: context)
    monkeypatch.setattr(
        query_input,
        "freeze_destination_timezone",
        lambda *args: pytest.fail("Rejected codecs must fail before target preparation"),
    )
    monkeypatch.setattr(
        query_input,
        "prepare_native_checkpoint",
        lambda *args: pytest.fail("Rejected codecs must fail before checkpoint mutation"),
    )
    ref = {"connection": object()}
    with pytest.raises(InvalidSqlInputError, match="explicit SQL conversion"):
        query_input._prepare_native_query_input(
            prepared, request, [SourceColumn("value", source_type)], ref, ref
        )


@pytest.mark.parametrize(
    ("source_type", "target_type"),
    [("String", "String"), ("Tuple(a Int64, b Int64)", "Tuple(Int64, Int64)")],
)
def test_raw_metadata_copy_never_admits_an_unused_python_decoder(
    monkeypatch, source_type, target_type
):
    prepared = SimpleNamespace(
        options=SimpleNamespace(to_db_backend="ch", to_db_key="ch", input_resolution={}),
        schema={"value": target_type},
        state=SimpleNamespace(),
        frozen=False,
    )
    request = query_input.QueryInputRequest("ch", "ch", "db.target", "SELECT value FROM source")

    def unused(*_args, **_kwargs):
        pytest.fail("Raw SQL assignment must not bind or validate a Python decoder")

    monkeypatch.setattr(query_input, "bind_native_text_context", unused)
    monkeypatch.setattr(query_input, "require_supported_native_text_copy", unused)
    monkeypatch.setattr(query_input, "prepare_native_checkpoint", unused)
    monkeypatch.setattr(type_resolution, "requires_adaptive_resolution", lambda *_args: False)
    monkeypatch.setattr(query_input, "freeze_destination_timezone", lambda *_args: None)
    ref = {"connection": object()}
    query_input._prepare_native_query_input(
        prepared, request, [SourceColumn("value", source_type)], ref, ref
    )
    assert prepared.frozen is False
    assert prepared.options.input_resolution["native_decoded_replay"] is False
    assert "native_text_scopes" not in prepared.options.input_resolution
