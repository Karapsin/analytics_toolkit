"""Minimal named-portal protocol fake with metadata withheld until FETCH."""

from __future__ import annotations


class Cursor:
    def __init__(self, connection, name):
        self.connection = connection
        self.name = name
        self.description = None
        self.closed = False
        self.executions = []
        self.fetches = []
        self.rows = [] if name is None else [(1,), (2,)]

    def execute(self, query):
        assert not self.executions or self.name is None, "named cursor executed twice"
        self.executions.append(query)
        if self.name is None:
            self.description = [("id", 23)]

    def fetchmany(self, size):
        self.fetches.append(size)
        self.description = [("id", 23)]
        if self.name is not None and size == 0:
            # Greenplum 6 reports no rows and drains the named portal.
            self.rows.clear()
            return []
        result, self.rows = self.rows[:size], self.rows[size:]
        return result

    def close(self):
        self.closed = True


class Connection:
    def __init__(self, autocommit=False):
        self.autocommit = autocommit
        self.cursors = []
        self.rollbacks = 0
        self.commits = 0

    def cursor(self, name=None, withhold=False):
        assert not (name and self.autocommit and not withhold), (
            "psycopg rejects WITHOUT HOLD in autocommit"
        )
        cursor = Cursor(self, name)
        cursor.withhold = withhold
        self.cursors.append(cursor)
        return cursor

    def rollback(self):
        self.rollbacks += 1

    def commit(self):
        self.commits += 1
