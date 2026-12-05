"""Native text policy binds effective codec metadata without fetching source values."""

from __future__ import annotations

import codecs
from codecs import CodecInfo
from datetime import timezone
from ipaddress import IPv6Address
from socket import AF_INET6, inet_ntop
from types import SimpleNamespace

import pytest
from analytics_toolkit.sql.backends import native_text_context
from analytics_toolkit.sql.backends.ch import codec_registry, native_text_opaque
from analytics_toolkit.sql.backends.gp import source_float_wire
from analytics_toolkit.sql.backends.native_text_context import bind_native_text_context
from analytics_toolkit.sql.connection.errors import InvalidSqlInputError
from clickhouse_connect.datatypes.registry import type_map
from clickhouse_connect.driver.query import QueryContext


def _config(driver="native", **settings):
    return SimpleNamespace(backend="ch", driver=driver, settings=settings)


def test_non_text_copy_does_not_open_or_inspect_decoder_metadata():
    class UnusableConnection:
        def __getattr__(self, name):
            raise AssertionError("Unneeded decoder metadata access: " + name)

    cache = {}
    assert (
        bind_native_text_context(
            cache, SimpleNamespace(backend="trino"), UnusableConnection(), {"id": "BIGINT"}
        )
        is None
    )
    assert cache == {}


def test_other_backends_need_no_ch_decoder_metadata():
    cache = {}
    assert (
        bind_native_text_context(
            cache, SimpleNamespace(backend="trino"), object(), {"value": "VARCHAR"}
        )
        is None
    )
    assert cache == {}


def test_native_effective_context_overrides_configured_defaults_without_rows():
    native_context = SimpleNamespace(
        client_settings={
            "strings_as_bytes": True,
            "strings_encoding": "latin1",
            "namedtuple_as_json": True,
        },
        settings={"allow_experimental_object_type": True},
    )
    client = SimpleNamespace(connection=SimpleNamespace(context=native_context))
    observed = SimpleNamespace(_target=client)
    cache = {}
    context = bind_native_text_context(cache, _config(), observed, {"value": "String"})
    assert context == {
        "driver": "native",
        "strings_as_bytes": True,
        "fixed_strings_as_bytes": True,
        "strings_encoding": "iso8859-1",
        "named_tuples_as_map": True,
        "ipv6_mapped_as_ipv4": str(IPv6Address("::ffff:192.0.2.1")).endswith("192.0.2.1"),
    }
    assert cache["native_text_context"] == context
    assert bind_native_text_context(cache, _config(), observed, {"value": "String"}) == context


def test_native_client_settings_and_legacy_config_fallback_are_stable():
    client = SimpleNamespace(
        client_settings={"strings_encoding": "utf8", "namedtuple_as_json": False}
    )
    context = bind_native_text_context(
        {},
        _config(strings_as_bytes=True, allow_experimental_object_type=True),
        client,
        {"value": "String"},
    )
    assert context["strings_as_bytes"] is True
    assert context["strings_encoding"] == "utf-8"
    assert context["named_tuples_as_map"] is False


def test_source_decoder_context_drift_is_rejected_before_publication():
    config = _config(allow_experimental_object_type=True)
    first = SimpleNamespace(
        context=SimpleNamespace(client_settings={"namedtuple_as_json": False}, settings={})
    )
    second = SimpleNamespace(
        context=SimpleNamespace(client_settings={"namedtuple_as_json": True}, settings={})
    )
    cache = {}
    bind_native_text_context(cache, config, first, {"value": "String"})
    with pytest.raises(InvalidSqlInputError, match="encoding context differs"):
        bind_native_text_context(cache, config, second, {"value": "String"})
    assert cache["native_text_context"]["named_tuples_as_map"] is False


