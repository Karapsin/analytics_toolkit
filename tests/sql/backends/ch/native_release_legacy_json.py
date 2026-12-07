"""Release regressions reject incomplete legacy Object metadata before writes."""

from __future__ import annotations

import pytest
from analytics_toolkit.sql.backends.ch.native_legacy_json import (
    legacy_object_fields,
    legacy_tuple_node,
)
from analytics_toolkit.sql.backends.ch.native_text_encoding import _Encoder
from analytics_toolkit.sql.connection.errors import InvalidSqlInputError

from tests.sql.backends.ch.native_json_metadata import Connection


@pytest.mark.parametrize(
    ("rows", "message"),
    [
        ([], "one inferred Tuple schema"),
        ([("other_column", "Tuple(id UInt8)")], "one inferred Tuple schema"),
        ([("native_legacy_object", "UInt8")], "did not expose its inferred Tuple"),
    ],
)
def test_legacy_object_metadata_must_describe_exactly_one_tuple(rows, message):
    connection = Connection(rows)
    with pytest.raises(InvalidSqlInputError, match=message):
        legacy_object_fields(connection, "owned_stage", "payload", driver="http", query_label=None)
    assert len(connection.queries) == 1
    assert "DESCRIBE TABLE" in connection.queries[0]


def test_empty_legacy_object_tuple_has_no_invented_fields():
    connection = Connection([("native_legacy_object", "Tuple()")])
    assert (
        legacy_object_fields(connection, "owned_stage", "payload", driver="http", query_label=None)
        == {}
    )


def test_uncertified_legacy_datetime_cannot_produce_tagged_tuple():
    assert (
        legacy_tuple_node(
            "payload", {"created_at": "DateTime64(6)"}, _Encoder({"driver": "native"}), 0
        )
        is None
    )
