"""Native driver fake that consumes insert generators in bounded blocks."""

from __future__ import annotations

from itertools import islice
from types import GeneratorType


class BlockDriver:
    def __init__(self, normalizations, expected_rows):
        self.normalizations = normalizations
        self.expected_rows = expected_rows
        self.calls = 0
        self.rows = 0
        self.client_settings = {}

    def execute(self, query, data):
        self.calls += 1
        assert isinstance(data, GeneratorType)
        assert self.normalizations[0] == self.expected_rows
        while block := list(islice(data, 1000)):
            assert self.normalizations[0] == self.expected_rows + self.rows + len(block)
            assert len(block) <= 1000
            self.rows += len(block)
        return self.rows

    def disconnect_connection(self):
        pass