def test_http_context_uses_effective_selected_sdk_read_formats():
    calls = []

    class Client:
        def create_query_context(self, **kwargs):
            calls.append(kwargs)
            return QueryContext(
                query=kwargs["query"],
                encoding="latin1",
                query_formats={"String": "bytes", "FixedString": "string", "Tuple": "tuple"},
            )

        def query(self, *_args, **_kwargs):
            message = "Decoder discovery must not execute a source query"
            raise AssertionError(message)

    context = bind_native_text_context({}, _config("http"), Client(), {"value": "String"})
    registered = context.pop("registered_formats")
    assert registered["int64"] == registered["float64"] == "native"
    assert context == {
        "driver": "http",
        "strings_as_bytes": True,
        "fixed_strings_as_bytes": False,
        "strings_encoding": "iso8859-1",
        "named_tuples_as_map": False,
        "tuple_format": "tuple",
        "ipv6_string_mapped_as_ipv4": "."
        in inet_ntop(AF_INET6, IPv6Address("::ffff:192.0.2.1").packed),
        "ipv6_compatible_as_ipv4": "." in inet_ntop(AF_INET6, IPv6Address("::192.0.2.1").packed),
        "read_formats": dict.fromkeys(
            ("date", "date32", "uuid", "ipv4", "ipv6", "enum8", "enum16"), "native"
        ),
        "ipv6_mapped_as_ipv4": str(IPv6Address("::ffff:192.0.2.1")).endswith("192.0.2.1"),
    }
    assert calls == [{"query": "SELECT 1", "as_pandas": False, "streaming": True}]


def test_http_absent_client_uses_sdk_default_query_context_without_connecting():
    context = bind_native_text_context({}, _config("http"), object(), {"value": "String"})
    assert context["driver"] == "http"
    assert context["strings_as_bytes"] is False
    assert context["fixed_strings_as_bytes"] is True
    assert context["named_tuples_as_map"] is True
    assert context["tuple_format"] == "native"


class GpMetadataConnection:
    def __init__(self, oid=90001, registered=False, row=True):
        self.oid = oid
        self.string_types = {oid: object()} if registered else {}
        self.statements = []
        self.row = row
        self.closed_cursors = 0
        self.opened_cursors = 0

    def cursor(self):
        connection = self
        self.opened_cursors += 1

        class Cursor:
            string_types = None
            tzinfo_factory = timezone

            def execute(self, sql, parameters):
                assert sql == "SELECT %s::regtype::oid"
                connection.statements.append(parameters)

            def fetchone(self):
                return (connection.oid,) if connection.row else None

            def fetchmany(self, _size=None):
                pytest.fail("Decoder metadata must not fetch source payload rows")

            def fetchall(self):
                pytest.fail("Decoder metadata must not fetch source payload rows")

            def close(self):
                connection.closed_cursors += 1

        return Cursor()


def test_gp_builtin_text_metadata_needs_no_catalog_reads():
    connection = GpMetadataConnection()
    context = bind_native_text_context(
        {},
        SimpleNamespace(backend="gp"),
        connection,
        {"value": "TEXT"},
        source_types={"value": "BOOLEAN"},
    )
    assert context == {"gp_types": {}, "gp_source_decoders": (("effective", 16, "BOOLEAN"),)}
    assert connection.statements == []
    assert connection.opened_cursors == connection.closed_cursors == 1


@pytest.mark.parametrize(
    ("kind", "expected"),
    [
        ((4, None), {"resolved_type": "REAL"}),
        ((8, None), {"resolved_type": "DOUBLE PRECISION"}),
        ((8, 90002), {"resolved_type": "DOUBLE PRECISION[]"}),
        (None, {"raw_text": True}),
    ],
)
def test_gp_domain_decoder_is_bound_using_catalog_only(monkeypatch, kind, expected):
    monkeypatch.setattr(source_float_wire, "_native_float_kind", lambda connection, oid: kind)
    connection = GpMetadataConnection()
    cache = {}
    context = bind_native_text_context(
        cache,
        SimpleNamespace(backend="gp"),
        connection,
        {"value": "TEXT"},
        source_types={"value": "public.native_domain"},
    )
    receipt = (
        (("effective", 90001, "RAW_TEXT"),) if kind is None else (("effective", 17, "BINARY"),)
    )
    assert context == {
        "gp_types": {"public.native_domain": expected},
        "gp_source_decoders": receipt,
    }
    assert connection.statements == [("public.native_domain",)]
    assert connection.opened_cursors == connection.closed_cursors == 3


