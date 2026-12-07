"""HTTP datetime metadata follows the installed SDK's actual timezone provider."""

from __future__ import annotations

import json
import struct
from datetime import timedelta, timezone

import pytest
import pytz
from analytics_toolkit.sql.backends.ch.native_http_timezone import (
    http_timezone_metadata,
    resolve_http_timezone,
    timezone_provider,
)
from analytics_toolkit.sql.backends.ch.native_text_encoding import _Encoder
from analytics_toolkit.sql.backends.ch.native_text_timestamps import _dynamic_timestamp
from analytics_toolkit.sql.connection.errors import InvalidSqlInputError
from analytics_toolkit.sql.core.exact_values import ExactTemporal, encode_value
from clickhouse_connect.datatypes.registry import get_from_name
from zoneinfo import ZoneInfo

from tests.sql.backends.ch._support.exact_transport import http_query_context, http_source
from tests.sql.backends.ch.native_json_temporal_source import NativeJsonTemporalEngine


@pytest.mark.parametrize("seconds", [1729989000, 1729992600])
@pytest.mark.parametrize(
    "zone",
    [ZoneInfo("Europe/Berlin"), pytz.timezone("Europe/Berlin"), timezone(timedelta(hours=2))],
    ids=["zoneinfo", "pytz", "fixed"],
)
def test_actual_http_datetime_provider_and_fold_are_preserved(seconds, zone):
    context = http_query_context()
    context.query_tz = zone
    native = "DateTime64(9)"
    ticks = seconds * 10**9
    value = get_from_name(native).read_column(http_source(struct.pack("<q", ticks)), 1, context)[0]
    policy = http_timezone_metadata(context, zone)
    policy.update({"driver": "http", "dynamic_default_timezone": str(zone)})
    encoder = _Encoder(policy)
    expression = _dynamic_timestamp("payload", native, encoder, node=True)
    assert expression is not None
    actual = NativeJsonTemporalEngine(ExactTemporal(ticks, 9, "UTC")).run(
        encoder.finish(expression)
    )
    assert json.loads(actual) == encode_value(value)


def test_installed_http_resolver_metadata_matches_declared_datetime_codec():
    resolved = resolve_http_timezone("Europe/Berlin")
    actual = get_from_name("DateTime64(9, 'Europe/Berlin')").tzinfo
    assert type(resolved) is type(actual)
    assert timezone_provider(resolved) == timezone_provider(actual)


def test_timezone_provider_rejects_unknown_metadata_without_callbacks():
    with pytest.raises(InvalidSqlInputError, match="timezone provider cannot be certified"):
        timezone_provider(object())
