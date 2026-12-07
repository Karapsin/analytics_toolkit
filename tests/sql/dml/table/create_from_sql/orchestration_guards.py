"""Reject incomplete checkpoint state before replay can reach a live target."""

from __future__ import annotations

from contextlib import nullcontext
from types import SimpleNamespace

import pytest
from analytics_toolkit.sql.backends import native_copy_validation, native_text_context
from analytics_toolkit.sql.backends.gp.native_assignment import NativeAssignmentError
from analytics_toolkit.sql.backends.models import SourceColumn
from analytics_toolkit.sql.backends.native_copy_snapshot import NativeSnapshot
from analytics_toolkit.sql.connection.errors import InvalidSqlInputError
from analytics_toolkit.sql.dml import query_input
from analytics_toolkit.sql.dml import query_native_assignment as assignment
from analytics_toolkit.sql.dml import query_native_checkpoint as checkpoint
from analytics_toolkit.sql.dml import query_native_replay as replay
from analytics_toolkit.sql.dml.transfer.runtime.models import TransferOptions
from analytics_toolkit.sql.execution.plans import SqlOperationMetadata


def assignment_input(monkeypatch):
    options = TransferOptions(
        from_db_key="gp",
        from_db_backend="gp",
        to_db_key="gp",
        to_db_backend="gp",
        source_sql="SELECT id FROM source",
        target_table="target",
        input_resolution={"configuration_digest": "frozen"},
    )
    monkeypatch.setattr(assignment, "_require_configuration", lambda _: None)
    owned = assignment._owned_input(options, {"id": "BIGINT"})
    owned.state.owned_stage_resources.append(("stage", "stage"))
    return options, owned


@pytest.mark.parametrize("change", ["row-count", "same-count-content"])
def test_assignment_certification_rejects_changed_snapshot_without_replacing_receipt(
    monkeypatch, change
):
    options, owned = assignment_input(monkeypatch)
    previous = NativeSnapshot(2, ("original",))
    owned.snapshots["stage"] = (("id",), previous)
    current = NativeSnapshot(3 if change == "row-count" else 2, ("changed",))
    monkeypatch.setattr(assignment, "get_backend_adapter", lambda _: object())
    monkeypatch.setattr(assignment, "require_pending_assignment_context", lambda *_: None)
    monkeypatch.setattr(assignment, "certify_assignment_checkpoint", lambda *a, **k: object())
    monkeypatch.setattr(assignment, "capture_native_snapshot", lambda *_: current)

    with pytest.raises(ValueError, match=r"row count changed|content changed"):
        assignment._certify(options, object(), "stage", {"id": "BIGINT"}, 2, owned.identity)

    assert owned.snapshots["stage"] == (("id",), previous)
    assert owned.certificate is None


def test_assignment_named_ownership_does_not_replace_required_scoped_certificate(monkeypatch):
    _options, owned = assignment_input(monkeypatch)
    owned.state.scoped_stage_ownership_requested = True
    with pytest.raises(ValueError, match="no scoped ownership certificate"):
        assignment._require_owned(owned, "stage")


def test_assignment_generation_check_rejects_same_count_content_change(monkeypatch):
    options, owned = assignment_input(monkeypatch)
    owned.snapshots["stage"] = (("id",), NativeSnapshot(2, ("first",)))
    monkeypatch.setattr(assignment, "get_backend_adapter", lambda _: object())
    monkeypatch.setattr(
        assignment, "capture_native_snapshot", lambda *_: NativeSnapshot(2, ("later",))
    )
    with pytest.raises(ValueError, match="content changed"):
        assignment._require_stage_generation(options, owned, object(), "stage")


@pytest.mark.parametrize("fails", [False, True])
def test_legacy_materialization_records_ownership_only_after_execution_ack(monkeypatch, fails):
    options, owned = assignment_input(monkeypatch)
    owned.state.owned_stage_resources.clear()
    submitted = []

    def execute(connection, sql):
        submitted.append((connection, sql))
        if fails:
            message = "lost CREATE acknowledgement"
            raise ConnectionError(message)

    monkeypatch.setattr(assignment, "supports_created_resource_identity", lambda _: False)
    monkeypatch.setattr(
        assignment, "get_backend_adapter", lambda _: SimpleNamespace(execute_command=execute)
    )
    connection = object()
    if fails:
        with pytest.raises(ConnectionError, match="acknowledgement"):
            assignment._execute_owned_materialization(options, owned, connection, "stage", "CREATE")
    else:
        assignment._execute_owned_materialization(options, owned, connection, "stage", "CREATE")
    assert submitted == [(connection, "CREATE")]
    assert owned.state.owned_stage_resources == ([] if fails else [("stage", "stage")])


