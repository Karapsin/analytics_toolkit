"""The disposable checkpoint scenario uses the production preencoded boundary."""

from types import SimpleNamespace

from analytics_toolkit.sql.backends import get_backend_adapter
from analytics_toolkit.sql.backends.native_copy_precision import native_copy_expression
from sqlglot import parse_one

from tests.sql.backends.trino.native_temporal_wire import WireExpressionEngine
from tests.sql.integration.core.native_text_trino_checkpoint import _checkpoint_context


def test_checkpoint_scenario_replays_stored_text_without_running_timestamp_functions():
    context = _checkpoint_context(SimpleNamespace(encoded_columns=("as_text",)))
    expression = native_copy_expression(
        get_backend_adapter("trino"), "as_text", "TIMESTAMP(12)", "VARCHAR", context=context
    )
    expected = "2001-02-03T04:05:06.123456789012"
    actual = WireExpressionEngine().evaluate(
        parse_one(expression, read="trino"), {"as_text": expected}
    )
    assert actual == expected
