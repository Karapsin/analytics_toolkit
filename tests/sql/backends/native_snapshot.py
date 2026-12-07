"""Frozen checkpoint receipts detect value changes with identical row counts."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from analytics_toolkit.sql.backends import get_backend_adapter
from analytics_toolkit.sql.backends.native_copy_snapshot import capture_native_snapshot
from analytics_toolkit.sql.connection.errors import InvalidSqlInputError
from sqlglot import exp, parse_one


class _Connection:
    def __init__(self, rows):
        self.row = rows
        self.queries = []
        self.closed_cursors = 0

    def query(self, statement, **_kwargs):
        self.queries.append(statement)
        return SimpleNamespace(result_rows=[self.row] if self.row is not None else [])

    def cursor(self):
        return SimpleNamespace(
            execute=self.queries.append, fetchone=lambda: self.row, close=self._close_cursor
        )

    def _close_cursor(self):
        self.closed_cursors += 1


@pytest.mark.parametrize(
    ("backend", "first", "changed", "encoding"),
    [
        ("gp", ("3", "-41", "21"), ("3", "-41", "22"), "pg_catalog.record_send(ROW("),
        ("ch", (b"3", b"41", b"21"), (b"3", b"41", b"22"), "sipHash64(tuple("),
        ("trino", ("3", "0100000000000000"), ("3", "0200000000000000"), "checksum(ROW("),
    ],
)
def test_detects_changed_values_with_equal_counts_using_only_aggregate_evidence(
    backend, first, changed, encoding
):
    adapter = get_backend_adapter(backend)
    connection = _Connection(first)
    table = "warehouse.atk_owned_stage"
    names = ("event", "other field")

    frozen = capture_native_snapshot(adapter, connection, table, names, "certify-source")
    connection.row = changed
    observed = capture_native_snapshot(adapter, connection, table, names, "certify-source")

    assert frozen.count == observed.count == 3
    assert observed != frozen
    assert len(connection.queries) == 2
    assert connection.queries[0] == connection.queries[1]
    assert encoding in connection.queries[0]
    dialect = {"gp": "postgres", "ch": "clickhouse", "trino": "trino"}[backend]
    parsed = parse_one(connection.queries[0], read=dialect)
    projected = {column.name for column in parsed.find_all(exp.Column)}
    assert set(names) <= projected
    assert "certify-source" in connection.queries[0]
    assert connection.closed_cursors == (0 if backend == "ch" else 2)


@pytest.mark.parametrize(
    ("backend", "row"),
    [("ch", None), ("gp", ("0", "0")), ("trino", ("1", "")), ("ch", ("2", b"\xff", "3"))],
)
def test_incomplete_or_malformed_checkpoint_evidence_fails_closed(backend, row):
    with pytest.raises(InvalidSqlInputError, match="verify the content"):
        capture_native_snapshot(get_backend_adapter(backend), _Connection(row), "db.stage", ["id"])


def test_snapshot_does_not_use_a_custom_greenplum_control_decoder():
    connection = _Connection(("1", "30", "40"))
    connection.string_types = {25: lambda *_args: "0"}
    with pytest.raises(InvalidSqlInputError, match="custom Greenplum TEXT decoder"):
        capture_native_snapshot(get_backend_adapter("gp"), connection, "db.stage", ["id"])
    assert connection.queries == []
    assert connection.closed_cursors == 1


def test_trino_empty_snapshot_has_defined_empty_checksum():
    captured = capture_native_snapshot(
        get_backend_adapter("trino"), _Connection(("0", "")), "db.stage", ["id"]
    )
    assert captured.count == 0
    assert captured.fingerprint == ("",)