@pytest.mark.parametrize("python_input", [False, True])
def test_completed_assignment_revalidates_certificate_without_repopulation(
    monkeypatch, python_input
):
    options, owned = assignment_input(monkeypatch)
    owned.certificate = object()
    target = {"connection": object()}
    checked = []
    monkeypatch.setattr(
        assignment, "require_query_assignment_certificate", lambda *args: checked.append(args)
    )
    monkeypatch.setattr(
        assignment, "_materialize_native_query", lambda *_: pytest.fail("repopulated checkpoint")
    )
    if python_input:
        prepared = SimpleNamespace(options=options, schema={"id": "BIGINT"})
        assignment.prepare_python_query_assignment(prepared, {"connection": object()}, target)
    else:
        assignment.prepare_native_sql_assignment(options, {"id": "BIGINT"}, ["id"], target)
    assert checked == [(options, {"id": "BIGINT"}, target)]


def test_partially_described_assignment_cannot_create_or_certify_final_stage(monkeypatch):
    options, owned = assignment_input(monkeypatch)
    schema = {"id": "BIGINT", "payload": "CIDR"}
    owned.destination_types = tuple(schema.items())
    owned.source_stage = "stage"
    adapter = SimpleNamespace(column_list_sql=", ".join)
    monkeypatch.setattr(assignment, "get_backend_adapter", lambda _: adapter)
    monkeypatch.setattr(assignment, "_require_stage_generation", lambda *_: None)
    monkeypatch.setattr(
        assignment,
        "inspect_source_query_schema",
        lambda *_: [SourceColumn("id", "BIGINT"), SourceColumn("payload", None)],
    )
    monkeypatch.setattr(
        assignment,
        "_create_typed_stage",
        lambda *_: pytest.fail("created from incomplete metadata"),
    )
    monkeypatch.setattr(
        assignment, "_certify", lambda *_: pytest.fail("certified incomplete metadata")
    )
    with pytest.raises(NativeAssignmentError) as caught:
        assignment.prepare_native_sql_assignment(
            options, schema, list(schema), {"connection": object()}
        )
    assert "complete native type metadata" in str(caught.value.__context__)
    assert caught.value.analytics_toolkit_sql_retry_safe is False
    assert owned.source_certificate is None
    assert owned.certificate is None


def checkpoint_input(monkeypatch):
    options = SimpleNamespace(
        to_db_backend="gp",
        to_db_key="gp",
        target_table="target",
        query_label=None,
        input_resolution={"native_decoded_replay": False},
        transfer_staging_schema="scratch",
    )
    owned = checkpoint.NativeQueryCheckpoint(table="stage", count=2)
    options.input_resolution["native_checkpoint"] = owned
    prepared = SimpleNamespace(options=options, columns=["id"], schema={"id": "BIGINT"})
    monkeypatch.setattr(checkpoint, "_require_configuration", lambda _: None)
    monkeypatch.setattr(checkpoint, "freeze_destination_timezone", lambda *_: None)
    monkeypatch.setattr(checkpoint, "_require_stage_generation", lambda *_: None)
    monkeypatch.setattr(checkpoint, "get_backend_adapter", lambda _: object())
    return prepared, owned


def test_checkpoint_missing_content_receipt_is_not_replaced_by_a_fresh_read(monkeypatch):
    prepared, _owned = checkpoint_input(monkeypatch)
    monkeypatch.setattr(
        checkpoint, "capture_native_snapshot", lambda *_: pytest.fail("uncertified fresh read")
    )
    with pytest.raises(InvalidSqlInputError, match="no certified content snapshot"):
        checkpoint._require_stage_snapshot(prepared, object(), "stage")


