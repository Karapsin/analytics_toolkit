"""Namespace discovery and physical codecs require complete native identities."""

import json
import struct
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from analytics_toolkit.sql.backends import nested_types, query_namespace
from analytics_toolkit.sql.backends.ch import coordinator_database, outage_ddl
from analytics_toolkit.sql.backends.ch.dialect import ClickHouseDialect
from analytics_toolkit.sql.backends.gp import temporal_values
from analytics_toolkit.sql.backends.gp.source_arrays import array_transport
from analytics_toolkit.sql.backends.native_scalars import ExactArray, ExactInterval
from analytics_toolkit.sql.connection.errors import (
    ClickHouseClusterTopologyError,
    InvalidSqlInputError,
)
from analytics_toolkit.sql.core.exact_values import ExactClock, encode_value
from analytics_toolkit.sql.core.identifiers import TableIdentifier
from analytics_toolkit.sql.core.replay_spool import ReplaySpool
from sqlglot import parse_one


@pytest.mark.parametrize(
    ("backend", "rows"),
    [
        ("trino", []),
        ("trino", [("catalog",)]),
        ("gp", [(None,)]),
        ("gp", [("schema",), ("other",)]),
    ],
)
def test_scripted_target_namespace_requires_one_complete_native_row(backend, rows):
    cursor = SimpleNamespace(execute=Mock(), fetchall=lambda: rows, close=Mock())
    with pytest.raises(InvalidSqlInputError, match="native namespace"):
        query_namespace.bind_query_target_namespace(
            backend, SimpleNamespace(cursor=lambda: cursor), "events"
        )
    cursor.close.assert_called_once()


def test_scripted_namespace_keeps_quoted_parts_and_uses_coordinator_database(monkeypatch):
    monkeypatch.setattr(
        coordinator_database, "resolve_current_database", lambda _connection: "actual.db"
    )
    result = query_namespace.bind_query_target_namespace("ch", object(), '"events.name"')
    assert TableIdentifier.parse(result, "ch").parts == ("actual.db", "events.name")
    assert (
        query_namespace.bind_query_target_namespace("trino", object(), "iceberg.db.events")
        == "iceberg.db.events"
    )


@pytest.mark.parametrize("identity", ["invalid", "00000000-0000-0000-0000-000000000000"])
def test_healthy_create_requires_a_nonzero_submitted_generation(identity):
    create = parse_one(
        f"CREATE TABLE db.t UUID '{identity}' (id UInt8) ENGINE = Memory", read=ClickHouseDialect
    )
    with pytest.raises(ClickHouseClusterTopologyError, match=r"valid submitted|nonzero submitted"):
        outage_ddl._generation(create)


def test_retained_healthy_create_schema_cannot_be_an_unrelated_statement():
    create = parse_one("CREATE TABLE db.t (id UInt8) ENGINE = Memory", read=ClickHouseDialect)
    with pytest.raises(ClickHouseClusterTopologyError, match="not a CREATE statement"):
        outage_ddl._canonical_healthy_create(
            create, [], "db.t", retained=(True, "SELECT 1"), atomic=True
        )


def test_exact_array_conversion_retains_gp_bounds_and_rejects_rebasing():
    value = ExactArray(("1", "2"), (2,), (-1,))
    converted = nested_types.convert_nested(value, "INTEGER[]", "gp")
    assert converted == ExactArray((1, 2), (2,), (-1,))
    for native in ("Array(Int32)", "Int32"):
        with pytest.raises(ValueError, match="bounds cannot be preserved"):
            nested_types.convert_nested(value, native, "ch")
    assert nested_types.convert_nested(ExactArray((1, 2), (2,), (1,)), "Array(Int32)", "ch") == [
        1,
        2,
    ]


def test_gp_temporal_array_transport_preserves_clock_precision_and_rank_limits():
    assert (
        array_transport(ExactArray((ExactClock(1, 6),), (1,), (1,))) == '[1:1]={"00:00:00.000001"}'
    )
    with pytest.raises(ValueError, match="exact native source array"):
        array_transport(ExactArray((1,), (1,) * 7, (1,) * 7))
    value = ExactArray((ExactClock(1, 6),), (1,), (-2,))
    assert temporal_values.freeze_clock_interval_value(value, "TIME(6)[]").lower_bounds == (-2,)


def test_gp_interval_type_precision_and_month_bounds_are_checked_before_assignment():
    with pytest.raises(ValueError, match="Invalid parameters for a recognized Greenplum"):
        temporal_values.is_gp_clock_interval_type("INTERVAL DAY(3)")
    with pytest.raises(ValueError, match="months exceed"):
        temporal_values._interval_parts(ExactInterval(2**31, 0, 0))
    with pytest.raises(ValueError, match="months exceed"):
        temporal_values._interval_months(
            temporal_values.IntervalTransport("2147483648 mons 0 days 0.000000 seconds")
        )


@pytest.mark.parametrize("fault", ["header", "payload", "shape"])
def test_replay_reader_rejects_corrupt_frames_even_without_trusting_the_count(fault):
    spool = ReplaySpool(["id"])
    try:
        spool._file.flush()
        if fault == "header":
            frame = b"\0"
        elif fault == "payload":
            frame = struct.pack(">Q", 100) + b"{}"
        else:
            payload = json.dumps(encode_value([1])).encode()
            frame = struct.pack(">Q", len(payload)) + payload
        spool.path.write_bytes(b"ATK-ROWS\x01\n" + frame)
        with pytest.raises(ValueError, match=r"Truncated replay|Invalid replay row shape"):
            list(spool._read_rows())
        if fault == "header":
            with pytest.raises(ValueError, match="Truncated replay frame length"):
                spool._verify_digest_before_replay()
    finally:
        spool.close()
