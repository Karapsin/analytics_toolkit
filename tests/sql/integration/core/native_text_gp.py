"""GP-native exact text agrees with the actual internal source-carrier codec."""

from __future__ import annotations

import os
import uuid

import pytest
from analytics_toolkit import sql
from analytics_toolkit.sql.backends.gp.native_text_encoding import (
    native_text_expression,
    validation_condition,
)
from analytics_toolkit.sql.connection.get_sql_connection import get_sql_connection
from analytics_toolkit.sql.core.exact_values import typed_text
from analytics_toolkit.sql.core.type_resolution import is_timestamp_type, timestamp_scale
from analytics_toolkit.sql.dml.transfer.io.source import iter_source_batches
from analytics_toolkit.sql.dml.transfer.schema import inspect_source_query_schema
from analytics_toolkit.sql.execution.retry_cleanup import connection_scope

from tests.sql.integration._support.backends import backend_enabled
from tests.sql.integration._support.identity import query_label

pytestmark = [pytest.mark.integration, pytest.mark.integration_core]


def _label(purpose: str) -> str:
    return query_label(
        os.environ.get("SQL_INTEGRATION_RUN_ID", uuid.uuid4().hex[:8]),
        os.environ.get("SQL_INTEGRATION_TEST_ID", "manual"),
        purpose,
    )


