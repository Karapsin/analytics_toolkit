"""Named source cursors keep driver result buffers bounded and ownership explicit."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from analytics_toolkit.sql.backends.gp.source_stream import open_read_cursor, open_source_cursor

from tests.sql._support.gp_stream_cursor import Connection


def test_public_stream_gets_metadata_without_draining_greenplum_portal():
    connection = Connection()
    stream = open_source_cursor(connection, "select id from source", exact=False)
    assert len(connection.cursors) == 1
    cursor = connection.cursors[0]
    assert cursor.name.startswith("atk_source_")
    assert cursor.executions == ["select id from source"]
    assert cursor.fetches == [1]
    assert stream.description == [("id", 23)]
    assert stream.fetchmany(0) == []
    assert cursor.fetches == [1]
    assert stream.fetchmany(1) == [(1,)]
    assert stream.fetchmany(1) == [(2,)]
    stream.close()
    assert cursor.closed
    assert connection.rollbacks == 0


@pytest.mark.parametrize(
    "query",
    [
        "(select id from source)",
        " /* prefix */ ( (select id from source union select id from other_source) )",
        "(values (1), (2))",
        "table public.events",
        '/* prefix */ (table "Mixed.Schema"."Mixed.Table")',
    ],
)
def test_parenthesized_and_table_public_reads_use_named_cursor_without_rewriting(query):
    connection = Connection()
    stream = open_read_cursor(object(), connection, query)
    cursor = connection.cursors[0]
    assert cursor.name.startswith("atk_source_")
    assert cursor.executions == [query]
    assert stream.fetchmany(1) == [(1,)]
    stream.close()
    assert cursor.closed


def test_exact_source_discovers_description_separately_then_executes_data_once():
    connection = Connection()

    def execute_exact(backend, conn, cursor, query, **kwargs):
        assert backend == "gp"
        assert conn is connection
        assert kwargs["source_description"] == [("id", 23)]
        assert next(item for item in connection.cursors if item.name is None).closed
        cursor.execute(query)
        return cursor

    stream = open_source_cursor(connection, "select id from source", execute_query=execute_exact)
    data, probe = connection.cursors
    assert probe.name is None
    assert "WHERE 1 = 0" in probe.executions[0]
    assert probe.fetches == []
    assert data.name is not None
    assert data.fetches == []
    assert stream.description == [("id", 23)]
    stream.close()
    assert data.closed


def test_autocommit_is_restored_only_for_owned_read_transaction():
    connection = Connection(autocommit=True)
    stream = open_source_cursor(connection, "select id from source", exact=False)
    assert connection.autocommit is False
    stream.close()
    stream.close()
    assert connection.autocommit is True
    assert connection.rollbacks == 1


def test_fully_drained_owned_autocommit_read_commits_and_restores_once():
    connection = Connection(autocommit=True)
    stream = open_source_cursor(connection, "select id from source", exact=False)
    assert connection.commits == 0  # The first row is buffered for the consumer.
    assert stream.fetchmany(10) == [(1,), (2,)]
    assert connection.commits == 0
    assert stream.fetchmany(10) == []
    stream.close()
    assert connection.commits == 1
    assert connection.rollbacks == 0
    assert connection.autocommit is True
    assert connection.cursors[0].closed


def test_owned_commit_failure_is_an_operation_failure_with_rollback_and_restore():
    connection = Connection(autocommit=True)
    stream = open_source_cursor(connection, "select id from source", exact=False)

    def fail_commit():
        message = "commit failed"
        raise OSError(message)

    connection.commit = fail_commit
    assert stream.fetchmany(10) == [(1,), (2,)]
    with pytest.raises(OSError, match="commit failed"):
        stream.fetchmany(10)
    stream.close()
    assert connection.rollbacks == 1
    assert connection.autocommit is True


def test_owned_commit_error_survives_failed_rollback_and_restore(capsys):
    class BrokenRestoreConnection(Connection):
        @property
        def autocommit(self):
            return self._autocommit

        @autocommit.setter
        def autocommit(self, value):
            if value and hasattr(self, "_autocommit"):
                message = "restore failed"
                raise RuntimeError(message)
            self._autocommit = value

    connection = BrokenRestoreConnection(autocommit=True)
    stream = open_source_cursor(connection, "select id from source", exact=False)

    def fail_commit():
        message = "primary commit failed"
        raise OSError(message)

    def fail_rollback():
        message = "rollback failed"
        raise RuntimeError(message)

    connection.commit = fail_commit
    connection.rollback = fail_rollback
    stream.fetchmany(10)
    with pytest.raises(OSError, match="primary commit failed"):
        stream.fetchmany(10)
    assert "rollback_source_stream also failed" in capsys.readouterr().out


def test_owned_fetch_failure_rolls_back_instead_of_committing():
    connection = Connection(autocommit=True)
    stream = open_source_cursor(connection, "select id from source", exact=False)

    def fail_fetch(size):
        message = "fetch failed"
        raise OSError(message)

    connection.cursors[0].fetchmany = fail_fetch
    with pytest.raises(OSError, match="fetch failed"):
        stream.fetchmany(10)
    stream.close()
    assert connection.commits == 0
    assert connection.rollbacks == 1
    assert connection.autocommit is True


def test_execution_failure_closes_named_cursor_and_restores_autocommit():
    connection = Connection(autocommit=True)

    def fail(*args, **kwargs):
        message = "source failed"
        raise RuntimeError(message)

    with pytest.raises(RuntimeError, match="source failed"):
        open_source_cursor(connection, "select id from source", execute_query=fail)
    assert all(cursor.closed for cursor in connection.cursors)
    assert connection.autocommit is True
    assert connection.rollbacks == 1


@pytest.mark.parametrize(
    "query",
    [
        "show search_path",
        "explain select id from source",
        "insert into target values (1) returning id",
        "with changed as (delete from target returning id) select id from changed",
        "(with changed as (delete from target returning id) select id from changed)",
        "(select id into created from source)",
        "table public.events; delete from target",
    ],
)
def test_nonpure_public_reads_preserve_ordinary_statement_execution(query):
    connection = Connection()
    cursor = open_read_cursor(object(), connection, query)
    assert len(connection.cursors) == 1
    assert cursor.name is None
    assert cursor.executions == [query]
    assert cursor.fetches == []
    cursor.close()


def test_missing_named_result_metadata_fails_and_closes_cursor():
    connection = Connection()
    cursor = connection.cursor(name="named")
    cursor.fetchmany = lambda size: []
    connection.cursor = lambda **kwargs: cursor
    with pytest.raises(ValueError, match="complete column metadata"):
        open_source_cursor(connection, "select id from source", exact=False)
    assert cursor.closed


def test_close_failure_keeps_primary_when_owned_rollback_also_fails():
    connection = Connection(autocommit=True)
    stream = open_source_cursor(connection, "select id from source", exact=False)

    def fail_close():
        message = "primary close failure"
        raise OSError(message)

    def fail_rollback():
        message = "secondary rollback failure"
        raise RuntimeError(message)

    connection.cursors[0].close = fail_close
    connection.rollback = fail_rollback
    with pytest.raises(OSError, match="primary close failure"):
        stream.close()
    assert connection.autocommit is True


def test_owned_rollback_failure_keeps_completed_result_and_restores_autocommit(capsys):
    connection = Connection(autocommit=True)
    stream = open_source_cursor(connection, "select id from source", exact=False)

    def fail_rollback():
        message = "rollback failed"
        raise OSError(message)

    connection.rollback = fail_rollback
    stream.close()
    assert connection.autocommit is True
    assert "SQL rollback_source_stream also failed" in capsys.readouterr().out


def test_known_nonfloat_schema_keeps_actual_extra_result_columns():
    connection = Connection()
    columns = [SimpleNamespace(name="id", native_type="BIGINT")]

    def execute_exact(backend, conn, cursor, query, **kwargs):
        assert kwargs["source_description"] is None
        cursor.execute(query)
        cursor.rows = [(1, 7)]
        original_fetch = cursor.fetchmany

        def fetch(size):
            rows = original_fetch(size)
            cursor.description = [("id", 23), ("ordinal", 23)]
            return rows

        cursor.fetchmany = fetch
        return cursor

    stream = open_source_cursor(
        connection,
        "select id, ordinal from source",
        source_columns=columns,
        execute_query=execute_exact,
    )
    assert len(connection.cursors) == 1
    assert stream.description == [("id", 23), ("ordinal", 23)]
    assert stream.fetchmany(1) == [(1, 7)]
    stream.close()


def test_explicit_begin_on_autocommit_connection_remains_caller_owned():
    class PendingConnection(Connection):
        def __init__(self):
            self.autocommit_changes = []
            super().__init__(autocommit=True)
            self.autocommit_changes.clear()

        @property
        def autocommit(self):
            return self._autocommit

        @autocommit.setter
        def autocommit(self, value):
            self._autocommit = value
            self.autocommit_changes.append(value)

        def get_transaction_status(self):
            return 2  # libpq PQTRANS_INTRANS: explicit BEGIN is still active.

    connection = PendingConnection()
    stream = open_source_cursor(connection, "select id from source", exact=False)
    assert stream.fetchmany(1) == [(1,)]
    stream.close()
    assert connection.autocommit is True
    assert connection.autocommit_changes == []
    assert connection.rollbacks == 0


def test_idle_driver_transaction_is_owned_and_restored():
    connection = Connection(autocommit=True)
    connection.get_transaction_status = lambda: 0
    stream = open_source_cursor(connection, "select id from source", exact=False)
    assert connection.autocommit is False
    stream.close()
    assert connection.autocommit is True
    assert connection.rollbacks == 1