def test_gp_registered_unknown_decoder_remains_guarded(monkeypatch):
    monkeypatch.setattr(source_float_wire, "_native_float_kind", lambda connection, oid: None)
    connection = GpMetadataConnection(registered=True)
    with pytest.raises(InvalidSqlInputError, match="arbitrary registered Greenplum"):
        bind_native_text_context(
            {},
            SimpleNamespace(backend="gp"),
            connection,
            {"value": "TEXT"},
            source_types={"value": "public.native_domain"},
        )
    assert connection.opened_cursors == connection.closed_cursors == 2


def test_gp_missing_type_identity_fails_without_rows_and_closes_metadata_cursor():
    connection = GpMetadataConnection(row=False)
    with pytest.raises(InvalidSqlInputError, match="decoder metadata"):
        bind_native_text_context(
            {},
            SimpleNamespace(backend="gp"),
            connection,
            {"value": "TEXT"},
            source_types={"value": "public.native_domain"},
        )
    assert connection.opened_cursors == connection.closed_cursors == 2


def test_gp_nontext_source_decoders_are_bound_and_duplicate_types_reuse_metadata(monkeypatch):
    monkeypatch.setattr(source_float_wire, "_native_float_kind", lambda connection, oid: None)
    connection = GpMetadataConnection()
    context = bind_native_text_context(
        {},
        SimpleNamespace(backend="gp"),
        connection,
        {"left": "TEXT", "right": "VARCHAR", "number": "INTEGER"},
        source_types={
            "left": "public.native_domain",
            "right": "public.native_domain",
            "number": "public.other",
        },
    )
    assert context == {
        "gp_types": {
            "public.native_domain": {"raw_text": True},
            "public.other": {"raw_text": True},
        },
        "gp_source_decoders": (("effective", 90001, "RAW_TEXT"),),
    }
    assert connection.statements == [("public.native_domain",), ("public.other",)]
    assert connection.opened_cursors == connection.closed_cursors == 4


def test_http_effective_nondefault_scalar_formats_are_bound_without_querying():
    class Client:
        def create_query_context(self, **kwargs):
            return QueryContext(
                query=kwargs["query"],
                query_formats={
                    "Date": "int",
                    "Date32": "int",
                    "UUID": "string",
                    "IPv4": "int",
                    "IPv6": "string",
                    "Enum8": "int",
                    "Enum16": "int",
                },
            )

    context = bind_native_text_context({}, _config("http"), Client(), {"value": "String"})
    assert context["read_formats"] == {
        "date": "int",
        "date32": "int",
        "uuid": "string",
        "ipv4": "int",
        "ipv6": "string",
        "enum8": "int",
        "enum16": "int",
    }


def test_gp_numeric_oid_decoder_metadata_does_not_cast_oid_spelling_to_regtype(monkeypatch):
    calls = []
    monkeypatch.setattr(
        source_float_wire,
        "_native_float_kind",
        lambda connection, oid: calls.append(oid) or (4, None),
    )
    connection = GpMetadataConnection()
    context = bind_native_text_context(
        {},
        SimpleNamespace(backend="gp"),
        connection,
        {"value": "INTEGER"},
        source_types={"value": "90001"},
    )
    assert context == {
        "gp_types": {"90001": {"resolved_type": "REAL"}},
        "gp_source_decoders": (("effective", 17, "BINARY"),),
    }
    assert calls == [90001]
    assert connection.statements == []
    assert connection.opened_cursors == connection.closed_cursors == 3


