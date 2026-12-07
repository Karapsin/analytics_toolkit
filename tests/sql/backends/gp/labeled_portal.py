"""Labeled FETCH pages preserve driver quoting, local decoders and portal ownership."""

from __future__ import annotations

import struct
from contextlib import contextmanager
from decimal import Decimal
from types import SimpleNamespace

import pytest
from analytics_toolkit.sql.backends.gp.source_float_wire import ExactFloatCursor
from analytics_toolkit.sql.backends.gp.source_stream import open_source_cursor
from analytics_toolkit.sql.execution.observation import observe_sql, observed_connection
from psycopg2 import extensions


class Cursor:
    def __init__(self, connection, name):
        self.connection = connection
        self.name = name
        self.arraysize = 2
        self.description = None
        self.string_types = {1700: connection.decode}
        self.binary_types = {}
        self.tzinfo_factory = connection.timezone
        self.decoder = None
        self.closed = False
        self.executions = []

    def execute(self, query):
        assert not self.name or not self.executions, "portal DECLARE may execute only once"
        self.executions.append(query)
        if self.name is None:
            assert query.endswith(f'FROM "{self.connection.portal}"')
            if self.connection.failure is not None:
                raise self.connection.failure
            assert self.decoder is self.connection.decode
            assert self.tzinfo_factory is self.connection.timezone
            self.description = (("value", 1700),)

    def fetchmany(self, size):
        if self.name is not None:
            assert size == 0, "positive fetch must carry the label on a separate bounded cursor"
            self.connection.rows.clear()
            return []
        rows, self.connection.rows = self.connection.rows[:size], self.connection.rows[size:]
        return [(None if value is None else self.decoder(value),) for value in rows]

    def close(self):
        self.closed = True


class Connection:
    autocommit = True

    def __init__(self, decode, rows):
        self.decode = decode
        self.rows = rows
        self.timezone = object()
        self.cursors = []
        self.portal = None
        self.failure = None

    def get_transaction_status(self):
        return 2  # Caller-owned BEGIN on an autocommit connection.

    def cursor(self, name=None, withhold=False):
        assert name is None or withhold
        if name is not None:
            self.portal = name
        cursor = Cursor(self, name)
        self.cursors.append(cursor)
        return cursor

    def commit(self):
        pytest.fail("Caller owns the explicit transaction")

    def rollback(self):
        pytest.fail("Caller owns the explicit transaction")


def install_driver(monkeypatch, connection):
    monkeypatch.setattr(extensions, "cursor", Cursor)

    def quote(name, selected_connection):
        assert selected_connection is connection
        return '"' + name.replace('"', '""') + '"'

    def register(caster, cursor):
        cursor.decoder = caster

    monkeypatch.setattr(extensions, "quote_ident", quote)
    monkeypatch.setattr(extensions, "register_type", register)


@pytest.mark.parametrize("exact_float", [False, True])
def test_labeled_fetch_uses_bounded_driver_pages_and_preserves_exact_decoder(
    monkeypatch, exact_float
):
    decode = (lambda value: value) if exact_float else Decimal
    value = memoryview(struct.pack("!d", 1.25)) if exact_float else "1.2300"
    connection = Connection(decode, [value, None, value])
    install_driver(monkeypatch, connection)
    events = []

    @contextmanager
    def submission(query):
        events.append(("start", query))
        yield
        events.append(("complete", query))

    statement = "/* analytics_toolkit query_label=transfer id=abc */\nSELECT value"

    def execute(_backend, _connection, cursor, query, **_kwargs):
        cursor.execute(query)
        return ExactFloatCursor(cursor, [("value", 701)], [(8, None)])

    with observe_sql(SimpleNamespace(submission=submission)):
        options = (
            {"exact": True, "source_description": [("value", 701)], "execute_query": execute}
            if exact_float
            else {"exact": False}
        )
        stream = open_source_cursor(observed_connection(connection), statement, **options)
        first = stream.fetchmany(2)
        assert first == [(1.25 if exact_float else Decimal("1.2300"),), (None,)]
        assert len(events) == 1
        assert len(stream.fetchmany(2)) == 1
        assert stream.fetchmany(2) == []
        stream.close()
    assert events == [("start", statement), ("complete", statement)]
    assert connection.cursors[0].executions == [statement]
    page_sizes = (2, 2, 2) if exact_float else (1, 1, 2, 2)
    assert len(connection.cursors) == 1 + len(page_sizes)
    for page, size in zip(connection.cursors[1:], page_sizes):
        fetch_sql = f'FETCH FORWARD {size} FROM "{connection.portal}"'
        assert page.executions == [
            "/* analytics_toolkit query_label=transfer id=abc */\n" + fetch_sql
        ]
    assert all(cursor.closed for cursor in connection.cursors)


def test_labeled_fetch_failure_closes_page_and_fails_original_journal_submission(monkeypatch):
    connection = Connection(Decimal, ["1.23"])
    install_driver(monkeypatch, connection)
    events = []

    @contextmanager
    def submission(_query):
        try:
            yield
        except OSError as error:
            events.append(error)
            raise

    with observe_sql(SimpleNamespace(submission=submission)):
        stream = open_source_cursor(
            observed_connection(connection),
            "/* analytics_toolkit query_label=operation */ SELECT value",
            exact=False,
        )
        connection.failure = OSError("fetch failed")
        with pytest.raises(OSError, match="fetch failed") as caught:
            stream.fetchmany(2)
        stream.close()
    assert caught.value is connection.failure
    assert events == [connection.failure]
    assert all(cursor.closed for cursor in connection.cursors)
