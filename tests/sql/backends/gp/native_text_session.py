"""Capture source-local GP settings and effective callbacks without value reads."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from analytics_toolkit.sql.backends.gp import source_float_wire
from analytics_toolkit.sql.backends.gp.native_text_session import (
    capture_before_commit,
    capture_native_session,
    capture_source_session,
    finish_source_session,
)
from analytics_toolkit.sql.backends.native_text_context import bind_native_text_context
from analytics_toolkit.sql.connection.errors import InvalidSqlInputError
from psycopg2 import _psycopg, extensions

from tests.sql.backends.gp.native_source_decoders import _custom
from tests.sql.backends.native_text_context import GpMetadataConnection


def test_raw_type_effective_stock_caster_shadows_unused_global_callback(monkeypatch):
    monkeypatch.setattr(source_float_wire, "_native_float_kind", lambda connection, oid: None)
    monkeypatch.setitem(extensions.string_types, 90001, _custom(90001)[0])
    connection = GpMetadataConnection()
    connection.string_types[90001] = _psycopg.STRING
    context = bind_native_text_context(
        {},
        SimpleNamespace(backend="gp"),
        connection,
        {"value": "TEXT"},
        source_types={"value": "public.native_domain"},
    )
    assert context["gp_types"] == {"public.native_domain": {"raw_text": True}}
    assert context["gp_source_decoders"] == (("effective", 90001, "RAW_TEXT"),)


@pytest.mark.parametrize(("server", "client"), [("SQL_ASCII", "UTF8"), ("UTF8", "SQL_ASCII")])
@pytest.mark.parametrize("native", ["TEXT", "VARCHAR(5)", "CHARACTER(3)[]", "JSONB[]"])
def test_uncertified_text_encoding_fails_before_native_mutation(server, client, native):
    parameters = {"TimeZone": "Pacific/Apia", "server_encoding": server, "client_encoding": client}
    connection = SimpleNamespace(get_parameter_status=parameters.get)
    with pytest.raises(InvalidSqlInputError, match="SQL_ASCII"):
        capture_native_session(connection, [native])
    assert capture_native_session(connection, ["INTEGER"])["timezone"] == "Pacific/Apia"
    assert (
        capture_native_session(
            connection, ["90001"], policies={"90001": {"resolved_type": "REAL"}}
        )["timezone"]
        == "Pacific/Apia"
    )


def test_source_session_callback_captures_transaction_local_timezone_before_commit_only():
    settings = {"TimeZone": "UTC", "server_encoding": "UTF8", "client_encoding": "UTF8"}
    connection = SimpleNamespace(get_parameter_status=settings.get)
    snapshots = []
    capture_before_commit(connection)
    with capture_source_session(
        lambda current: snapshots.append(capture_native_session(current, ["TIMESTAMPTZ[]"]))
    ):
        settings["TimeZone"] = "America/New_York"
        capture_before_commit(connection)
        settings["TimeZone"] = "UTC"
    capture_before_commit(connection)
    assert snapshots == [
        {"timezone": "America/New_York", "server_encoding": "UTF8", "client_encoding": "UTF8"}
    ]


def test_committed_session_effects_update_only_the_retry_session_baseline():
    settings = {
        "TimeZone": "America/New_York",
        "server_encoding": "UTF8",
        "client_encoding": "UTF8",
    }
    source_session = {"timezone": "Pacific/Apia"}
    decoders = (("effective", 16, "BOOLEAN"),)
    cache = {
        "native_text_context": {
            "gp_types": {},
            "gp_source_decoders": decoders,
            "gp_session": {"timezone": "UTC"},
        },
        "native_source_session": source_session,
    }
    finish_source_session(cache, SimpleNamespace(get_parameter_status=settings.get), ["BOOLEAN"])
    assert cache["native_text_context"]["gp_session"]["timezone"] == "America/New_York"
    assert cache["native_text_context"]["gp_source_decoders"] is decoders
    assert cache["native_source_session"] is source_session
