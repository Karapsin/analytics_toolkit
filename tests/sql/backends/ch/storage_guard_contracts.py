"""Reject ambiguous physical storage inputs before a ClickHouse mutation."""

from types import SimpleNamespace

import pytest
from analytics_toolkit.sql.backends.ch import client_validation
from analytics_toolkit.sql.backends.ch import replication_isolation as isolation
from analytics_toolkit.sql.backends.ch import string_values as strings
from analytics_toolkit.sql.backends.ch import upsert_partitions as partitions
from analytics_toolkit.sql.backends.ch.dialect import ClickHouseDialect
from analytics_toolkit.sql.connection.errors import InvalidSqlInputError
from sqlglot import parse_one


@pytest.mark.parametrize(
    ("native", "value", "expected"),
    [
        ("Array(String)", ["a", "b"], ["a", "b"]),
        ("Tuple(String, UInt8)", ("a", 3), ["a"]),
        ("Map(String, Array(String))", {"a": ["b"]}, ["a", "b"]),
        ("Nullable(Array(String))", None, []),
        ("UInt8", 3, []),
    ],
)
def test_nested_string_values_preserve_only_string_leaves(native, value, expected):
    assert list(strings.iter_string_values(value, native)) == expected
    if native == "UInt8":
        assert strings.map_string_values(value, native, str.encode) == 3


@pytest.mark.parametrize("value", [12, "\ud800", "é"])
def test_string_key_rejects_values_without_exact_ascii_identity(value):
    with pytest.raises(strings.ClickHouseStringValueError, match="identity"):
        strings.string_key_bytes(value, "ascii")


def test_fixed_string_width_is_a_byte_limit():
    assert strings.string_key_bytes("é", "utf-8", width=3) == b"\xc3\xa9\0"
    with pytest.raises(strings.ClickHouseStringValueError, match="byte length"):
        strings.string_key_bytes("é", "utf-8", width=1)


def test_native_string_keys_require_selected_encoder_context(monkeypatch):
    monkeypatch.setattr(client_validation, "client_write_driver", lambda _connection: "native")
    monkeypatch.setattr(client_validation, "_native_base_settings", lambda _connection: None)
    monkeypatch.setattr(client_validation, "_active_native_context", lambda _connection: None)
    with pytest.raises(strings.ClickHouseStringValueError, match="encoder context"):
        strings.writer_string_encoding(object())
    context = SimpleNamespace(client_settings={"strings_encoding": "latin-1"})
    monkeypatch.setattr(client_validation, "_active_native_context", lambda _connection: context)
    assert strings.writer_string_encoding(object()) == "latin-1"
    for encoding in ("not-an-encoding", None):
        context.client_settings = {"strings_encoding": encoding}
        assert strings.requires_string_value_encoding(object(), context)


@pytest.mark.parametrize(
    "rows", [[(1,)], [(1, None)], [("bad", "/path")], [(1, "/a"), (1, "/b")], []]
)
def test_storage_metadata_requires_exactly_one_value_per_expected_host(rows):
    with pytest.raises(InvalidSqlInputError, match="complete replication"):
        isolation._complete_values(rows, None)


@pytest.mark.parametrize(
    "rows",
    [
        [(1,)],
        [(1, "shard", None)],
        [("bad", "shard", "1")],
        [(2, "shard", "1")],
        [(1, "", "1")],
        [(1, "shard", "1"), (1, "shard", "2")],
    ],
)
def test_replacement_macro_metadata_rejects_ambiguous_hosts_or_names(monkeypatch, rows):
    monkeypatch.setattr(isolation, "read_rows", lambda *_args, **_kwargs: rows)
    with pytest.raises(InvalidSqlInputError, match="path macros"):
        isolation._macro_values(object(), None)


@pytest.mark.parametrize(
    "path", ["relative", "/", "other:relative", "/a//b", "/a/../b", "/a/./b", "/a\0b"]
)
def test_replication_path_must_be_absolute_and_canonical(path):
    with pytest.raises(InvalidSqlInputError, match="canonical"):
        isolation._keeper_path(path)
    assert isolation._keeper_path("other:/a/b") == "/a/b"


@pytest.mark.parametrize("uuid", ["invalid", "00000000-0000-0000-0000-000000000000"])
def test_replacement_uuid_must_identify_a_nonzero_generation(uuid):
    create = parse_one(
        f"CREATE TABLE db.t UUID '{uuid}' (id UInt8) ENGINE = MergeTree ORDER BY id",
        read=ClickHouseDialect,
    )
    with pytest.raises(InvalidSqlInputError, match=r"UUID|generation"):
        isolation._uuid(create)


@pytest.mark.parametrize(
    "ddl",
    [
        "CREATE TABLE db.t (id UInt8)",
        "CREATE TABLE db.t (id UInt8) ENGINE = ReplicatedMergeTree('/path', replica) ORDER BY id",
    ],
)
def test_replication_engine_requires_complete_static_path_arguments(ddl):
    with pytest.raises(InvalidSqlInputError, match=r"engine metadata|complete static"):
        isolation._path_templates(object(), None, parse_one(ddl, read=ClickHouseDialect))


def test_mixed_replicated_and_local_source_engines_cannot_certify_isolation(monkeypatch):
    scope = SimpleNamespace(cluster="core", identities={1: "a", 2: "b"})
    monkeypatch.setattr(
        isolation,
        "read_rows",
        lambda *_args, **_kwargs: [(1, "ReplicatedMergeTree"), (2, "MergeTree")],
    )
    with pytest.raises(InvalidSqlInputError, match="engines differ"):
        isolation._actual_source_paths(object(), "db.t", scope)


@pytest.mark.parametrize(
    "native",
    [
        None,
        "",
        "UInt8); SELECT 1; SELECT CAST(NULL AS UInt8",
        "UInt8) FROM system.one --",
        "UInt8) + CAST(NULL AS UInt8",
    ],
)
def test_partition_native_types_cannot_change_the_cast_statement(native):
    with pytest.raises(InvalidSqlInputError, match=r"partition input|native target"):
        partitions._native_type(native)


@pytest.mark.parametrize(
    ("partition", "schema"),
    [
        ("", {"id": "UInt8"}),
        ("PARTITION BY id", {}),
        ("PARTITION BY id", {"": "UInt8"}),
        ("PARTITION BY missing", {"id": "UInt8"}),
        ("PARTITION BY t.id", {"id": "UInt8"}),
        ("PARTITION BY (SELECT 1)", {"id": "UInt8"}),
    ],
)
def test_unresolved_partition_inputs_fail_before_incoming_rows_are_evaluated(partition, schema):
    ddl = f"CREATE TABLE db.t (id UInt8) ENGINE = MergeTree {partition} ORDER BY id"
    with pytest.raises(InvalidSqlInputError, match=r"(?i)partition|writable"):
        partitions.build_partition_selector(ddl, "db.t", schema)