def test_create_only_checkpoint_records_candidate_without_budgeting_nonexistent_insert(monkeypatch):
    prepared, owned = checkpoint_input(monkeypatch)
    options = prepared.options
    options.destination_hash = "identity"
    options.staging_ddl_properties = options.staging_ch_policy = None
    monkeypatch.setattr(
        checkpoint,
        "require_native_insert_size",
        lambda *a, **k: pytest.fail("budgeted nonexistent query"),
    )

    def create(*args, **kwargs):
        kwargs["on_stage_candidate"]("stage")
        kwargs["on_resource_created"]("stage")
        return "stage"

    monkeypatch.setattr(checkpoint, "create_stage_table", create)
    assert (
        checkpoint._create_checkpoint_stage(prepared, owned, object(), prepared.schema) == "stage"
    )
    assert owned.state.stage_table_candidates == ["stage"]
    assert owned.state.owned_stage_resources == [("stage", "stage")]


def test_checkpoint_count_record_must_match_its_unchanged_content_receipt(monkeypatch):
    prepared, owned = checkpoint_input(monkeypatch)
    receipt = NativeSnapshot(2, ("same",))
    owned.snapshots["stage"] = (("id",), receipt)
    owned.count = 3
    monkeypatch.setattr(checkpoint, "capture_native_snapshot", lambda *_: receipt)
    with pytest.raises(InvalidSqlInputError, match="row count changed before publication"):
        checkpoint.require_native_checkpoint(prepared, {"connection": object()})


def test_conversion_snapshot_count_drift_never_marks_checkpoint_publishable(monkeypatch):
    prepared, owned = checkpoint_input(monkeypatch)
    owned.table = owned.count = None
    inserted = []
    adapter = SimpleNamespace(insert_from_query=lambda *a, **k: inserted.append(a))
    monkeypatch.setattr(checkpoint, "get_backend_adapter", lambda _: adapter)
    monkeypatch.setattr(checkpoint, "_raw_checkpoint_query", lambda *_: "SELECT id FROM stage")
    monkeypatch.setattr(checkpoint, "_require_timestamp_storage", lambda *a, **k: None)
    monkeypatch.setattr(checkpoint, "_create_checkpoint_stage", lambda *a, **k: "converted")
    monkeypatch.setattr(
        checkpoint, "_require_stage_snapshot", lambda *_: NativeSnapshot(2, ("raw",))
    )
    monkeypatch.setattr(checkpoint, "_checkpoint_count", lambda *_: 2)
    monkeypatch.setattr(
        checkpoint, "_capture_stage_snapshot", lambda *_: NativeSnapshot(3, ("changed",))
    )
    source = checkpoint._NativeCheckpointSource("stage", "stage", {"id": "BIGINT"}, 2)
    with pytest.raises(InvalidSqlInputError, match="changed during conversion certification"):
        checkpoint._convert_checkpoint(prepared, owned, object(), source)
    assert len(inserted) == 1
    assert inserted[0][1] == "converted"
    assert owned.table is None
    assert owned.count is None


def test_native_checkpoint_rechecks_count_after_private_source_snapshot(monkeypatch):
    prepared, owned = checkpoint_input(monkeypatch)
    prepared.options.input_resolution["source_schema"] = [SourceColumn("id", "BIGINT")]
    owned.table = owned.count = None
    inserts = []
    monkeypatch.setattr(
        checkpoint,
        "get_backend_adapter",
        lambda _: SimpleNamespace(insert_from_query=lambda *a, **k: inserts.append(a)),
    )
    monkeypatch.setattr(
        checkpoint,
        "_checkpoint_input",
        lambda *_: checkpoint.NativeTextProjection("SELECT id", {"id": "BIGINT"}, (), {}),
    )
    monkeypatch.setattr(checkpoint, "_create_checkpoint_stage", lambda *a, **k: "stage")
    monkeypatch.setattr(checkpoint, "_source_session_scope", lambda *_: nullcontext())
    monkeypatch.setattr(
        checkpoint, "_capture_stage_snapshot", lambda *_: NativeSnapshot(2, ("first",))
    )
    monkeypatch.setattr(checkpoint, "_require_source_flags", lambda *_: None)
    monkeypatch.setattr(checkpoint, "_resolve_inferred_schema", lambda *_: None)
    monkeypatch.setattr(checkpoint, "_checkpoint_count", lambda *_: 3)
    with pytest.raises(InvalidSqlInputError, match="changed during source certification"):
        checkpoint._prepare_native_checkpoint(prepared, {"connection": object()})
    assert len(inserts) == 1
    assert owned.table is None
    assert owned.count is None


