"""Portal fallbacks preserve driver behavior without losing stream cleanup."""

from types import SimpleNamespace

import pytest
from analytics_toolkit.sql.backends.gp.labeled_portal import with_labeled_fetch
from analytics_toolkit.sql.backends.gp.source_stream import open_read_cursor, open_source_cursor
from psycopg2 import extensions


class Portal:
    def __init__(self, connection, name="selected_portal", **_options):
        self.connection = connection
        self.name = name
        self.arraysize = 0
        self.string_types = {}
        self.binary_types = None
        self.tzinfo_factory = object()
        self.description = []
        self.fetches = []
        self.closed = False
        self.rows = [()]

    def execute(self, statement):
        self.statement = statement

    def fetchmany(self, size=None):
        self.fetches.append(size)
        count = self.arraysize if size is None else size
        if count < 0:
            message = "invalid driver fetch size"
            raise ValueError(message)
        rows, self.rows = self.rows[:count], self.rows[count:]
        return rows

    def close(self):
        self.closed = True


def test_comment_only_label_prefix_and_nonpositive_fetch_remain_driver_owned(monkeypatch):
    monkeypatch.setattr(extensions, "cursor", Portal)

    def forbidden_page():
        pytest.fail("A nonpositive fetch must remain with the original driver cursor")

    raw = Portal(SimpleNamespace(cursor=forbidden_page))
    query = "  /* analytics_toolkit query_label=guard */\n-- ordinary trailing comment\n  "
    wrapped = with_labeled_fetch(raw, query)
    assert wrapped is not raw
    assert wrapped.description is raw.description
    assert wrapped.fetchmany() == []
    assert wrapped.fetchmany(0) == []
    with pytest.raises(ValueError, match="invalid driver fetch size"):
        wrapped.fetchmany(-1)
    assert raw.fetches == [None, 0, -1]


def test_labeled_page_with_no_custom_decoders_still_copies_timezone_and_closes(monkeypatch):
    monkeypatch.setattr(extensions, "cursor", Portal)
    registrations = []
    monkeypatch.setattr(extensions, "register_type", lambda *args: registrations.append(args))
    monkeypatch.setattr(extensions, "quote_ident", lambda name, _connection: '"' + name + '"')
    page = Portal(None, None)
    page.arraysize = 1
    page.description = [("value", 23)]
    connection = SimpleNamespace(cursor=lambda: page)
    raw = Portal(connection)
    wrapped = with_labeled_fetch(raw, "/* analytics_toolkit query_label=page */ SELECT value")
    assert wrapped.fetchmany(1) == [()]
    assert page.tzinfo_factory is raw.tzinfo_factory
    assert page.closed
    assert registrations == []
    assert (
        page.statement
        == '/* analytics_toolkit query_label=page */\nFETCH FORWARD 1 FROM "selected_portal"'
    )
    final_page = Portal(None, None)
    final_page.rows = []
    connection.cursor = lambda: final_page
    assert wrapped.fetchmany(1) == []
    assert final_page.closed


def test_zero_column_source_stream_proxies_cursor_and_needs_no_value_decoder(monkeypatch):
    monkeypatch.setattr(extensions, "cursor", Portal)
    registrations = []
    monkeypatch.setattr(extensions, "register_type", lambda *args: registrations.append(args))
    connection = SimpleNamespace(autocommit=False)
    cursor = Portal(connection)
    cursor.arraysize = 1
    connection.cursor = lambda **options: cursor
    stream = open_source_cursor(connection, "SELECT FROM source", exact=False, discard_values=True)
    assert stream.name == "selected_portal"
    assert stream.description == []
    assert stream.fetchmany(1) == [()]
    stream.close()
    assert cursor.closed
    assert registrations == []


@pytest.mark.parametrize("close_fails", [False, True])
def test_nonnative_read_failure_preserves_primary_error_and_closes_cursor(close_fails):
    primary = RuntimeError("source statement failed")
    closed = []

    def execute(_query):
        raise primary

    def close():
        closed.append(True)
        if close_fails:
            message = "cleanup also failed"
            raise OSError(message)

    cursor = SimpleNamespace(execute=execute, close=close)
    with pytest.raises(RuntimeError, match="source statement failed") as caught:
        open_read_cursor(
            object(),
            SimpleNamespace(cursor=lambda: cursor),
            "UPDATE target SET value = 1 RETURNING value",
        )
    assert caught.value is primary
    assert closed == [True]