@pytest.mark.parametrize(
    ("native", "formats"),
    [
        ("Tuple(id Int64)", {"Tuple": "json"}),
        ("JSON", {"JSON": "string"}),
    ],
)
def test_http_serialized_source_carrier_binds_actual_json_serializer(monkeypatch, native, formats):
    class Client:
        def create_query_context(self, **kwargs):
            return QueryContext(query=kwargs["query"], query_formats=formats)

    monkeypatch.setattr(native_text_opaque, "source_json_serializer", lambda: "orjson")
    context = bind_native_text_context(
        {}, _config("http"), Client(), {"value": "String"}, source_types={"value": native}
    )
    assert context["json_serializer"] == "orjson"
    if native == "JSON":
        assert context["read_formats"]["json"] == "string"


@pytest.mark.parametrize(
    ("encoding", "expected"), [("UTF8", "utf-8"), ("us-ascii", "ascii"), ("windows-1251", "cp1251")]
)
def test_standard_codec_aliases_retain_verified_implementation_identity(encoding, expected):
    context = bind_native_text_context(
        {},
        _config(),
        SimpleNamespace(client_settings={"strings_encoding": encoding}),
        {"value": "String"},
    )
    assert context["strings_encoding"] == expected


def test_custom_codec_cannot_spoof_a_supported_standard_name():
    spoof = CodecInfo(
        name="utf-8",
        encode=lambda text, errors="strict": (b"changed", len(text)),
        decode=lambda text, errors="strict": ("changed", len(text)),
    )

    def registered_alias(name):
        return spoof if name == "atk_spoof_utf8" else None

    codecs.register(registered_alias)
    try:
        context = bind_native_text_context(
            {},
            _config(),
            SimpleNamespace(client_settings={"strings_encoding": "atk_spoof_utf8"}),
            {"value": "String"},
        )
        assert context["strings_encoding"] == "custom codec: atk_spoof_utf8"
    finally:
        # Python 3.8 has no unregister; its unique alias cannot affect other codecs.
        unregister = getattr(codecs, "unregister", None)
        if unregister is not None:
            unregister(registered_alias)


def test_dynamic_timezone_metadata_uses_effective_sdk_context_and_frozen_inventory_is_separate():
    class Client:
        def create_query_context(self, **kwargs):
            return QueryContext(
                query=kwargs["query"],
                query_tz="America/New_York",
                tz_mode="aware",
                column_tzs={"value": "Europe/Berlin"},
            )

    cache = {}
    context = bind_native_text_context(
        cache,
        _config("http"),
        Client(),
        {"value": "String"},
        source_types={"value": "Array(Dynamic)"},
    )
    assert context["dynamic_default_timezone"] == "America/New_York"
    assert context["dynamic_tz_mode"] == "aware"
    assert context["dynamic_utc_naive"] is False
    assert context["dynamic_column_timezones"] == {"value": "Europe/Berlin"}
    cache["native_dynamic_types"] = {("value", "array"): ("Int64",)}
    merged = native_text_context.resolved_native_text_context(cache)
    assert merged["dynamic_types"] == cache["native_dynamic_types"]
    assert "dynamic_types" not in cache["native_text_context"]
    assert (
        bind_native_text_context(
            cache,
            _config("http"),
            Client(),
            {"value": "String"},
            source_types={"value": "Array(Dynamic)"},
        )
        == context
    )


def test_context_composition_without_dynamic_inventory_keeps_existing_optional_context():
    assert native_text_context.resolved_native_text_context({}) is None
    context = {"driver": "http"}
    assert (
        native_text_context.resolved_native_text_context({"native_text_context": context})
        is context
    )
    assert native_text_context.resolved_native_text_context({"native_dynamic_types": {}}) == {
        "dynamic_types": {}
    }


def test_dynamic_member_datetime_read_formats_are_frozen_from_effective_context():
    class Client:
        def create_query_context(self, **kwargs):
            return QueryContext(
                query=kwargs["query"], query_formats={"DateTime": "int", "DateTime64": "int"}
            )

    context = bind_native_text_context(
        {}, _config("http"), Client(), {"value": "String"}, source_types={"value": "Dynamic"}
    )
    assert context["read_formats"]["datetime"] == "int"
    assert context["read_formats"]["datetime64"] == "int"


