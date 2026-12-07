"""Persist high-precision source snapshots before existing native conversions."""

from __future__ import annotations

import os
import uuid
from contextlib import closing
from typing import TYPE_CHECKING

import pytest
from analytics_toolkit.sql.backends.native_copy_precision import native_copy_expression
from analytics_toolkit.sql.backends.native_text_context import resolved_native_text_context
from analytics_toolkit.sql.backends.native_text_projection import (
    preproject_native_text,
    restore_native_wire_query,
)
from analytics_toolkit.sql.backends.registry import get_backend
from analytics_toolkit.sql.backends.type_resolution import ResolvedColumn
from analytics_toolkit.sql.connection.get_sql_connection import get_sql_connection
from analytics_toolkit.sql.core.exact_values import encode_value, typed_text

from tests.sql.integration._support.backends import integration_table
from tests.sql.integration._support.identity import query_label

if TYPE_CHECKING:
    from tests.sql.integration._support.resources import ResourceRegistry

pytestmark = [pytest.mark.integration, pytest.mark.integration_core]

_SOURCE_TYPES = {
    "as_text": "TIMESTAMP(12)",
    "stamp": "TIMESTAMP(12)",
    "stamps": "ARRAY(TIMESTAMP(12))",
    "stamp_map": "MAP(VARCHAR,TIMESTAMP(12))",
    "bundle": "ROW(stamp TIMESTAMP(12),raw VARBINARY,document JSON)",
    "zoned": "TIMESTAMP(12) WITH TIME ZONE",
}
_TARGET_TYPES = {
    "as_text": "VARCHAR",
    "stamp": "TIMESTAMP(6)",
    "stamps": "ARRAY(TIMESTAMP(6))",
    "stamp_map": "MAP(VARCHAR,TIMESTAMP(6))",
    "bundle": "ROW(stamp TIMESTAMP(6),raw VARBINARY,document VARCHAR)",
    "zoned": "TIMESTAMP(6) WITH TIME ZONE",
}
_SOURCE = """
SELECT TIMESTAMP '1969-12-31 23:59:59.999999999999' AS as_text,
       TIMESTAMP '2001-02-03 04:05:06.999999999999' AS stamp,
       ARRAY[TIMESTAMP '1969-12-31 23:59:59.999999999999', NULL] AS stamps,
       MAP(ARRAY['first','second'],
           ARRAY[TIMESTAMP '2001-02-03 04:05:06.999999999999', NULL]) AS stamp_map,
       CAST(ROW(TIMESTAMP '2001-02-03 04:05:06.999999999999',from_hex('00ff'),JSON '{"a":[1,null]}')
            AS ROW(stamp TIMESTAMP(12),raw VARBINARY,document JSON)) AS bundle,
       TIMESTAMP '2001-02-03 04:05:06.999999999999 America/New_York' AS zoned
""".strip()


def _restored_value(value, source_type, logical_type):
    if logical_type == source_type:
        return value
    converted = ResolvedColumn(
        target_type=logical_type,
        target_backend="trino",
        source_type=source_type,
        source_backend="trino",
    ).convert(value)
    if logical_type == _TARGET_TYPES["bundle"]:
        # The JSON string subclass belongs to reads of a JSON column. Both
        # stored and replayed VARCHAR fields return an ordinary string.
        stamp, raw, document = converted
        return stamp, raw, str(document)
    return converted


def _checkpoint_context(plan):
    return resolved_native_text_context(
        {"native_preencoded_text": plan.encoded_columns, "native_decoded_replay": True}
    )