@pytest.mark.sql_scenario("native_text.gp.exact_source")
def test_native_gp_text_matches_real_source_codec():
    if not backend_enabled("gp"):
        pytest.skip("Greenplum requires x86_64")
    alias = "gp_source"
    fixtures = [
        ("BOOLEAN", "TRUE"),
        ("BOOLEAN", "FALSE"),
        ("BOOLEAN", "NULL::BOOLEAN"),
        ("DOUBLE PRECISION", "1.5::DOUBLE PRECISION"),
        ("DOUBLE PRECISION", "'-0'::DOUBLE PRECISION"),
        ("DOUBLE PRECISION", "'Infinity'::DOUBLE PRECISION"),
        ("DOUBLE PRECISION", "'-Infinity'::DOUBLE PRECISION"),
        ("DOUBLE PRECISION", "'NaN'::DOUBLE PRECISION"),
        ("DOUBLE PRECISION", "'4.9406564584124654e-324'::DOUBLE PRECISION"),
        ("REAL", "'0.1'::REAL"),
        ("NUMERIC(12,4)", "'-12.3400'::NUMERIC(12,4)"),
        ("JSON", "'{\"x\": [1, null]}'::JSON"),
        ("JSONB", "'{\"x\": [1, null]}'::JSONB"),
        ("TEXT", "E'quote\"\\\\\\nя'::TEXT"),
        ("CHARACTER(5)", "'a'::CHARACTER(5)"),
        ("NAME", "'native_identifier'::NAME"),
        ("OID", "'4294967295'::OID"),
        ("CIDR", "'192.0.2.0/24'::CIDR"),
        ("MACADDR", "'08:00:2b:01:02:03'::MACADDR"),
        ("INET", "'192.0.2.1'::INET"),
        ("INET", "'192.0.2.1/24'::INET"),
        ('"char"', '0::"char"'),
        ('"char"[]', 'ARRAY[0::"char", 65::"char", NULL]'),
        ("BYTEA", "decode('00ff010203', 'hex')"),
        ("INTEGER[]", "'{}'::INTEGER[]"),
        ("INTEGER[]", "'[-1:0][3:4]={{1,NULL},{-2,3}}'::INTEGER[]"),
        ("BOOLEAN[]", "'[0:2]={true,NULL,false}'::BOOLEAN[]"),
        ("NAME[]", "ARRAY['native_identifier'::NAME, NULL]"),
        ("OID[]", "ARRAY['4294967295'::OID, NULL]"),
        ("CIDR[]", "ARRAY['192.0.2.0/24'::CIDR, NULL]"),
        ("MACADDR[]", "'{{08:00:2b:01:02:03,NULL}}'::MACADDR[]"),
        ("INT2VECTOR[]", '\'{"1","-2",NULL}\'::INT2VECTOR[]'),
        ("OIDVECTOR[]", "'{\"4294967295\",NULL}'::OIDVECTOR[]"),
        ("CHARACTER(5)[]", "ARRAY['a'::CHARACTER(5), NULL]"),
        ("DOUBLE PRECISION[]", "ARRAY[1.5::DOUBLE PRECISION, 'NaN'::DOUBLE PRECISION, NULL]"),
        ("JSONB[]", "ARRAY['null'::JSONB, NULL, '{\"a\": 1}'::JSONB]"),
        (
            "NUMERIC[]",
            "ARRAY[0.0000001::NUMERIC, -0.00000000100::NUMERIC, "
            "0.0000000::NUMERIC, 0.0000010::NUMERIC, NULL]",
        ),
        ("TIMESTAMP(3)", "TIMESTAMP '2024-02-03 04:05:06.123'"),
        ("DATE", "DATE 'infinity'"),
        ("DATE", "DATE '-infinity'"),
        ("TIMESTAMP(0)", "TIMESTAMP 'infinity'"),
        ("TIMESTAMP(3)", "TIMESTAMP '-infinity'"),
        ("TIMESTAMP WITH TIME ZONE", "TIMESTAMPTZ 'infinity'"),
        ("TIMESTAMP WITH TIME ZONE", "TIMESTAMPTZ '-infinity'"),
        ("TIMESTAMP(6) WITH TIME ZONE", "TIMESTAMPTZ '2024-02-03 04:05:06.123456+03:00'"),
        ("TIMESTAMP[]", "ARRAY[TIMESTAMP '2024-02-03 04:05:06.123456', NULL]"),
        ("TIMESTAMP WITH TIME ZONE[]", "ARRAY[TIMESTAMPTZ '2024-02-03 04:05:06+03:00', NULL]"),
        ("DATE[]", "ARRAY[DATE '2024-02-03', NULL]"),
        ("DATE[]", "ARRAY[DATE 'infinity', DATE '-infinity', NULL]"),
        ("TIMESTAMP[]", "ARRAY[TIMESTAMP 'infinity', TIMESTAMP '-infinity', NULL]"),
        (
            "TIMESTAMP WITH TIME ZONE[]",
            "ARRAY[TIMESTAMPTZ 'infinity', TIMESTAMPTZ '-infinity', NULL]",
        ),
        ("TIME", "TIME '24:00:00'"),
        ("TIME WITH TIME ZONE", "TIMETZ '04:05:06.123456-03:00'"),
        ("TIME WITH TIME ZONE[]", "'{}'::TIMETZ[]"),
        (
            "TIME WITH TIME ZONE[]",
            "'[-2:-1]={04:05:06.123456-03:00,NULL}'::TIMETZ[]",
        ),
        ("INTERVAL", "INTERVAL '-13 mons 2 days -03:04:05.123456'"),
        ("INTERVAL", "INTERVAL '2147483647 hours 59 minutes 59.123456 seconds'"),
        ("INTERVAL", "INTERVAL '-2147483647 hours -59 minutes -59.123456 seconds'"),
        ("INTERVAL[]", "ARRAY[INTERVAL '-13 mons 2 days -03:04:05.123456', NULL]"),
    ]
    for index, (native, expression) in enumerate(fixtures):
        source_query = f"SELECT CAST(({expression}) AS {native}) AS payload"
        with connection_scope(get_sql_connection(alias)) as connection:
            source_schema = inspect_source_query_schema("gp", connection, source_query)
            assert len(source_schema) == 1
            actual_type = source_schema[0].native_type
            assert actual_type is not None
            ref = {"connection": connection, "exact_source_columns": source_schema}
            batches = list(
                iter_source_batches(
                    alias,
                    "gp",
                    ref,
                    source_query,
                    batch_size=1,
                    retry_cnt=1,
                    timeout_increment=0,
                    query_label=_label(f"native-gp-source-{index}"),
                )
            )
        assert len(batches) == 1
        assert len(batches[0].rows) == 1
        value = batches[0].rows[0][0]
        expected = typed_text(
            value,
            source_backend="gp",
            source_type=actual_type,
            fractional_scale=timestamp_scale(actual_type)
            if is_timestamp_type(actual_type)
            else None,
        )
        encoded = native_text_expression("payload", actual_type)
        assert encoded is not None
        actual = sql.read(
            alias,
            f"SELECT {encoded} FROM ({source_query}) AS exact_text_source",
            output_type="scalar",
            retry_cnt=1,
            query_label=_label(f"native-gp-text-{index}"),
        )
        assert actual == expected, native
        condition = validation_condition("payload", actual_type)
        if condition is not None and native != "BYTEA":
            assert sql.read(
                alias,
                f"SELECT {condition} FROM ({source_query}) AS exact_text_source",
                output_type="scalar",
                retry_cnt=1,
                query_label=_label(f"native-gp-validation-{index}"),
            ), native

    cases = (
        ("MACADDR[]", "'[1:1][3:4]={{08:00:2b:01:02:03,NULL}}'::MACADDR[]"),
        ("TIME WITH TIME ZONE[]", "'[3:3][-2:-1]={{04:05:06.123456-03:00,NULL}}'::TIMETZ[]"),
    )
    for index, (native, expression) in enumerate(cases):
        condition = validation_condition("payload", native)
        assert condition is not None
        accepted = sql.read(
            alias,
            f"SELECT {condition} FROM (SELECT {expression} AS payload) AS invalid_array",
            output_type="scalar",
            retry_cnt=1,
            query_label=_label(f"native-gp-array-driver-rejection-{index}"),
        )
        assert accepted is not None
        assert not accepted
