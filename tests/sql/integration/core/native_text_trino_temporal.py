"""Compare native temporal SQL serialization with the actual Trino wire reader."""

from __future__ import annotations

import json
import os
import uuid
from contextlib import closing

import pytest
from analytics_toolkit.sql.backends.trino.native_text_encoding import native_text_expression
from analytics_toolkit.sql.backends.trino.native_text_temporal import (
    encoded_value_expression,
    top_text_expression,
    validation_condition,
)
from analytics_toolkit.sql.backends.type_resolution import ResolvedColumn
from analytics_toolkit.sql.connection.get_sql_connection import get_sql_connection
from analytics_toolkit.sql.core.exact_values import encode_value, typed_text

from tests.sql.integration._support.identity import query_label

pytestmark = [pytest.mark.integration, pytest.mark.integration_core]

_TIMESTAMP_CASES = [
    ("TIMESTAMP(0)", "2001-02-03 04:05:06"),
    ("TIMESTAMP(3)", "2001-02-03 04:05:06.123"),
    ("TIMESTAMP(3)", "2001-02-03 04:05:06.000"),
    ("TIMESTAMP(6)", "2001-02-03 04:05:06.123456"),
    ("TIMESTAMP(7)", "2001-02-03 04:05:06.1234560"),
    ("TIMESTAMP(7)", "2001-02-03 04:05:06.1234567"),
    ("TIMESTAMP(9)", "2001-02-03 04:05:06.123456789"),
    ("TIMESTAMP(9)", "1500-02-03 04:05:06.123456789"),
    ("TIMESTAMP(9)", "1677-09-21 00:12:43.145224193"),
    ("TIMESTAMP(9)", "1677-09-21 00:12:43.145224192"),
    ("TIMESTAMP(9)", "2262-04-11 23:47:16.854775807"),
    ("TIMESTAMP(9)", "2262-04-11 23:47:16.854775808"),
    ("TIMESTAMP(12)", "1969-12-31 23:59:59.123456789012"),
    ("TIMESTAMP(12)", "2001-02-03 04:05:06.123456000000"),
    ("TIMESTAMP(6)", "10000-02-03 04:05:06.123456"),
    ("TIMESTAMP(6)", "0000-02-03 04:05:06.123456"),
    ("TIMESTAMP(6)", "-0001-02-03 04:05:06.123456"),
    ("TIMESTAMP(6) WITH TIME ZONE", "2001-02-03 04:05:06.123456 UTC"),
    ("TIMESTAMP(6) WITH TIME ZONE", "2001-02-03 04:05:06.123456 +00:00"),
    ("TIMESTAMP(6) WITH TIME ZONE", "2001-02-03 04:05:06.123456 +03:00"),
    ("TIMESTAMP(6) WITH TIME ZONE", "2001-02-03 04:05:06.123456 -03:00"),
    ("TIMESTAMP(9) WITH TIME ZONE", "2001-02-03 04:05:06.123456789 America/New_York"),
    ("TIMESTAMP(12) WITH TIME ZONE", "2001-02-03 04:05:06.123456789012 Europe/Paris"),
    ("TIMESTAMP(12) WITH TIME ZONE", "10000-02-03 04:05:06.123456789012 UTC"),
    ("TIMESTAMP(12) WITH TIME ZONE", "10000-02-03 04:05:06.123456789012 +03:00"),
]
_CLOCK_CASES = [
    ("TIME(0)", "12:30:45"),
    ("TIME(3)", "12:30:45.123"),
    ("TIME(3)", "12:30:45.000"),
    ("TIME(6)", "12:30:45.123456"),
    ("TIME(9)", "12:30:45.123456000"),
    ("TIME(9)", "12:30:45.123456789"),
    ("TIME(12)", "23:59:59.999999999999"),
    ("TIME(12) WITH TIME ZONE", "12:30:45.123456000000 +00:00"),
    ("TIME(6) WITH TIME ZONE", "12:30:45.123456 -03:00"),
    ("TIME(9) WITH TIME ZONE", "12:30:45.123456789 +03:00"),
]
_INTERVAL_CASES = [
    ("INTERVAL DAY TO SECOND", "0 00:00:00.000"),
    ("INTERVAL DAY TO SECOND", "1 02:03:04.567"),
    ("INTERVAL DAY TO SECOND", "-1 02:03:04.567"),
    ("INTERVAL DAY TO SECOND", "-0 00:00:00.001"),
    ("INTERVAL DAY TO SECOND", "999999999 23:59:59.999"),
    ("INTERVAL DAY TO SECOND", "-999999999 00:00:00.000"),
]


