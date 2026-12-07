"""Final execute_read streams share the setup transaction and preserve dataframe types."""

from __future__ import annotations

import importlib

import pytest
from analytics_toolkit import sql

execute_module = importlib.import_module("analytics_toolkit.sql.dml.io.execute_read")
read_module = importlib.import_module("analytics_toolkit.sql.dml.io.read_sql")


class TransactionCursor:
    def __init__(self, connection, name=None):
        self.connection = connection
        self.name = name
        self.description = None
        self.rows = []
        self.offset = 0
        self.close_calls = 0

    def execute(self, query):
        self.connection.executed.append((self.name, query))
        if "BEGIN" in query.upper():
            self.connection.manual_transaction = True
        if "INSERT INTO" in query.upper():
            self.connection.pending.append((2**63,))
        if query.upper().startswith("SELECT"):
            if "SET_CONFIG" in query.upper():
                self.connection.pending_setting = "temp_scope"
                self.rows = [("temp_scope",)]
            elif "CURRENT_SETTING" in query.upper():
                self.rows = [(self.connection.pending_setting or self.connection.setting,)]
            else:
                self.rows = [*self.connection.committed, *self.connection.pending]
            self.description = None if self.name else (("id",),)

    def fetchmany(self, size):
        self.description = (("id",),)
        batch = self.rows[self.offset : self.offset + size]
        self.offset += len(batch)
        return batch

    def fetchall(self):
        pytest.fail("Final rows must not be collected in an intermediate complete row list.")

    def close(self):
        self.close_calls += 1


class TransactionConnection:
    def __init__(self, *, autocommit=False):
        self.autocommit = autocommit
        self.manual_transaction = False
        self.pending = []
        self.pending_setting = None
        self.setting = "public"
        self.committed = []
        self.cursors = []
        self.executed = []
        self.commit_calls = 0
        self.rollback_calls = 0
        self.close_calls = 0

    def get_transaction_status(self):
        return 2 if self.manual_transaction or self.pending or self.pending_setting else 0

    def cursor(self, name=None, withhold=False):
        assert not (name and self.autocommit and not withhold)
        cursor = TransactionCursor(self, name)
        self.cursors.append(cursor)
        return cursor

    def commit(self):
        self.commit_calls += 1
        self.committed.extend(self.pending)
        self.pending.clear()
        if self.pending_setting is not None:
            self.setting = self.pending_setting
            self.pending_setting = None
        self.manual_transaction = False

    def rollback(self):
        self.rollback_calls += 1
        self.pending.clear()
        self.pending_setting = None
        self.manual_transaction = False

    def close(self):
        self.close_calls += 1


@pytest.mark.parametrize("explicit_begin", [False, True])
def test_execute_read_preserves_setup_insert_until_final_select_and_commit(
    monkeypatch, explicit_begin
):
    connection = TransactionConnection(autocommit=explicit_begin)
    monkeypatch.setattr(execute_module, "get_sql_connection", lambda _key: connection)
    query = (
        "BEGIN; " if explicit_begin else ""
    ) + "INSERT INTO counter VALUES (1); SELECT id FROM counter"
    result = sql.execute_read("gp", query, retry_cnt=1)
    assert result.id.tolist() == [2**63]
    assert str(result.dtypes.iloc[0]) == "UInt64"
    assert connection.committed == [(2**63,)]
    assert connection.pending == []
    assert connection.commit_calls == 1
    assert connection.rollback_calls == 0
    assert connection.autocommit is explicit_begin
    assert connection.close_calls == 1
    assert len(connection.cursors) == 2
    assert connection.cursors[0].name is None
    assert connection.cursors[1].name.startswith("atk_source_")
    assert all(cursor.close_calls == 1 for cursor in connection.cursors)
    assert sum("SELECT id FROM counter" in query for _name, query in connection.executed) == 1


def test_read_dbapi_cursor_compatibility_uses_bounded_pages(monkeypatch):
    connection = TransactionConnection()
    connection.committed = [(1,), (2,), (None,)]
    cursor = TransactionCursor(connection)
    original = cursor.fetchmany
    calls = []

    def fetchmany(size):
        calls.append(size)
        return original(min(size, 2))

    monkeypatch.setattr(cursor, "fetchmany", fetchmany)
    result = execute_module._read_dbapi_cursor(cursor, "SELECT id FROM counter", "gp", False)
    assert result.id.iloc[0] == 1
    assert result.id.iloc[1] == 2
    assert result.id.isna().tolist() == [False, False, True]
    assert str(result.dtypes.iloc[0]) == "Int64"
    assert calls == [10_000, 10_000, 10_000]
    assert cursor.close_calls == 0  # The caller retains ownership of this compatibility cursor.


def test_autocommit_setup_select_persists_session_setting_for_final_select(monkeypatch):
    connection = TransactionConnection(autocommit=True)
    monkeypatch.setattr(execute_module, "get_sql_connection", lambda _key: connection)
    result = sql.execute_read(
        "gp",
        "SELECT set_config('search_path', 'temp_scope', false); "
        "SELECT current_setting('search_path')",
        retry_cnt=1,
    )
    assert result.id.tolist() == ["temp_scope"]
    assert connection.setting == "temp_scope"
    assert connection.pending_setting is None
    assert (
        connection.commit_calls == 3
    )  # Two completed autocommit SELECTs and existing batch commit.
    assert connection.rollback_calls == 0
    assert connection.autocommit is True


def test_autocommit_plain_read_commits_select_function_effects(monkeypatch):
    connection = TransactionConnection(autocommit=True)
    monkeypatch.setattr(read_module, "get_sql_connection", lambda _key: connection)
    assert (
        sql.read(
            "gp",
            "SELECT set_config('search_path', 'temp_scope', false)",
            output_type="scalar",
            retry_cnt=1,
        )
        == "temp_scope"
    )
    assert connection.setting == "temp_scope"
    assert connection.pending_setting is None
    assert connection.commit_calls == 1
    assert connection.rollback_calls == 0
    assert connection.autocommit is True


def test_autocommit_stream_export_failure_before_eof_rolls_back_select_effects(
    monkeypatch, tmp_path
):
    exports = importlib.import_module("analytics_toolkit.sql.dml.io.read_exports")
    connection = TransactionConnection(autocommit=True)
    monkeypatch.setattr(read_module, "get_sql_connection", lambda _key: connection)

    def fail_writer(batches, handle):
        assert next(batches).row_count == 0
        assert next(batches).row_count == 1
        message = "writer failed before EOF"
        raise OSError(message)

    monkeypatch.setattr(exports, "_csv_batches", fail_writer)
    with pytest.raises(OSError, match="writer failed before EOF"):
        sql.read(
            "gp",
            "SELECT set_config('search_path', 'temp_scope', false)",
            export_only=True,
            to_csv=str(tmp_path / "result.csv"),
            retry_cnt=1,
        )
    assert connection.setting == "public"
    assert connection.pending_setting is None
    assert connection.commit_calls == 0
    # Owned portal rollback and existing failed-operation cleanup both run.
    assert connection.rollback_calls == 2
    assert connection.autocommit is True
