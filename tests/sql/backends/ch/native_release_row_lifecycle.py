"""Release regressions for lazy row validation and generation-bound cleanup."""

from __future__ import annotations

from types import SimpleNamespace
from uuid import UUID

import pytest
from analytics_toolkit.sql.backends.ch import insert
from analytics_toolkit.sql.backends.ch import replacement_cutover as cutover
from analytics_toolkit.sql.backends.ch.drop_layout import VerifiedDropResource
from analytics_toolkit.sql.backends.ch.native_insert_rows import PreparedNativeRows, driver_rows
from analytics_toolkit.sql.backends.ch.row_replay import validated_sequence
from analytics_toolkit.sql.connection.errors import InvalidSqlInputError
from analytics_toolkit.sql.core.exact_values import OrderedMap, OrderedMapPairs


@pytest.mark.parametrize("count", [0, 2])
def test_native_prepared_rows_validate_once_without_consuming_replay(count):
    passes = []

    def factory():
        passes.append([])
        for index in range(count):
            passes[-1].append(index)
            yield (index,)

    prepared = PreparedNativeRows(factory, ["id"], {"id": "Int64"})
    assert passes == [list(range(count))]
    assert list(prepared) == list(prepared) == [(index,) for index in range(count)]
    assert passes == [list(range(count))] * 3


def test_repeatable_typed_driver_input_validates_then_normalizes_each_row_lazily(monkeypatch):
    calls = []
    original = insert.normalize_typed_row

    def normalize(columns, row, types):
        calls.append(row)
        return original(columns, row, types)

    monkeypatch.setattr(insert, "normalize_typed_row", normalize)
    rows = [(1,), (2,)]
    result = driver_rows(SimpleNamespace(client_settings={}), rows, ["id"], ["Int64"], None)
    assert calls == rows
    assert list(result) == rows
    assert calls == rows * 2


def test_reversed_row_view_preserves_custom_conversion_and_lazy_stable_rows():
    calls = []

    class Stateful:
        def __str__(self):
            calls.append("custom")
            assert calls.count("custom") == 1
            return "frozen"

    rows = [(1,), (Stateful(),), (OrderedMapPairs(((1, 2),)),)]

    def normalize(row):
        if isinstance(row[0], Stateful):
            return (str(row[0]),)
        calls.append("stable")
        return row

    prepared = validated_sequence(rows, normalize)
    assert list(prepared[::-1]) == [rows[2], ("frozen",), rows[0]]
    assert list(prepared[::-1]) == [rows[2], ("frozen",), rows[0]]
    assert calls.count("custom") == 1
    assert calls.count("stable") == 6


def test_cleanup_cannot_adopt_a_missing_or_unacknowledged_generation():
    resource = VerifiedDropResource(
        "db.source",
        "staged",
        "CREATE TABLE db.source (id UInt8) ENGINE=Memory",
        None,
        None,
        ("server", 9000),
        ((1, UUID(int=1)),),
    )
    owner = cutover.CutoverResources(object(), (), (resource,), ())
    assert cutover._cluster(owner.connection, None) is None
    with pytest.raises(InvalidSqlInputError, match="No verified replacement artifact"):
        owner.prepare_cleanup("RENAME TABLE db.missing TO db.cleanup")
    with pytest.raises(InvalidSqlInputError, match="No verified replacement artifact"):
        owner.prepare_cleanup("EXCHANGE TABLES db.source AND db.cleanup")
    cleanup = owner.prepare_cleanup("RENAME TABLE db.source TO db.cleanup")
    with pytest.raises(InvalidSqlInputError, match="no verified destination"):
        cleanup.cleanup_resource("RENAME TABLE db.source TO db.cleanup")
    assert cleanup.expected[("db", "source", None)] is resource


@pytest.mark.parametrize(("columns", "types"), [(["other"], ["Int64"]), (["id"], ["String"])])
def test_prepared_rows_reject_changed_writer_schema_before_access(columns, types):
    def forbidden():
        pytest.fail("A mismatched prepared input must not be read")
        yield

    prepared = PreparedNativeRows(forbidden, ["id"], {"id": "Int64"}, validate=False)
    with pytest.raises(ValueError, match="do not match the actual writer schema"):
        driver_rows(SimpleNamespace(client_settings={}), prepared, columns, types, None)


def test_ordered_map_carrier_replays_without_retaining_normalized_rows():
    original = [(OrderedMap(((1, 2), (1, 3))),)]
    calls = []

    def normalize(row):
        calls.append(row)
        return row

    prepared = validated_sequence(original, normalize)
    assert list(prepared) == original
    assert list(prepared) == original
    assert len(calls) == 3
