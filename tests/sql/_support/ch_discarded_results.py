"""Lazy ClickHouse command transport whose discarded SELECTs cannot use command()."""

from __future__ import annotations

from contextlib import contextmanager

from analytics_toolkit.sql.backends.models import ReadColumnResult


class CommandStreamClient:
    def __init__(self, acknowledgement=None, *, rows=3):
        self.acknowledgement = {} if acknowledgement is None else acknowledgement
        self.rows = rows
        self.events = []
        self.page_sizes = []
        self.closed_streams = 0
        self.close_calls = 0

    def command(self, statement):
        if statement.lstrip().casefold().startswith("select"):
            message = "Discarded SELECT used eager command transport."
            raise AssertionError(message)
        self.events.append(("command", statement))
        return self.acknowledgement

    @contextmanager
    def query_column_stream(self, statement):
        self.events.append(("stream", statement))

        def batches():
            yield ReadColumnResult(("id",), ([],), 0)
            for start in range(0, self.rows, 10_000):
                size = min(10_000, self.rows - start)
                self.page_sizes.append(size)
                yield ReadColumnResult(("id",), (list(range(start, start + size)),), size)

        try:
            yield batches()
        finally:
            self.closed_streams += 1

    def close(self):
        self.close_calls += 1