@pytest.mark.sql_scenario("audit.create.trino_native_text_checkpoint")
def test_trino_persisted_varchar_checkpoint_preserves_picoseconds_and_nested_conversion(
    resource_registry: ResourceRegistry,
) -> None:
    alias = "trino_target_values"
    adapter = get_backend("trino")
    raw = resource_registry.table(alias, integration_table("trino", "native_text_raw_checkpoint"))
    target = resource_registry.table(
        alias, integration_table("trino", "native_text_typed_checkpoint")
    )
    rejected = resource_registry.table(
        alias, integration_table("trino", "native_text_invalid_checkpoint")
    )
    run_id = os.environ.get("SQL_INTEGRATION_RUN_ID", uuid.uuid4().hex[:8])
    test_id = os.environ.get("SQL_INTEGRATION_TEST_ID", "manual")
    plan = preproject_native_text(adapter, _SOURCE, _SOURCE_TYPES, _TARGET_TYPES)
    logical_sources = {**_SOURCE_TYPES, **plan.converted_types}
    assert plan.encoded_columns == ("as_text",)
    assert set(plan.wire_columns) == set(_SOURCE_TYPES) - {"as_text"}
    with closing(get_sql_connection(alias)) as connection:

        def execute(query, purpose):
            label = query_label(run_id, test_id, purpose)
            with closing(connection.cursor()) as cursor:
                cursor.execute(f"/* {label} */ {query}")
                return cursor.fetchall()

        original = execute(_SOURCE, "native-checkpoint-original")[0]
        execute(
            f"CREATE TABLE {raw} WITH (format='PARQUET') AS {plan.query}",
            "native-checkpoint-create",
        )
        metadata = execute(f"DESCRIBE {raw}", "native-checkpoint-describe")
        actual_types = {row[0]: row[1].upper() for row in metadata}
        assert all(actual_types[name] == "VARCHAR" for name in _SOURCE_TYPES)
        assert all(actual_types[name] == "BOOLEAN" for name in plan.validity_columns.values())
        if plan.validity_columns:
            flags = ", ".join(
                adapter.quote_identifier(name) for name in plan.validity_columns.values()
            )
            assert all(execute(f"SELECT {flags} FROM {raw}", "native-checkpoint-flags")[0])

        restored_query = restore_native_wire_query(
            adapter, f"SELECT * FROM {raw}", logical_sources, plan.wire_columns
        )
        restored = execute(restored_query, "native-checkpoint-restore")[0]
        for index, name in enumerate(_SOURCE_TYPES):
            if name in plan.wire_columns:
                expected_restored = _restored_value(
                    original[index], _SOURCE_TYPES[name], logical_sources[name]
                )
                assert encode_value(restored[index]) == encode_value(expected_restored), name

        definitions = ", ".join(
            f"{adapter.quote_identifier(name)} {native}" for name, native in _TARGET_TYPES.items()
        )
        execute(
            f"CREATE TABLE {target} ({definitions}) WITH (format='PARQUET')",
            "native-checkpoint-target",
        )
        context = _checkpoint_context(plan)
        selected = ", ".join(
            native_copy_expression(adapter, name, logical_sources[name], native, context=context)
            + " AS "
            + adapter.quote_identifier(name)
            for name, native in _TARGET_TYPES.items()
        )
        converted = f"SELECT {selected} FROM ({restored_query}) AS restored"
        execute(
            adapter._build_typed_insert_select_sql(
                target, f"FROM ({converted}) AS converted", _TARGET_TYPES
            ),
            "native-checkpoint-populate",
        )
        assert (
            execute(f"SELECT timezone(zoned) FROM {target}", "native-checkpoint-zone")[0][0]
            == "UTC"
        )
        actual = execute(f"SELECT * FROM {target}", "native-checkpoint-result")[0]
        for index, (name, native) in enumerate(_TARGET_TYPES.items()):
            expected = _restored_value(original[index], _SOURCE_TYPES[name], native)
            if name == "zoned":
                assert typed_text(actual[index], fractional_scale=6) == typed_text(
                    expected, fractional_scale=6
                )
            else:
                assert encode_value(actual[index]) == encode_value(expected), name

        invalid = preproject_native_text(
            adapter,
            "SELECT TIMESTAMP '2024-11-03 01:30:00 America/New_York' AS stamp",
            {"stamp": "TIMESTAMP(0) WITH TIME ZONE"},
            {"stamp": "TIMESTAMP(6) WITH TIME ZONE"},
        )
        execute(
            f"CREATE TABLE {rejected} WITH (format='PARQUET') AS {invalid.query}",
            "native-checkpoint-rejected",
        )
        flag = adapter.quote_identifier(invalid.validity_columns["stamp"])
        row = execute(
            f"SELECT stamp,{flag} FROM {rejected}", "native-checkpoint-retained-rejection"
        )[0]
        assert row[0] is None
        assert row[1] is False