@pytest.mark.sql_scenario("audit.create.trino_native_temporal_text")
def test_trino_native_temporal_text_matches_actual_source_carriers() -> None:
    run_id = os.environ.get("SQL_INTEGRATION_RUN_ID", uuid.uuid4().hex[:8])
    test_id = os.environ.get("SQL_INTEGRATION_TEST_ID", "manual")
    with closing(get_sql_connection("trino_source_values")) as connection:
        for index, (native, literal) in enumerate(
            _TIMESTAMP_CASES + _CLOCK_CASES + _INTERVAL_CASES
        ):
            encoded = encoded_value_expression("v", native)
            top = top_text_expression("v", native)
            valid = validation_condition("v", native)
            assert encoded is not None
            label = query_label(run_id, test_id, f"native-trino-temporal-{index}")
            source = (
                f"INTERVAL '{literal}' DAY TO SECOND"
                if native.startswith("INTERVAL")
                else f"CAST('{literal}' AS {native})"
            )
            columns = f"v, {encoded} AS encoded, {valid} AS valid"
            if top is not None:
                columns += f", {top} AS text_value"
            with closing(connection.cursor()) as cursor:
                cursor.execute(
                    f"/* {label} */ SELECT {columns} FROM (SELECT {source} AS v) AS native_control"
                )
                rows = cursor.fetchall()
            assert len(rows) == 1
            value, actual, accepted, *text = rows[0]
            assert accepted is True, (native, literal)
            expected = json.dumps(encode_value(value), ensure_ascii=False, separators=(",", ":"))
            assert actual == expected, (native, literal)
            if text:
                mapping = ResolvedColumn(
                    target_type="VARCHAR",
                    target_backend="trino",
                    source_type=native,
                    source_backend="trino",
                )
                assert text[0] == mapping.convert(value), (native, literal)

        # The old reader refuses ambiguous source walls. The native preflight
        # must identify them without transporting source payloads to Python.
        ambiguous = "TIMESTAMP '2024-11-03 01:30:00 America/New_York'"
        valid = validation_condition("v", "TIMESTAMP(0) WITH TIME ZONE")
        label = query_label(run_id, test_id, "native-trino-temporal-ambiguous")
        with closing(connection.cursor()) as cursor:
            cursor.execute(
                f"/* {label} */ SELECT {valid} FROM (SELECT {ambiguous} AS v) AS native_control"
            )
            assert cursor.fetchone()[0] is False

        overflow = "INTERVAL '1000000000' DAY"
        valid = validation_condition("v", "INTERVAL DAY TO SECOND")
        label = query_label(run_id, test_id, "native-trino-interval-overflow")
        with closing(connection.cursor()) as cursor:
            cursor.execute(
                f"/* {label} */ SELECT {valid} FROM (SELECT {overflow} AS v) AS native_control"
            )
            assert cursor.fetchone()[0] is False

        nested_cases = [
            (
                "ARRAY(TIMESTAMP(9))",
                "ARRAY[TIMESTAMP '2001-02-03 04:05:06.123456789', "
                "TIMESTAMP '1500-02-03 04:05:06.123456789', NULL]",
            ),
            (
                "ARRAY(TIME(12) WITH TIME ZONE)",
                "ARRAY[TIME '12:30:45.123456000000 +03:00', "
                "TIME '12:30:45.123456789012 -03:00', NULL]",
            ),
            (
                "ARRAY(INTERVAL DAY TO SECOND)",
                "ARRAY[INTERVAL '-0 00:00:00.001' DAY TO SECOND, NULL]",
            ),
        ]
        for index, (native, source) in enumerate(nested_cases):
            encoded = native_text_expression("v", native)
            assert encoded is not None
            label = query_label(run_id, test_id, f"native-trino-nested-temporal-{index}")
            with closing(connection.cursor()) as cursor:
                cursor.execute(
                    f"/* {label} */ SELECT v, {encoded} "
                    f"FROM (SELECT {source} AS v) AS native_control"
                )
                value, actual = cursor.fetchone()
            assert actual == typed_text(value, source_backend="trino", source_type=native), native