def test_format_inventory_does_not_invoke_unrelated_user_registered_type(monkeypatch):
    class UnrelatedUserType:
        @classmethod
        def read_format(cls, context):
            pytest.fail("Unused user type callback must not run")

    monkeypatch.setitem(type_map, "UnrelatedUserType", UnrelatedUserType)
    context = bind_native_text_context(
        {}, _config("http"), object(), {"value": "String"}, source_types={"value": "Int64"}
    )
    assert "unrelatedusertype" not in context["registered_formats"]


def test_nontext_target_still_captures_effective_ch_source_decoder_policy():
    connection = SimpleNamespace(client_settings={"strings_as_bytes": True})
    context = bind_native_text_context(
        {}, _config(), connection, {"value": "Int64"}, source_types={"value": "String"}
    )
    assert context["strings_as_bytes"] is True


def test_dynamic_query_session_timezone_probe_reads_no_original_source_relation():
    class Client:
        def __init__(self):
            self.queries = []

        def command(self, query):
            assert query == "SELECT timezone() SETTINGS session_timezone = 'Asia/Tokyo'"
            self.queries.append(query)
            return "Asia/Tokyo"

        def create_query_context(self, **kwargs):
            return QueryContext(query=kwargs["query"], apply_server_tz=True)

    client = Client()
    cache = {}
    source = "SELECT payload FROM missing_after_replace SETTINGS session_timezone='Asia/Tokyo'"
    first = bind_native_text_context(
        cache,
        _config("http"),
        client,
        {"payload": "String"},
        source_types={"payload": "Dynamic"},
        source_query=source,
    )
    assert first["dynamic_default_timezone"] == "Asia/Tokyo"
    second = Client()
    assert (
        bind_native_text_context(
            cache,
            _config("http"),
            second,
            {"payload": "String"},
            source_types={"payload": "Dynamic"},
            source_query=source,
        )
        == first
    )
    assert len(client.queries) == len(second.queries) == 1


def test_unused_query_settings_do_not_trigger_dynamic_timezone_metadata_reads():
    class Client:
        def query(self, query):
            pytest.fail("No timezone setting is used")

        def create_query_context(self, **kwargs):
            return QueryContext(query=kwargs["query"])

    context = bind_native_text_context(
        {},
        _config("http"),
        Client(),
        {"value": "String"},
        source_types={"value": "Dynamic"},
        source_query="SELECT value FROM source SETTINGS max_threads=1",
    )
    assert "dynamic_default_timezone" in context


@pytest.mark.parametrize("which", ["source", "target"])
def test_used_codec_guard_precedes_sdk_context_construction(monkeypatch, which):
    inspected = []

    def issue(driver, selected, *, dynamic_types):
        names = tuple(selected)
        inspected.append((driver, names, dynamic_types))
        return (
            "Custom used codec" if ("Int64" if which == "source" else "String") in names else None
        )

    class Client:
        def create_query_context(self, **kwargs):
            pytest.fail("A custom used codec must fail before SDK metadata construction")

    monkeypatch.setattr(codec_registry, "used_codec_registry_issue", issue)
    with pytest.raises(InvalidSqlInputError, match="Custom used codec"):
        bind_native_text_context(
            {}, _config("http"), Client(), {"value": "String"}, source_types={"value": "Int64"}
        )
    assert inspected[0] == ("http", ("Int64",), ())
    assert len(inspected) == (1 if which == "source" else 2)


def test_checkpoint_retry_rechecks_observed_dynamic_codec_members_before_context(monkeypatch):
    observed = []

    def issue(driver, selected, *, dynamic_types):
        observed.append((driver, tuple(selected), dynamic_types))
        return "Custom observed Dynamic codec"

    monkeypatch.setattr(codec_registry, "used_codec_registry_issue", issue)
    with pytest.raises(InvalidSqlInputError, match="observed Dynamic"):
        bind_native_text_context(
            {"native_dynamic_types": {("value",): ("Int64", "String")}},
            _config("http"),
            object(),
            {"value": "String"},
            source_types={"value": "Dynamic"},
        )
    assert observed == [("http", ("Dynamic",), ("Int64", "String"))]


