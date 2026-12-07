"""Engine-level exact tagged text compared with the real Trino source decoder."""

from __future__ import annotations

import os
import uuid
from contextlib import closing

import pytest
from analytics_toolkit.sql.backends.trino.native_text_encoding import (
    native_text_expression,
    validation_condition,
)
from analytics_toolkit.sql.backends.type_resolution import ResolvedColumn
from analytics_toolkit.sql.connection.get_sql_connection import get_sql_connection

from tests.sql.integration._support.identity import query_label

pytestmark = [pytest.mark.integration, pytest.mark.integration_core]


_CASES = [
    ("BOOLEAN", "true"),
    ("BOOLEAN", "false"),
    ("BOOLEAN", "CAST(NULL AS BOOLEAN)"),
    ("DOUBLE", "CAST(1.5 AS DOUBLE)"),
    ("REAL", "CAST(1.2 AS REAL)"),
    ("DOUBLE", "CAST('-0.0' AS DOUBLE)"),
    ("DOUBLE", "infinity()"),
    ("DOUBLE", "-infinity()"),
    ("DOUBLE", "nan()"),
    ("DOUBLE", "from_ieee754_64(from_hex('0000000000000001'))"),
    ("ARRAY(BIGINT)", "CAST(ARRAY[] AS ARRAY(BIGINT))"),
    ("UNKNOWN", "NULL"),
    ("ARRAY(UNKNOWN)", "ARRAY[]"),
    ("ARRAY(UNKNOWN)", "ARRAY[NULL]"),
    ("ARRAY(BOOLEAN)", "ARRAY[true, false, NULL]"),
    (
        "ARRAY(DOUBLE)",
        "ARRAY[CAST(1.5 AS DOUBLE), nan(), infinity(), CAST('-0.0' AS DOUBLE), NULL]",
    ),
    ("ARRAY(VARCHAR)", "ARRAY['雪', concat(chr(0), chr(31), chr(10), chr(92), chr(34)), NULL]"),
    ("ARRAY(ARRAY(BIGINT))", "ARRAY[ARRAY[BIGINT '1', NULL], CAST(ARRAY[] AS ARRAY(BIGINT))]"),
    (
        "MAP(BIGINT,ARRAY(VARCHAR))",
        "MAP(ARRAY[BIGINT '2', BIGINT '1'], ARRAY[ARRAY['first', NULL], ARRAY['雪']])",
    ),
    ("ROW(x BIGINT,y BOOLEAN)", "CAST(ROW(BIGINT '1', true) AS ROW(x BIGINT,y BOOLEAN))"),
    ("ARRAY(VARBINARY)", "ARRAY[from_hex('00ff01'), NULL]"),
    ("ARRAY(JSON)", "ARRAY[JSON 'null', JSON '{\"a\":1}', CAST(NULL AS JSON)]"),
    ("CHAR(5)", "CAST('a' AS CHAR(5))"),
    ("ARRAY(CHAR(4))", "ARRAY[CAST('雪' AS CHAR(4)), CAST('xy' AS CHAR(4)), NULL]"),
    ("ARRAY(IPADDRESS)", "ARRAY[IPADDRESS '192.0.2.1', IPADDRESS '2001:db8::1']"),
    ("DECIMAL(6,2)", "DECIMAL '1234.50'"),
    ("UUID", "UUID '12345678-1234-5678-1234-567812345678'"),
    ("DATE", "DATE '2024-01-02'"),
]


@pytest.mark.sql_scenario("audit.create.trino_native_text")
def test_trino_native_text_matches_actual_source_carriers() -> None:
    run_id = os.environ.get("SQL_INTEGRATION_RUN_ID", uuid.uuid4().hex[:8])
    test_id = os.environ.get("SQL_INTEGRATION_TEST_ID", "manual")
    with closing(get_sql_connection("trino_source_values")) as connection:
        for index, (native, source) in enumerate(_CASES):
            encoded = native_text_expression("source_value", native)
            assert encoded is not None
            label = query_label(run_id, test_id, f"native-trino-text-{index}")
            query = (
                f"/* {label} */ SELECT source_value, {encoded} AS encoded "
                f"FROM (SELECT {source} AS source_value) AS native_control"
            )
            with closing(connection.cursor()) as cursor:
                cursor.execute(query)
                rows = cursor.fetchall()
            assert len(rows) == 1
            value, actual = rows[0]
            mapping = ResolvedColumn(
                target_type="VARCHAR",
                target_backend="trino",
                source_type=native,
                source_backend="trino",
            )
            expected = mapping.convert(value)
            assert actual == expected, native
        condition = validation_condition("source_value", "DATE")
        label = query_label(run_id, test_id, "native-trino-date-domain")
        with closing(connection.cursor()) as cursor:
            cursor.execute(
                f"/* {label} */ SELECT {condition} FROM "
                "(SELECT DATE '+10000-01-01' AS source_value) AS native_control"
            )
            assert cursor.fetchall()[0][0] is False
