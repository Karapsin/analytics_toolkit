"""Native query checkpoints never publish incomplete or changed owned storage."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from analytics_toolkit.sql.backends import get_backend_adapter
from analytics_toolkit.sql.backends.models import SourceColumn
from analytics_toolkit.sql.backends.trino import native_timestamp_storage
from analytics_toolkit.sql.connection.errors import InvalidSqlInputError
from analytics_toolkit.sql.dml import query_native_checkpoint as checkpoint
from analytics_toolkit.sql.execution.plans import SqlOperationMetadata


@pytest.fixture
def native_checkpoint(monkeypatch):
    state = SimpleNamespace(count=2, events=[], failure=None, scoped=False, fingerprint="initial")
    options = SimpleNamespace(
        transfer_staging_schema="sandbox",
        to_db_backend="gp",
        to_db_key="gp",
        target_table="sandbox.events",
        query_label="test",
        destination_hash="abc",
        staging_ddl_properties=None,
        staging_ch_policy=None,
        source_sql="SELECT id FROM sandbox.source",
        input_resolution={
            "source_schema": [SourceColumn("id", "BIGINT")],
            "native_decoded_replay": False,
        },
    )
    prepared = SimpleNamespace(options=options, columns=["id"], schema={"id": "BIGINT"})
    connection = object()

    def insert(_connection, table, query, schema, **_kwargs):
        state.events.append(("insert", table, query, schema))
        if state.failure is not None:
            raise state.failure
        return state.count

    adapter = SimpleNamespace(
        backend="gp",
        insert_from_query=insert,
        count_table_rows=lambda *_args, **_kwargs: state.count,
        column_list_sql=", ".join,
        quote_identifier=lambda name: name,
        build_insert_from_query_sql=get_backend_adapter("ch").build_insert_from_query_sql,
    )

    def create_stage(_backend, _connection, _target, _frame, **kwargs):
        name = "sandbox.checkpoint"
        kwargs["on_stage_candidate"](name)
        kwargs["on_resource_created"](name)
        return name

    monkeypatch.setattr(checkpoint, "_require_configuration", lambda _options: None)
    monkeypatch.setattr(checkpoint, "get_backend_adapter", lambda _backend: adapter)
    monkeypatch.setattr(checkpoint, "create_stage_table", create_stage)
    monkeypatch.setattr(checkpoint, "validate_native_copy", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(
        checkpoint, "supports_created_resource_identity", lambda _adapter: state.scoped
    )
    monkeypatch.setattr(checkpoint, "preserve_recovery_artifacts", lambda: False)
    monkeypatch.setattr(
        checkpoint,
        "capture_native_snapshot",
        lambda *_args, **_kwargs: checkpoint.NativeSnapshot(state.count, (state.fingerprint,)),
    )
    return prepared, {"connection": connection}, state


def test_checkpoint_counts_complete_population_and_replays_owned_values(native_checkpoint):
    prepared, ref, state = native_checkpoint
    checkpoint.prepare_native_checkpoint(prepared, ref)
    assert checkpoint.replay_native_checkpoint(prepared, ref) == 2
    assert [event[1] for event in state.events] == ["sandbox.checkpoint", "sandbox.events"]
    metadata = SqlOperationMetadata()
    assert checkpoint.describe_native_checkpoint(prepared, metadata)
    assert metadata.input_count == metadata.source_rows == 2
    assert metadata.type_resolutions[0]["reason"] == "native_query_checkpoint"


@pytest.mark.parametrize("changed_at", ["before-population", "after-population"])
def test_raw_stage_generation_is_verified_before_population_or_conversion(
    native_checkpoint, monkeypatch, changed_at
):
    prepared, ref, state = native_checkpoint
    state.scoped = True
    prepared.options.input_resolution["native_decoded_replay"] = True
    resource = SimpleNamespace(name="sandbox.checkpoint")

    def create_stage(_backend, _connection, _target, _frame, **kwargs):
        kwargs["on_stage_candidate"](resource.name)
        kwargs["on_resource_created"](resource.name)
        kwargs["on_scoped_resource_created"](resource)
        return resource.name

    def verify(*_args):
        if changed_at == "before-population" or state.events:
            message = "Source stage generation changed"
            raise InvalidSqlInputError(message)

    monkeypatch.setattr(checkpoint, "create_stage_table", create_stage)
    monkeypatch.setattr(checkpoint, "require_created_resource", verify)
    with pytest.raises(InvalidSqlInputError, match="generation changed"):
        checkpoint.prepare_native_checkpoint(prepared, ref)
    assert len(state.events) == int(changed_at == "after-population")
    assert prepared.options.input_resolution["native_checkpoint"].table is None


def test_full_insert_budget_rejects_before_checkpoint_create_or_live_mutation(native_checkpoint):
    prepared, ref, state = native_checkpoint
    checkpoint.get_backend_adapter("gp").backend = prepared.options.to_db_backend = "ch"
    prepared.schema = {"id": "String"}
    prepared.options.input_resolution.update(
        source_schema=[SourceColumn("id", "String")],
        native_text_context={"driver": "native", "max_query_size": 64},
    )
    assert len(prepared.options.source_sql.encode()) < 64
    with pytest.raises(InvalidSqlInputError, match="query-size budget"):
        checkpoint.prepare_native_checkpoint(prepared, ref)
    owned = prepared.options.input_resolution["native_checkpoint"]
    assert owned.state.stage_table_candidates == owned.state.owned_stage_resources == []
    assert state.events == []


def test_native_replay_rechecks_actual_trino_target_storage_after_creation(
    native_checkpoint, monkeypatch
):
    prepared, ref, state = native_checkpoint
    adapter = checkpoint.get_backend_adapter("gp")
    adapter.backend = prepared.options.to_db_backend = "trino"
    prepared.schema = prepared.options.table_schema = {"id": "TIMESTAMP(9)"}
    prepared.options.regular_ddl_properties = {"format_version": 3}
    prepared.options.input_resolution["source_schema"] = [SourceColumn("id", "TIMESTAMP(9)")]
    monkeypatch.setattr(checkpoint, "freeze_destination_timezone", lambda *_args: None)
    monkeypatch.setattr(
        checkpoint,
        "_checkpoint_input",
        lambda *_args: checkpoint.NativeTextProjection(
            "SELECT wire FROM original", {"id": "VARCHAR"}, (), {}, ("id",)
        ),
    )
    monkeypatch.setattr(
        checkpoint, "restore_native_wire_query", lambda *_args: "SELECT restored FROM frozen"
    )
    monkeypatch.setattr(
        checkpoint, "native_copy_query", lambda *_args, **_kwargs: "SELECT restored FROM frozen"
    )
    observed = []

    def storage(_adapter, _connection, _query, _schema, **kwargs):
        observed.append((kwargs["table"], kwargs["creating"]))
        if kwargs["table"] == "sandbox.events" and not kwargs["creating"]:
            message = "Actual target storage changed after CREATE"
            raise InvalidSqlInputError(message)

    monkeypatch.setattr(native_timestamp_storage, "require_native_timestamp_storage", storage)
    checkpoint.prepare_native_checkpoint(prepared, ref)
    with pytest.raises(InvalidSqlInputError, match="Actual target storage changed"):
        checkpoint.replay_native_checkpoint(prepared, ref)
    assert observed[-1] == ("sandbox.events", False)
    assert len(state.events) == 2
    assert all(event[1] != "sandbox.events" for event in state.events)


def test_unacknowledged_population_cannot_be_replayed(native_checkpoint):
    prepared, ref, state = native_checkpoint
    state.failure = ConnectionError("checkpoint acknowledgement lost")
    with pytest.raises(ConnectionError, match="acknowledgement"):
        checkpoint.prepare_native_checkpoint(prepared, ref)
    assert not checkpoint.describe_native_checkpoint(prepared, SqlOperationMetadata())
    with pytest.raises(InvalidSqlInputError, match="not acknowledged"):
        checkpoint.replay_native_checkpoint(prepared, ref)
    assert len(state.events) == 1


@pytest.mark.parametrize("source_type", [None, "", " "])
def test_missing_native_type_is_rejected_without_any_stage(native_checkpoint, source_type):
    prepared, ref, state = native_checkpoint
    prepared.options.input_resolution["source_schema"] = [SourceColumn("id", source_type)]
    with pytest.raises(InvalidSqlInputError, match="type metadata"):
        checkpoint.prepare_native_checkpoint(prepared, ref)
    assert state.events == []


def test_changed_checkpoint_count_blocks_publication(native_checkpoint):
    prepared, ref, state = native_checkpoint
    checkpoint.prepare_native_checkpoint(prepared, ref)
    state.count = 1
    with pytest.raises(InvalidSqlInputError, match="row count changed"):
        checkpoint.replay_native_checkpoint(prepared, ref)
    assert len(state.events) == 1


def test_same_count_checkpoint_update_blocks_publication(native_checkpoint):
    prepared, ref, state = native_checkpoint
    checkpoint.prepare_native_checkpoint(prepared, ref)
    state.fingerprint = "different row values"
    with pytest.raises(InvalidSqlInputError, match="content changed"):
        checkpoint.replay_native_checkpoint(prepared, ref)
    assert state.count == 2
    assert len(state.events) == 1


def test_changed_raw_stage_content_cannot_feed_an_owned_normalized_stage(
    native_checkpoint, monkeypatch
):
    prepared, ref, state = native_checkpoint
    prepared.options.input_resolution["native_decoded_replay"] = True

    def changed(*_args, **_kwargs):
        state.fingerprint = "same-count source update during validation"

    monkeypatch.setattr(checkpoint, "validate_native_copy", changed)
    with pytest.raises(InvalidSqlInputError, match="content changed"):
        checkpoint.prepare_native_checkpoint(prepared, ref)
    assert state.count == 2
    assert len(state.events) == 1
    assert prepared.options.input_resolution["native_checkpoint"].table is None


def test_checkpoint_without_ownership_blocks_publication(native_checkpoint):
    prepared, ref, state = native_checkpoint
    checkpoint.prepare_native_checkpoint(prepared, ref)
    owned = prepared.options.input_resolution["native_checkpoint"]
    owned.state.owned_stage_resources.clear()
    with pytest.raises(InvalidSqlInputError, match="ownership"):
        checkpoint.replay_native_checkpoint(prepared, ref)
    assert len(state.events) == 1


def test_scoped_checkpoint_requires_every_created_resource_identity(native_checkpoint, monkeypatch):
    prepared, ref, state = native_checkpoint
    checkpoint.prepare_native_checkpoint(prepared, ref)
    state.scoped = True
    owned = prepared.options.input_resolution["native_checkpoint"]
    with pytest.raises(InvalidSqlInputError, match="resource identity"):
        checkpoint.require_native_checkpoint(prepared, ref)
    resource = SimpleNamespace(name="sandbox.checkpoint")
    owned.state.owned_stage_scoped_resources.append((resource, owned.table))
    verified = []
    monkeypatch.setattr(
        checkpoint, "require_created_resource", lambda *_args: verified.append(_args[-1])
    )
    checkpoint.require_native_checkpoint(prepared, ref)
    assert verified == [resource]


def test_absent_checkpoint_has_no_metadata_or_cleanup_effect(native_checkpoint):
    prepared, _ref, _state = native_checkpoint
    assert not checkpoint.describe_native_checkpoint(prepared, SqlOperationMetadata())
    checkpoint.close_native_checkpoint(prepared.options, retain_checkpoint=False)


@pytest.mark.parametrize("retain", [True, False])
def test_cleanup_preserves_recovery_or_drops_owned_stages(native_checkpoint, monkeypatch, retain):
    prepared, ref, _state = native_checkpoint
    checkpoint.prepare_native_checkpoint(prepared, ref)
    cleaned = []
    monkeypatch.setattr(
        checkpoint, "cleanup_acknowledged_stages", lambda *args: cleaned.append(args[1])
    )
    checkpoint.close_native_checkpoint(prepared.options, retain_checkpoint=retain)
    assert bool(cleaned) is not retain
    assert ("native_checkpoint" in prepared.options.input_resolution) is retain


def test_cleanup_failure_preserves_primary_exception_and_owned_checkpoint(
    native_checkpoint, monkeypatch
):
    prepared, ref, _state = native_checkpoint
    checkpoint.prepare_native_checkpoint(prepared, ref)

    def fail(*_args):
        message = "cleanup unavailable"
        raise OSError(message)

    monkeypatch.setattr(checkpoint, "cleanup_acknowledged_stages", fail)
    primary = ConnectionError("publication failed")
    try:
        raise primary
    except ConnectionError:
        checkpoint.close_native_checkpoint(prepared.options, retain_checkpoint=False)
    assert primary.analytics_toolkit_sql_cleanup_error == "cleanup unavailable"
    assert "native_checkpoint" in prepared.options.input_resolution
    with pytest.raises(OSError, match="cleanup unavailable"):
        checkpoint.close_native_checkpoint(prepared.options, retain_checkpoint=False)


@pytest.mark.parametrize("count", [-1, True, None])
def test_invalid_checkpoint_count_is_not_replayable(native_checkpoint, count):
    prepared, ref, state = native_checkpoint
    state.count = count
    with pytest.raises(InvalidSqlInputError, match="nonnegative row count"):
        checkpoint.prepare_native_checkpoint(prepared, ref)
    assert len(state.events) == 1


def test_operation_recovery_preserves_checkpoint_even_without_explicit_retention(
    native_checkpoint, monkeypatch
):
    prepared, ref, _state = native_checkpoint
    checkpoint.prepare_native_checkpoint(prepared, ref)
    monkeypatch.setattr(checkpoint, "preserve_recovery_artifacts", lambda: True)
    checkpoint.close_native_checkpoint(prepared.options, retain_checkpoint=False)
    assert "native_checkpoint" in prepared.options.input_resolution


def test_replay_rechecks_native_destination_context_before_submission(
    native_checkpoint, monkeypatch
):
    prepared, ref, state = native_checkpoint
    checkpoint.prepare_native_checkpoint(prepared, ref)

    def changed_context(*_args, **_kwargs):
        message = "Destination timestamp write timezone differs from certified input."
        raise InvalidSqlInputError(message)

    monkeypatch.setattr(checkpoint, "freeze_destination_timezone", changed_context)
    with pytest.raises(InvalidSqlInputError, match="timezone differs"):
        checkpoint.replay_native_checkpoint(prepared, ref)
    assert len(state.events) == 1


def test_unacknowledged_candidate_is_retained_without_deleting_foreign_storage(
    native_checkpoint, monkeypatch
):
    prepared, ref, state = native_checkpoint

    def lost_creation(_backend, _connection, _target, _frame, **kwargs):
        kwargs["on_stage_candidate"]("sandbox.uncertain_checkpoint")
        message = "CREATE acknowledgement lost"
        raise ConnectionError(message)

    monkeypatch.setattr(checkpoint, "create_stage_table", lost_creation)
    with pytest.raises(ConnectionError, match="CREATE acknowledgement lost"):
        checkpoint.prepare_native_checkpoint(prepared, ref)
    cleaned = []
    monkeypatch.setattr(
        checkpoint,
        "cleanup_acknowledged_stages",
        lambda *_args: cleaned.extend(_args[1].owned_stage_resources),
    )
    checkpoint.close_native_checkpoint(prepared.options, retain_checkpoint=False)
    assert cleaned == []
    assert prepared.options.input_resolution["native_checkpoint"].state.stage_table_candidates == [
        "sandbox.uncertain_checkpoint"
    ]
    assert state.events == []


def test_same_declared_text_type_still_replays_exact_decoder_projection(
    native_checkpoint, monkeypatch
):
    prepared, ref, state = native_checkpoint
    prepared.schema = {"id": "TEXT"}
    prepared.options.input_resolution["source_schema"] = [SourceColumn("id", "TEXT")]
    prepared.options.input_resolution["native_decoded_replay"] = True
    monkeypatch.setattr(
        checkpoint, "native_text_copy_expression", lambda *args, **kwargs: "encoded_text"
    )
    monkeypatch.setattr(
        checkpoint,
        "native_copy_query",
        lambda *args, **kwargs: "SELECT encoded_text FROM checkpoint",
    )
    checkpoint.prepare_native_checkpoint(prepared, ref)
    assert len(state.events) == 2
    assert state.events[0][2] == "SELECT id FROM sandbox.source"
    assert state.events[1][2] == "SELECT encoded_text FROM checkpoint"


def test_converted_checkpoint_must_preserve_frozen_source_row_count(native_checkpoint, monkeypatch):
    prepared, ref, _state = native_checkpoint
    prepared.schema = {"id": "SMALLINT"}
    counts = iter([2, 1])
    adapter = checkpoint.get_backend_adapter("gp")
    adapter.count_table_rows = lambda *args, **kwargs: next(counts)
    monkeypatch.setattr(
        checkpoint, "native_copy_query", lambda *args, **kwargs: "SELECT id FROM checkpoint"
    )
    with pytest.raises(InvalidSqlInputError, match="row count differs from its frozen source"):
        checkpoint.prepare_native_checkpoint(prepared, ref)
    owned = prepared.options.input_resolution["native_checkpoint"]
    assert owned.table is None
    assert owned.count is None


def test_dynamic_metadata_reads_only_frozen_stage_and_rechecks_guard_before_conversion(
    native_checkpoint, monkeypatch
):
    prepared, ref, state = native_checkpoint
    adapter = checkpoint.get_backend_adapter("gp")
    adapter.backend = "ch"
    prepared.options.to_db_backend = "ch"
    prepared.options.from_db_key = "ch"
    prepared.schema = {"id": "String"}
    cache = prepared.options.input_resolution
    cache.update(
        native_decoded_replay=True,
        source_schema=[SourceColumn("id", "Dynamic")],
        native_dynamic_columns={"id"},
        native_text_context={"driver": "http"},
    )
    events = []

    def collect(_adapter, _connection, stage, source_types, **kwargs):
        assert len(state.events) == 1
        assert state.events[0][2] == "SELECT id FROM sandbox.source"
        assert stage == "sandbox.checkpoint"
        assert source_types == {"id": "Dynamic"}
        events.append("types")
        return {("id",): ("Int64",)}

    def guard(_adapter, _source, _target, *, context):
        assert context["dynamic_types"] == {("id",): ("Int64",)}
        events.append("guard")

    monkeypatch.setattr(checkpoint, "collect_dynamic_types", collect)
    monkeypatch.setattr(checkpoint, "require_supported_native_text_copy", guard)
    monkeypatch.setattr(
        checkpoint, "native_copy_query", lambda *args, **kwargs: "SELECT encoded FROM checkpoint"
    )
    monkeypatch.setattr(checkpoint, "get_connection_config", lambda key: object())
    monkeypatch.setattr(
        checkpoint, "bind_native_text_context", lambda *args, **kwargs: cache["native_text_context"]
    )
    checkpoint.prepare_native_checkpoint(prepared, ref)
    checkpoint.require_native_checkpoint(prepared, ref)
    assert events == ["types", "guard"]
    assert len(state.events) == 2
    assert state.events[1][2] == "SELECT encoded FROM checkpoint"


@pytest.mark.parametrize("failure_at", [None, "regular", "stage"])
def test_trino_wire_checkpoint_checks_storage_before_typed_insert_or_publication(
    native_checkpoint, monkeypatch, failure_at
):
    prepared, ref, state = native_checkpoint
    adapter = checkpoint.get_backend_adapter("gp")
    adapter.backend = prepared.options.to_db_backend = "trino"
    prepared.schema = {"id": "TIMESTAMP(9)"}
    prepared.options.regular_ddl_properties = {"format_version": 3}
    prepared.options.input_resolution["source_schema"] = [SourceColumn("id", "TIMESTAMP(12)")]
    prepared.options.table_schema = prepared.schema
    prepared.options.input_resolution["native_decoded_replay"] = True
    events = []
    projection = checkpoint.NativeTextProjection(
        "SELECT wire FROM original_once", {"id": "VARCHAR"}, (), {}, ("id",)
    )
    monkeypatch.setattr(checkpoint, "_checkpoint_input", lambda *args: projection)
    monkeypatch.setattr(checkpoint, "freeze_destination_timezone", lambda *args: None)
    monkeypatch.setattr(
        checkpoint, "restore_native_wire_query", lambda *args: "SELECT restored FROM frozen"
    )
    monkeypatch.setattr(
        checkpoint,
        "validate_native_copy",
        lambda *args, **kwargs: events.append(("validate", args[2])),
    )
    monkeypatch.setattr(
        checkpoint, "native_copy_query", lambda *args, **kwargs: "SELECT converted FROM frozen"
    )

    def check_storage(_adapter, _connection, query, schema, **kwargs):
        kind = "regular" if kwargs["creating"] else "stage"
        assert query == "SELECT converted FROM frozen"
        assert schema == {"id": "TIMESTAMP(9)"}
        assert len(state.events) == 1  # No typed INSERT or live-target replay yet.
        assert kwargs["table"] == ("sandbox.events" if kind == "regular" else "sandbox.checkpoint")
        assert kwargs["properties"] == ({"format_version": 3} if kind == "regular" else None)
        events.append((kind, kwargs["table"]))
        if kind == failure_at:
            message = "timestamp storage does not preserve converted values"
            raise InvalidSqlInputError(message)

    monkeypatch.setattr(native_timestamp_storage, "require_native_timestamp_storage", check_storage)
    if failure_at:
        with pytest.raises(InvalidSqlInputError, match="timestamp storage"):
            checkpoint.prepare_native_checkpoint(prepared, ref)
        owned = prepared.options.input_resolution["native_checkpoint"]
        assert owned.table is owned.count is None
        with pytest.raises(InvalidSqlInputError, match="not acknowledged"):
            checkpoint.replay_native_checkpoint(prepared, ref)
        assert len(state.events) == 1
    else:
        checkpoint.prepare_native_checkpoint(prepared, ref)
        assert len(state.events) == 2
        assert state.events[1][2] == "SELECT converted FROM frozen"
    assert state.events[0][2:] == ("SELECT wire FROM original_once", {"id": "VARCHAR"})
    assert prepared.options.input_resolution["source_schema"] == [
        SourceColumn("id", "TIMESTAMP(12)")
    ]
    assert events[0] == ("validate", "(SELECT restored FROM frozen) AS native_snapshot")
    assert [event[0] for event in events[1:]] == (
        ["regular"] if failure_at == "regular" else ["regular", "stage"]
    )


@pytest.mark.parametrize("invalid", [0, 1])
def test_source_validity_sidecar_is_checked_before_native_conversion(
    native_checkpoint, monkeypatch, invalid
):
    prepared, ref, state = native_checkpoint
    adapter = checkpoint.get_backend_adapter("gp")
    predicates = []

    def count_invalid(_connection, query, **kwargs):
        predicates.append(query)
        return invalid

    adapter.count_source_rows = count_invalid
    projection = checkpoint.NativeTextProjection(
        "SELECT encoded, valid FROM original_once",
        {"id": "TEXT", "valid": "BOOLEAN"},
        ("id",),
        {"id": "valid"},
    )
    monkeypatch.setattr(checkpoint, "_checkpoint_input", lambda *args: projection)
    if invalid:
        with pytest.raises(InvalidSqlInputError, match="id"):
            checkpoint.prepare_native_checkpoint(prepared, ref)
        assert prepared.options.input_resolution["native_checkpoint"].table is None
    else:
        checkpoint.prepare_native_checkpoint(prepared, ref)
        assert prepared.options.input_resolution["native_checkpoint"].table == "sandbox.checkpoint"
    assert len(state.events) == 1
    assert predicates == ["SELECT 1 FROM sandbox.checkpoint WHERE valid IS NOT TRUE"]


def test_json_type_metadata_is_collected_after_freeze_and_preserved_for_encoding(
    native_checkpoint, monkeypatch
):
    prepared, ref, state = native_checkpoint
    adapter = checkpoint.get_backend_adapter("gp")
    adapter.backend = prepared.options.to_db_backend = "ch"
    prepared.schema = {"id": "String"}
    cache = prepared.options.input_resolution
    cache.update(
        source_schema=[SourceColumn("id", "JSON")],
        native_decoded_replay=True,
        native_json_columns={"id"},
        native_text_context={"driver": "http"},
    )
    inventory = {("id",): {"a": ("Int64",)}}
    events = []

    def collect(_adapter, _connection, stage, source_types, **kwargs):
        assert stage == "sandbox.checkpoint"
        assert source_types == {"id": "JSON"}
        assert len(state.events) == 1
        assert state.events[0][2] == "SELECT id FROM sandbox.source"
        kwargs["dynamic_types"][("id", "json", "a")] = ("Int64",)
        events.append("json_metadata")
        return inventory

    def guard(_adapter, source_types, target_types, *, context):
        assert context["json_paths"] == inventory
        assert context["dynamic_types"] == {("id", "json", "a"): ("Int64",)}
        events.append("guard")

    monkeypatch.setattr(checkpoint, "collect_json_types", collect)
    monkeypatch.setattr(checkpoint, "require_supported_native_text_copy", guard)
    monkeypatch.setattr(
        checkpoint, "native_copy_query", lambda *args, **kwargs: "SELECT encoded FROM checkpoint"
    )
    monkeypatch.setattr(checkpoint, "get_connection_config", lambda key: object())
    monkeypatch.setattr(
        checkpoint, "bind_native_text_context", lambda *args, **kwargs: cache["native_text_context"]
    )
    prepared.options.from_db_key = "ch"
    checkpoint.prepare_native_checkpoint(prepared, ref)
    assert events == ["json_metadata", "guard"]
    assert cache["native_json_paths"] == inventory
    assert len(state.events) == 2


def test_owner_chosen_transport_dependent_json_leaf_fails_before_target_mutation(
    native_checkpoint, monkeypatch
):
    prepared, ref, state = native_checkpoint
    adapter = checkpoint.get_backend_adapter("gp")
    adapter.backend = prepared.options.to_db_backend = "ch"
    prepared.schema = {"id": "String"}
    cache = prepared.options.input_resolution
    cache.update(
        source_schema=[SourceColumn("id", "JSON")],
        native_decoded_replay=True,
        native_json_columns={"id"},
        native_text_context={"driver": "http"},
    )
    monkeypatch.setattr(
        checkpoint,
        "collect_json_types",
        lambda *args, **kwargs: {("id",): {"a": ("Date",)}},
    )
    with pytest.raises(InvalidSqlInputError, match="explicit SQL conversion"):
        checkpoint.prepare_native_checkpoint(prepared, ref)
    assert len(state.events) == 1
    assert state.events[0][1] == "sandbox.checkpoint"
    assert cache["native_checkpoint"].table is None


def test_decoded_equal_json_normalizes_owned_values_before_live_publication(
    native_checkpoint, monkeypatch
):
    prepared, ref, state = native_checkpoint
    adapter = checkpoint.get_backend_adapter("gp")
    adapter.backend = prepared.options.to_db_backend = "ch"
    prepared.schema = {"id": "JSON"}
    cache = prepared.options.input_resolution
    cache.update(
        source_schema=[SourceColumn("id", "JSON")],
        native_decoded_replay=True,
        native_json_columns={"id"},
        native_json_replay_columns={"id"},
        native_text_context={
            "driver": "http",
            "json_writer_serializer": "python",
            "registered_formats": {"int64": "string"},
        },
    )
    stages = []

    def create_stage(_backend, _connection, _target, _frame, **kwargs):
        name = f"sandbox.checkpoint_{len(stages)}"
        stages.append(name)
        kwargs["on_stage_candidate"](name)
        kwargs["on_resource_created"](name)
        return name

    def collect(_adapter, _connection, table, source_types, **kwargs):
        assert table == stages[0]
        assert source_types == {"id": "JSON"}
        assert len(state.events) == 1
        assert state.events[0][1] == stages[0]
        return {("id",): {"a": ("Int64",)}}

    monkeypatch.setattr(checkpoint, "create_stage_table", create_stage)
    monkeypatch.setattr(checkpoint, "collect_json_types", collect)
    monkeypatch.setattr(checkpoint, "get_connection_config", lambda key: object())
    monkeypatch.setattr(
        checkpoint, "bind_native_text_context", lambda *args, **kwargs: cache["native_text_context"]
    )
    prepared.options.from_db_key = "ch"
    checkpoint.prepare_native_checkpoint(prepared, ref)
    assert len(state.events) == 2
    assert [event[1] for event in state.events] == stages
    assert state.events[0][2] == "SELECT id FROM sandbox.source"
    normalized = state.events[1][2]
    assert "getSubcolumn" in normalized
    assert "toString" in normalized
    assert " AS JSON)" in normalized
    assert "sandbox.events" not in normalized
    assert cache["native_checkpoint"].table == stages[1]
    assert checkpoint.replay_native_checkpoint(prepared, ref) == 2
    assert state.events[-1][1] == "sandbox.events"
    assert stages[1] in state.events[-1][2]


def test_new_raw_checkpoint_skips_decoder_inventory_and_normalization(
    native_checkpoint, monkeypatch
):
    prepared, ref, state = native_checkpoint
    prepared.options.input_resolution["native_decoded_replay"] = False
    monkeypatch.setattr(
        checkpoint,
        "_collect_native_type_metadata",
        lambda *a: pytest.fail("Raw metadata-fit SQL must not invoke decoded replay discovery"),
    )
    monkeypatch.setattr(
        checkpoint,
        "validate_native_copy",
        lambda *a, **kw: pytest.fail("Raw metadata-fit SQL must not certify Python decoder values"),
    )
    checkpoint.prepare_native_checkpoint(prepared, ref)
    assert len(state.events) == 1
    assert state.events[0][2] == "SELECT id FROM sandbox.source"
    assert prepared.options.input_resolution["native_checkpoint"].count == 2