def test_unused_builtin_registry_overrides_are_never_constructed_or_called(monkeypatch):
    class UnusedCodec:
        def __init__(self, *args, **kwargs):
            pytest.fail("Unused registry codec constructor must never run")

        @classmethod
        def read_format(cls, context):
            pytest.fail("Unused registry codec callback must never run")

    for name in ("String", "FixedString", "Tuple", "Enum8", "Enum16", "Date", "Date32"):
        monkeypatch.setitem(type_map, name, UnusedCodec)
    context = bind_native_text_context(
        {},
        _config("http"),
        object(),
        {"value": "UInt64"},
        source_types={"value": "UInt64"},
    )
    assert context["driver"] == "http"
    assert context["strings_as_bytes"] is False
    assert context["registered_formats"]["string"] == "native"


def test_dynamic_timezone_metadata_rejects_invalid_result_before_sdk_capture():
    class Client:
        def command(self, query):
            return 1

        def create_query_context(self, **kwargs):
            pytest.fail("Invalid timezone metadata must fail before decoder context construction")

    with pytest.raises(InvalidSqlInputError, match="source session timezone"):
        bind_native_text_context(
            {},
            _config("http"),
            Client(),
            {"value": "String"},
            source_types={"value": "Dynamic"},
            source_query="SELECT value FROM source SETTINGS session_timezone='UTC'",
        )


def test_dynamic_response_timezone_keeps_explicit_sdk_query_timezone_precedence():
    class Client:
        def command(self, query):
            return "Asia/Tokyo"

        def create_query_context(self, **kwargs):
            return QueryContext(query=kwargs["query"], query_tz="America/New_York")

    context = bind_native_text_context(
        {},
        _config("http"),
        Client(),
        {"value": "String"},
        source_types={"value": "Dynamic"},
        source_query="SELECT value FROM source SETTINGS session_timezone='Asia/Tokyo'",
    )
    assert context["dynamic_default_timezone"] == "America/New_York"


def test_json_path_inventory_composes_without_modifying_frozen_decoder_context():
    cache = {
        "native_text_context": {"driver": "http"},
        "native_json_paths": {("payload",): {"a": ("Int64",)}},
    }
    context = native_text_context.resolved_native_text_context(cache)
    assert context == {
        "driver": "http",
        "json_paths": {("payload",): {"a": ("Int64",)}},
    }
    assert cache["native_text_context"] == {"driver": "http"}


def test_checkpoint_retry_checks_used_json_leaf_codecs_before_sdk_context(monkeypatch):
    observed = []

    def issue(driver, selected, *, dynamic_types):
        observed.append((driver, tuple(selected), dynamic_types))
        return "Custom observed JSON leaf codec"

    monkeypatch.setattr(codec_registry, "used_codec_registry_issue", issue)
    with pytest.raises(InvalidSqlInputError, match="observed JSON leaf"):
        bind_native_text_context(
            {"native_json_paths": {("value",): {"a": ("Date",)}}},
            _config("http"),
            object(),
            {"value": "String"},
            source_types={"value": "JSON"},
        )
    assert observed == [("http", ("JSON",), ("Date",))]


def test_native_json_source_timezone_is_metadata_only_and_frozen_across_retries():
    server = SimpleNamespace(get_timezone=lambda: "Europe/Berlin")
    context = SimpleNamespace(settings={}, client_settings={}, server_info=server)
    client = SimpleNamespace(context=context)
    cache = {}
    actual = bind_native_text_context(
        cache, _config(), client, {"value": "String"}, source_types={"value": "JSON"}
    )
    assert actual["native_json_naive_timezone"] == "Europe/Berlin"
    server.get_timezone = lambda: "UTC"
    with pytest.raises(InvalidSqlInputError, match="encoding context differs"):
        bind_native_text_context(
            cache, _config(), client, {"value": "String"}, source_types={"value": "JSON"}
        )
