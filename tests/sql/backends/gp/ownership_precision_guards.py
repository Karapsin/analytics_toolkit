"""Native object generations and final temporal precision remain independent proofs."""

from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from analytics_toolkit.sql.backends.gp import creation_identity as ownership
from analytics_toolkit.sql.backends.gp import temporal_exactness as precision
from analytics_toolkit.sql.backends.gp.native_assignment import NativeAssignmentError
from analytics_toolkit.sql.ddl.creation_resources import (
    CreatedResourceChangedError,
    CreatedTableResource,
    CreationScope,
)


def _cursor(rows):
    return SimpleNamespace(execute=Mock(), fetchall=lambda: rows, close=Mock())


@pytest.mark.parametrize(
    "rows", [[], [("db", None, None, 0, 2, 3)], [("db",)], [("db", None, None, 1, 2, 3)] * 2]
)
def test_owned_relation_requires_one_present_positive_object_id(rows):
    cursor = _cursor(rows)
    with pytest.raises(CreatedResourceChangedError):
        ownership._required_identity(cursor, CreatedTableResource("db.t", "gp"))
    cursor.execute.assert_called_once()


def test_generation_check_uses_catalog_oid_not_rewrite_file_and_closes_cursor():
    identity = ownership.RelationIdentity("db", None, None, 101, 200, 300)
    resource = CreatedTableResource("db.t", "gp", certificate=identity)
    cursor = _cursor([("db", None, None, 101, 201, 300)])
    connection = SimpleNamespace(cursor=lambda: cursor)
    ownership.require_created_resource(connection, resource)
    cursor.close.assert_called_once()
    cursor = _cursor([("db", None, None, 102, 201, 300)])
    with pytest.raises(CreatedResourceChangedError):
        ownership.require_created_resource(connection, resource)
    cursor.close.assert_called_once()


def test_owned_create_refuses_autocommit_and_preserves_error_when_rollback_fails():
    adapter = SimpleNamespace(commit_commands=True)
    resource = CreatedTableResource("db.t", "gp")
    with pytest.raises(CreatedResourceChangedError, match="transactional connection"):
        ownership.execute_created_table(
            adapter, SimpleNamespace(autocommit=True), "CREATE TABLE db.t (id int)", resource
        )
    failure = OSError("submission failed")
    cursor = _cursor([])
    cursor.execute.side_effect = failure
    connection = SimpleNamespace(
        autocommit=False,
        cursor=lambda: cursor,
        rollback=Mock(side_effect=OSError("rollback failed")),
    )
    with pytest.raises(OSError, match="submission failed") as caught:
        ownership.execute_created_table(adapter, connection, "CREATE TABLE db.t (id int)", resource)
    assert caught.value is failure
    connection.rollback.assert_called_once()
    cursor.close.assert_called_once()


def test_owned_drop_rejects_scope_changes_and_does_not_drop_an_absent_table():
    identity = ownership.RelationIdentity("db", None, None, 101, 200, 300)
    resource = CreatedTableResource("db.t", "gp", certificate=identity)
    adapter = SimpleNamespace(commit_commands=True)
    for unproved in [
        replace(resource, certificate=None),
        replace(resource, scope=CreationScope("cluster", cluster="foreign")),
    ]:
        with pytest.raises(CreatedResourceChangedError):
            ownership.drop_created_resource(adapter, object(), unproved)
        with pytest.raises(CreatedResourceChangedError):
            ownership.require_created_resource(object(), unproved)
    with pytest.raises(CreatedResourceChangedError):
        ownership.drop_created_resource(adapter, SimpleNamespace(autocommit=True), resource)
    cursor = _cursor([])
    connection = SimpleNamespace(autocommit=False, cursor=lambda: cursor, commit=Mock())
    ownership.drop_created_resource(adapter, connection, resource)
    assert cursor.execute.call_count == 1
    assert cursor.execute.call_args.args[0].startswith("SELECT")
    connection.commit.assert_called_once()
    cursor.close.assert_called_once()


@pytest.mark.parametrize("array", [False, True])
@pytest.mark.parametrize("mismatch", [False, True])
def test_interval_precision_compares_calendar_components_and_array_bounds(
    monkeypatch, array, mismatch
):
    suffix = "[]" if array else ""
    adapter = SimpleNamespace(quote_identifier=lambda value: '"' + value + '"')
    cursor = SimpleNamespace(
        execute=Mock(), fetchone=lambda: (1,) if mismatch else None, close=Mock()
    )
    connection = SimpleNamespace(cursor=lambda: cursor)
    context = object()
    require_context = Mock()
    monkeypatch.setattr(precision, "require_native_assignment_context", require_context)

    def validate():
        precision.validate_temporal_assignment_exactness(
            adapter,
            connection,
            "db.stage",
            {"elapsed": "INTERVAL(6)" + suffix},
            {"elapsed": "INTERVAL(3)" + suffix},
            session_context=context,
        )

    if mismatch:
        with pytest.raises(NativeAssignmentError, match="exact final temporal precision"):
            validate()
    else:
        validate()
    require_context.assert_called_once_with(adapter, connection, context, query_label=None)
    statement = cursor.execute.call_args.args[0]
    assert "EXTRACT(MONTH" in statement
    assert "EXTRACT(DAY" in statement
    assert ("array_dims" in statement) is array
    assert ("WITH ORDINALITY" in statement) is array
    cursor.close.assert_called_once()


def test_precision_validation_needs_frozen_context_only_for_actual_narrowing():
    adapter = SimpleNamespace(quote_identifier=lambda value: '"' + value + '"')
    with pytest.raises(NativeAssignmentError, match="frozen assignment session context"):
        precision.validate_temporal_assignment_exactness(
            adapter, object(), "db.stage", {"clock": "TIME(6)"}, {"clock": "TIME(3)"}
        )
    precision.validate_temporal_assignment_exactness(
        adapter,
        object(),
        "db.stage",
        {"ignored": "DATE", "ordinary": "INTEGER", "custom": "public.custom"},
        {"ordinary": "INTEGER", "custom": "public.custom"},
    )


@pytest.mark.parametrize("exists", [False, True])
def test_cleanup_respects_caller_managed_transaction_when_commit_commands_is_false(exists):
    identity = ownership.RelationIdentity("db", None, None, 101, 200, 300)
    resource = CreatedTableResource("db.t", "gp", certificate=identity)
    cursor = _cursor([("db", None, None, 101, 200, 300)] if exists else [])
    connection = SimpleNamespace(autocommit=False, cursor=lambda: cursor, commit=Mock())
    ownership.drop_created_resource(SimpleNamespace(commit_commands=False), connection, resource)
    connection.commit.assert_not_called()
    assert any("DROP TABLE" in call.args[0] for call in cursor.execute.call_args_list) is exists
    cursor.close.assert_called_once()


def test_owned_create_can_return_generation_without_committing_callers_transaction():
    cursor = _cursor([("db", None, None, 101, 200, 300)])
    connection = SimpleNamespace(autocommit=False, cursor=lambda: cursor, commit=Mock())
    resource = ownership.execute_created_table(
        SimpleNamespace(commit_commands=False),
        connection,
        "CREATE TABLE db.t (id int)",
        CreatedTableResource("db.t", "gp"),
    )
    assert resource.certificate.relation_oid == 101
    connection.commit.assert_not_called()
