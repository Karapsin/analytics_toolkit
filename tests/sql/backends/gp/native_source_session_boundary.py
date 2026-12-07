"""Source-local decoder policy is retained before the DBAPI write commits."""

from __future__ import annotations

from types import SimpleNamespace

from analytics_toolkit.sql.backends import get_backend_adapter
from analytics_toolkit.sql.dml.query_native_checkpoint import _source_session_scope


def test_raw_checkpoint_captures_source_statement_timezone_before_commit():
    state = SimpleNamespace(timezone="UTC", closed=0, commits=0)

    class Cursor:
        rowcount = 2

        def execute(self, statement):
            assert statement.startswith("INSERT INTO ")
            state.timezone = "America/Los_Angeles"

        def close(self):
            state.closed += 1

    class Connection:
        def cursor(self):
            return Cursor()

        def get_parameter_status(self, name):
            return state.timezone if name == "TimeZone" else "UTF8"

        def commit(self):
            state.commits += 1
            state.timezone = "UTC"

    prepared = SimpleNamespace(options=SimpleNamespace(to_db_backend="gp", input_resolution={}))
    connection = Connection()
    with _source_session_scope(prepared, {"value": "TIMESTAMPTZ[]"}):
        assert (
            get_backend_adapter("gp").insert_from_query(
                connection, "sandbox.stage", "SELECT value FROM source", {"value": "TIMESTAMPTZ[]"}
            )
            == 2
        )

    assert prepared.options.input_resolution["native_source_session"] == {
        "timezone": "America/Los_Angeles",
        "client_encoding": "UTF8",
        "server_encoding": "UTF8",
    }
    assert state.timezone == "UTC"
    assert state.commits == state.closed == 1