def test_direct_decoded_native_sql_uses_bound_source_types_and_context(monkeypatch):
    context = {"driver": "http", "strings_as_bytes": True}
    prepared = SimpleNamespace(
        schema={"id": "String"},
        options=SimpleNamespace(
            to_db_backend="ch",
            source_sql="SELECT id FROM source",
            input_resolution={
                "native_decoded_replay": True,
                "source_schema": [SourceColumn("id", "UInt64")],
            },
        ),
    )
    observed = []
    monkeypatch.setattr(query_input, "get_backend_adapter", lambda _: "adapter")
    monkeypatch.setattr(native_text_context, "resolved_native_text_context", lambda _: context)
    monkeypatch.setattr(
        native_copy_validation,
        "native_copy_query",
        lambda *a, **k: observed.append((a, k)) or "converted SQL",
    )
    assert query_input.direct_native_query_sql(prepared) == "converted SQL"
    assert observed == [
        (
            (
                "adapter",
                "(SELECT id FROM source) AS native_source",
                {"id": "UInt64"},
                {"id": "String"},
            ),
            {"context": context},
        )
    ]


@pytest.mark.parametrize("assignment_required", [False, True])
@pytest.mark.parametrize("context_present", [False, True])
def test_reusing_prepared_input_rebinds_context_before_optional_assignment(
    monkeypatch, assignment_required, context_present
):
    events = []
    resolution = {"native_text_context": {}, "source_schema": [SourceColumn("id", "BIGINT")]}
    if not context_present:
        resolution.pop("native_text_context")
    options = SimpleNamespace(
        from_db_key="source",
        to_db_key="target",
        to_db_backend="gp",
        source_sql="SELECT id",
        input_resolution=resolution,
    )
    prepared = SimpleNamespace(options=options, schema={"id": "BIGINT"}, frozen=False)
    source, target = {"connection": object()}, {"connection": object()}
    monkeypatch.setattr(
        query_input, "require_frozen_configuration", lambda _: events.append("config")
    )
    monkeypatch.setattr(
        query_input, "freeze_destination_timezone", lambda *_: events.append("zone")
    )
    monkeypatch.setattr(query_input, "get_connection_config", lambda name: name)
    monkeypatch.setattr(
        query_input, "bind_native_text_context", lambda *a, **k: events.append("context")
    )
    monkeypatch.setattr(query_input, "requires_query_assignment", lambda *_: assignment_required)
    monkeypatch.setattr(query_input, "_prepare_assignment", lambda *a: events.append("assignment"))
    monkeypatch.setattr(
        query_input,
        "validate_query_client_input",
        lambda *a, **k: events.append(("validate", k["python_consumer"])),
    )
    assert query_input._reuse_prepared_query_input(prepared, source, target, {}) is prepared
    assert events == [
        "config",
        "zone",
        *(["context"] if context_present else []),
        *(["assignment"] if assignment_required else []),
        ("validate", False),
    ]


def test_pending_native_input_without_staging_rejects_before_any_assignment(monkeypatch):
    config = SimpleNamespace(connection_key="gp", transfer_staging_schema=None)
    monkeypatch.setattr(query_input, "get_connection_config", lambda _: config)
    monkeypatch.setattr(query_input, "configuration_identity_from_configs", lambda _: {})
    monkeypatch.setattr(
        query_input,
        "resolve_operation_ddl",
        lambda *a, **k: SimpleNamespace(
            regular_properties=None, staging_properties=None, staging_ch_policy=None
        ),
    )
    monkeypatch.setattr(
        query_input,
        "prepare_native_sql_assignment",
        lambda *_: pytest.fail("staged without schema"),
    )
    request = query_input.QueryInputRequest(
        "gp", "gp", "sandbox.target", "SELECT id", {"id": "CIDR"}, source_values_in_python=False
    )
    cache = {}
    with pytest.raises(InvalidSqlInputError, match="requires transfer_staging_schema"):
        query_input.prepare_query_input(
            request, {"connection": object()}, cache, [SourceColumn("id", "CIDR")]
        )
    assert "prepared_query_input" not in cache


def test_publication_requires_scoped_target_receipt_before_publish(monkeypatch):
    prepared = SimpleNamespace(
        options=SimpleNamespace(
            to_db_backend="gp",
            to_db_key="gp",
            input_resolution={"publication_ownership": SimpleNamespace(scoped_resources=[])},
        )
    )
    monkeypatch.setattr(replay, "get_backend_adapter", lambda _: object())
    monkeypatch.setattr(replay, "supports_created_resource_identity", lambda _: True)
    with pytest.raises(InvalidSqlInputError, match="acknowledged target generation"):
        replay._prepare_publication_attempt(
            prepared,
            {"connection": object()},
            SqlOperationMetadata(),
            1,
            lambda: pytest.fail("verified missing target"),
        )


@pytest.mark.parametrize("ownership", [None, SimpleNamespace(scoped_resources=[])])
def test_unowned_publication_retry_cannot_open_another_connection(monkeypatch, ownership):
    prepared = SimpleNamespace(
        options=SimpleNamespace(
            to_db_backend="gp",
            to_db_key="gp",
            input_resolution={"publication_ownership": ownership},
        )
    )
    monkeypatch.setattr(replay, "get_backend_adapter", lambda _: object())
    monkeypatch.setattr(
        replay, "replace_connection", lambda *_: pytest.fail("reconnected unowned target")
    )
    metadata = SqlOperationMetadata()
    original = object()
    connection_ref = {"connection": original}
    with pytest.raises(InvalidSqlInputError, match="retry requires the acknowledged") as caught:
        replay._prepare_publication_attempt(prepared, connection_ref, metadata, 2, None)
    assert caught.value.analytics_toolkit_sql_retry_safe is False
    assert connection_ref["connection"] is original
    assert metadata.data_write_replay_possible is None


def test_publication_retry_uses_custom_factory_and_recovers_without_second_insert(monkeypatch):
    events = []
    old, new = object(), object()
    resource, receipt = object(), NativeSnapshot(2, ("done",))
    prepared = SimpleNamespace(
        columns=["id"],
        options=SimpleNamespace(
            to_db_backend="gp",
            to_db_key="gp",
            target_table="target",
            input_resolution={
                "publication_ownership": SimpleNamespace(scoped_resources=[resource]),
                "publication_open_connection": lambda key: events.append(("open", key)) or new,
                "publication_empty_target": True,
                "publication_generation": "generation",
                "native_checkpoint": SimpleNamespace(
                    table="stage", snapshots={"stage": (("id",), receipt)}
                ),
            },
        ),
    )
    ref = {"connection": old}
    monkeypatch.setattr(replay, "get_backend_adapter", lambda _: "adapter")
    monkeypatch.setattr(
        replay, "close_connection_ref", lambda *a: events.append(("close", ref["connection"]))
    )
    monkeypatch.setattr(
        replay, "replace_connection", lambda *_: pytest.fail("ignored custom factory")
    )
    monkeypatch.setattr(replay, "supports_created_resource_identity", lambda _: True)
    monkeypatch.setattr(
        replay, "require_created_resource", lambda a, c, r: events.append(("resource", c, r))
    )
    monkeypatch.setattr(
        replay, "require_publication_generation", lambda *a: events.append(("generation", a[-1]))
    )
    monkeypatch.setattr(
        replay, "recover_native_publication", lambda *a: events.append(("recover", a[-1])) or 2
    )
    metadata = SqlOperationMetadata()
    assert (
        replay._prepare_publication_attempt(
            prepared, ref, metadata, 2, lambda: events.append("verify")
        )
        == 2
    )
    assert ref["connection"] is new
    assert events == [
        ("close", old),
        ("open", "gp"),
        ("resource", new, resource),
        ("generation", "generation"),
        "verify",
        ("recover", receipt),
    ]
    assert metadata.data_write_replay_possible is True
