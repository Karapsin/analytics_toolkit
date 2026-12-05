"""Bind metadata-only native text encoding to the effective source decoder policy."""

from __future__ import annotations

from codecs import lookup
from collections.abc import Mapping
from datetime import timezone
from importlib import import_module
from ipaddress import IPv6Address
from socket import AF_INET6, inet_ntop
from typing import Any

from sqlglot import parse_one

from analytics_toolkit.sql.connection.errors import InvalidSqlInputError

from .native_text_dispatch import TEXT_COPY_TARGETS
from .type_resolution import parse_native_type

_FLOAT32_BYTES = 4


def _encoding_name(configured: str) -> str:
    actual = lookup(configured)
    modules = {"utf-8": "utf_8", "ascii": "ascii", "cp1251": "cp1251"}
    if actual.name not in modules:
        return actual.name
    expected = import_module("encodings." + modules[actual.name]).getregentry()
    for operation in ("encode", "decode"):
        left, right = getattr(actual, operation), getattr(expected, operation)
        if getattr(left, "__func__", left) is not getattr(right, "__func__", right) or type(
            getattr(left, "__self__", None)
        ) is not type(getattr(right, "__self__", None)):
            return "custom codec: " + configured
    return actual.name


def bind_native_text_context(  # noqa: PLR0913 -- bind source SQL settings, types, client and target policy explicitly.
    cache: dict[str, Any],
    config: Any,
    connection: Any,
    target_types: dict[str, str],
    *,
    source_types: dict[str, str] | None = None,
    source_query: str | None = None,
) -> dict[str, Any] | None:
    """Inspect configured/effective codec metadata, never source rows or samples."""
    if config.backend not in {"gp", "ch"} and not any(
        parse_native_type(native).base.name in TEXT_COPY_TARGETS for native in target_types.values()
    ):
        return None
    capture = _CAPTURERS.get(config.backend)
    if capture is None:
        return None
    if config.backend == "ch" and ("native_dynamic_types" in cache or "native_json_paths" in cache):
        require_ch_codec_registry(
            config.driver,
            source_types or {},
            target_types,
            cache.get("native_dynamic_types"),
            cache.get("native_json_paths"),
        )
    actual = capture(config, connection, target_types, source_types, source_query)
    if config.backend == "ch" and cache.get("native_decoded_replay"):
        from .ch.native_json_replay import (  # noqa: PLC0415 -- only historical decoded JSON writers need this receipt.
            capture_json_writer_metadata,
        )
        from .ch.native_json_replay_scope import (  # noqa: PLC0415 -- metadata-only paired schema selection.
            replay_json_columns,
        )

        if replay_json_columns(source_types or {}, target_types, actual):
            actual.update(capture_json_writer_metadata(config.driver))
    previous = cache.get("native_text_context")
    if previous is not None and previous != actual:
        message = "Source text encoding context differs from the native checkpoint."
        raise InvalidSqlInputError(message)
    cache["native_text_context"] = actual
    return actual


def resolved_native_text_context(cache: dict[str, Any]) -> dict[str, Any] | None:
    context = cache.get("native_text_context")
    if not any(
        name in cache
        for name in (
            "native_dynamic_types",
            "native_json_paths",
            "native_preencoded_text",
            "native_text_scopes",
            "native_decoded_replay",
        )
    ):
        return context
    resolved = dict(context or {})
    if "native_dynamic_types" in cache:
        resolved["dynamic_types"] = cache["native_dynamic_types"]
    if "native_preencoded_text" in cache:
        resolved["preencoded_text"] = cache["native_preencoded_text"]
    if "native_json_paths" in cache:
        resolved["json_paths"] = cache["native_json_paths"]
    if "native_text_scopes" in cache:
        resolved["text_conversion_paths"] = cache["native_text_scopes"]
    if "native_decoded_replay" in cache:
        resolved["native_decoded_replay"] = cache["native_decoded_replay"]
    return resolved


def _capture_ch(
    config: Any,
    connection: Any,
    targets: Any,
    sources: Any,
    source_query: str | None,
) -> dict[str, Any]:
    require_ch_codec_registry(config.driver, sources or {}, targets)
    from .ch.client_validation import (  # noqa: PLC0415 -- selected-backend or cycle-safe import.
        _native_client_chain,
    )

    driver = config.driver
    client_settings: dict[str, Any] = {}
    server_settings = dict(config.settings or {})
    chain = tuple(_native_client_chain(connection))
    selected_context = None
    for client in reversed(chain):
        attributes = vars(client) if hasattr(client, "__dict__") else {}
        settings = attributes.get("client_settings")
        if isinstance(settings, Mapping):
            client_settings.update(settings)
        context = attributes.get("context")
        if context is None:
            native_connection = attributes.get("connection")
            context = getattr(native_connection, "context", None)
        if context is not None:
            selected_context = context
            client_settings.update(getattr(context, "client_settings", {}) or {})
            server_settings.update(getattr(context, "settings", {}) or {})
    if driver == "native":
        strings_as_bytes = bool(
            client_settings.get("strings_as_bytes", server_settings.get("strings_as_bytes", False))
        )
        named_as_map = bool(server_settings.get("allow_experimental_object_type", False)) and bool(
            client_settings.get("namedtuple_as_json", True)
        )
        result: dict[str, Any] = {
            "driver": driver,
            "strings_as_bytes": strings_as_bytes,
            "fixed_strings_as_bytes": strings_as_bytes,
            "strings_encoding": _encoding_name(client_settings.get("strings_encoding", "utf-8")),
            "named_tuples_as_map": named_as_map,
            "ipv6_mapped_as_ipv4": str(IPv6Address("::ffff:192.0.2.1")).endswith("192.0.2.1"),
        }
        if sources:
            from .ch.native_json_metadata import (  # noqa: PLC0415 -- native JSON decoder metadata only.
                contains_json,
            )

            if any(contains_json(native) for native in sources.values()):
                result.update(_native_json_source_timezone_policy(selected_context))
        return result
    response_zone = None
    if any("dynamic" in native.lower() for native in (sources or {}).values()):
        response_zone = _bind_source_session_timezone(connection, source_query)
    return _capture_http(chain, sources, response_zone)


def _native_json_source_timezone_policy(context: Any) -> dict[str, Any]:
    from clickhouse_driver.columns.datetimecolumn import (  # noqa: PLC0415 -- same metadata selector used by the stock source decoder.
        get_localzone_name_compat,
    )

    local = get_localzone_name_compat()
    settings = getattr(context, "settings", {}) or {}
    getter = getattr(getattr(context, "server_info", None), "get_timezone", None)
    remote = getter() if callable(getter) else None
    system = bool(settings.get("use_client_time_zone", False)) or local == remote
    return {
        "native_json_naive_timezone": local if system else remote,
        "native_json_naive_timezone_mode": "system" if system else "pytz",
    }


def require_ch_codec_registry(
    driver: str,
    source_types: dict[str, str],
    target_types: dict[str, str],
    dynamic_types: dict[tuple[str, ...], tuple[str, ...]] | None = None,
    json_paths: dict[tuple[str, ...], dict[str, tuple[str, ...]]] | None = None,
) -> None:
    """Inspect used codec identities before invoking SDK metadata constructors."""
    from .ch.codec_registry import (  # noqa: PLC0415 -- selected SDK registry metadata.
        used_codec_registry_issue,
    )

    members = tuple(native for values in (dynamic_types or {}).values() for native in values)
    members += tuple(
        native
        for paths in (json_paths or {}).values()
        for values in paths.values()
        for native in values
    )
    for selected in (source_types, target_types):
        issue = used_codec_registry_issue(driver, selected.values(), dynamic_types=members)
        if issue:
            raise InvalidSqlInputError(issue)


def _bind_source_session_timezone(connection: Any, source_query: str | None) -> str | None:
    if not source_query:
        return None
    settings = parse_one(source_query, read="clickhouse").args.get("settings") or ()
    selected = next(
        (
            setting.expression
            for setting in settings
            if setting.this.name.casefold() == "session_timezone"
        ),
        None,
    )
    if selected is None:
        return None
    # HTTP response timezone applies to the one source QueryContext. Command
    # metadata avoids the extensible String row decoder and remains replay-safe
    # after a self-source table is replaced.
    expression = selected.sql(dialect="clickhouse")
    zone = connection.command(f"SELECT timezone() SETTINGS session_timezone = {expression}")
    if not isinstance(zone, str):
        message = "Cannot resolve source session timezone from ClickHouse metadata."
        raise InvalidSqlInputError(message)
    return zone


def _capture_http(
    chain: tuple[Any, ...], sources: dict[str, str] | None, response_zone: str | None
) -> dict[str, Any]:
    from clickhouse_connect.driver.query import (  # noqa: PLC0415 -- selected-backend or cycle-safe import.
        QueryContext,
    )
    from pytz import timezone as sdk_timezone  # noqa: PLC0415 -- selected SDK timezone semantics.

    context = None
    for client in chain:
        creator = getattr(client, "create_query_context", None)
        if callable(creator):
            context = creator(query="SELECT 1", as_pandas=False, streaming=True)
            break
    if context is None:
        # This is the selected SDK's own context, not hand-picked format defaults.
        context = QueryContext(query="SELECT 1", as_pandas=False, streaming=True)
    if response_zone is not None:
        zone = sdk_timezone(response_zone)
        # Match Client._check_tz_change: a response equal to server_tz leaves
        # normal query/column/tz_source precedence intact.
        context.set_response_tz(zone if zone != context.server_tz else None)
    result = _http_context_policy(context, sources)
    if sources:
        columns = {}
        for name, native in sources.items():
            context.start_column(name)
            columns[name] = _http_context_policy(context, {name: native})
        result["source_columns"] = columns
    return result


def _http_context_policy(context: Any, sources: dict[str, str] | None) -> dict[str, Any]:
    from clickhouse_connect.datatypes.container import (  # noqa: PLC0415 -- trusted SDK metadata.
        Tuple,
    )
    from clickhouse_connect.datatypes.registry import (  # noqa: PLC0415 -- installed SDK names only.
        type_map,
    )
    from clickhouse_connect.datatypes.string import (  # noqa: PLC0415 -- trusted SDK definitions, no registry constructors.
        FixedString,
        String,
    )

    from .ch.codec_registry import (  # noqa: PLC0415 -- trusted definitions without constructors.
        _http_original,
    )
    from .ch.native_json_metadata import (  # noqa: PLC0415 -- source declared JSON descendants only.
        contains_json,
    )

    string = String
    fixed = FixedString
    named = Tuple
    tuple_format = named.read_format(context)
    read_formats = {
        family: _http_original(native).read_format(context)
        for family, native in {
            "date": "Date",
            "date32": "Date32",
            "uuid": "UUID",
            "ipv4": "IPv4",
            "ipv6": "IPv6",
            "enum8": "Enum8",
            "enum16": "Enum16",
        }.items()
    }
    if any(
        contains_json(native) or "dynamic" in native.lower() for native in (sources or {}).values()
    ):
        read_formats["json"] = _http_original("JSON").read_format(context)
    result = {
        "driver": "http",
        "strings_as_bytes": string.read_format(context) == "bytes",
        "fixed_strings_as_bytes": fixed.read_format(context) != "string",
        "strings_encoding": _encoding_name(context.encoding or string.encoding or "utf-8"),
        "named_tuples_as_map": tuple_format not in {"tuple", "json"},
        "tuple_format": tuple_format,
        "read_formats": read_formats,
        "registered_formats": {
            name.lower(): original.read_format(context)
            for name in type_map
            if (original := _http_original(name)) is not None
        },
        "ipv6_mapped_as_ipv4": str(IPv6Address("::ffff:192.0.2.1")).endswith("192.0.2.1"),
        "ipv6_string_mapped_as_ipv4": "."
        in inet_ntop(AF_INET6, IPv6Address("::ffff:192.0.2.1").packed),
        "ipv6_compatible_as_ipv4": "." in inet_ntop(AF_INET6, IPv6Address("::192.0.2.1").packed),
    }
    if tuple_format == "json" or read_formats.get("json") == "string":
        from .ch.native_text_opaque import (  # noqa: PLC0415 -- selected serializer metadata only.
            source_json_serializer,
        )

        result["json_serializer"] = source_json_serializer()
    if any("dynamic" in native.lower() for native in (sources or {}).values()):
        read_formats["datetime"] = _http_original("DateTime").read_format(context)
        read_formats["datetime64"] = _http_original("DateTime64").read_format(context)
        result["dynamic_default_timezone"] = _timezone_name(context.active_tz(None))
        result["dynamic_tz_mode"] = getattr(context, "tz_mode", None)
        result["dynamic_utc_naive"] = context.active_tz(timezone.utc) is None
        result["dynamic_column_timezones"] = {
            name: _timezone_name(zone) for name, zone in (context.column_tzs or {}).items()
        }
    return result


def _timezone_name(zone: Any) -> str | None:
    return None if zone is None else getattr(zone, "key", getattr(zone, "zone", str(zone)))


def _capture_gp(
    _config: Any,
    connection: Any,
    _targets: Any,
    sources: Any,
    _source_query: str | None,
) -> dict[str, Any]:
    from .gp.native_source_decoders import (  # noqa: PLC0415 -- selected source decoder metadata.
        capture_source_decoders,
    )
    from .gp.native_text_encoding import (  # noqa: PLC0415 -- selected-backend or cycle-safe import.
        source_carrier_type,
    )

    types = {}
    oids: dict[str, int] = {}
    if any(source_carrier_type(source) is None for source in (sources or {}).values()):
        # Catalog OID/char fields also have effective libpq decoders.
        capture_source_decoders(connection, ("OID", '"char"'))
    for source in (sources or {}).values():
        if source_carrier_type(source) is None and source not in types:
            types[source] = _gp_decoder_metadata(connection, source, oid_cache=oids)
            if not types[source]:
                message = (
                    "Native source conversion cannot infer an arbitrary registered Greenplum "
                    "type decoder; expose a built-in source SQL type explicitly."
                )
                raise InvalidSqlInputError(message)
    decoders = capture_source_decoders(
        connection,
        (sources or {}).values(),
        type_oids=oids,
        policies=types,
    )
    return {"gp_types": types, "gp_source_decoders": decoders}


def _gp_decoder_metadata(
    connection: Any,
    source: str,
    *,
    oid_cache: dict[str, int] | None = None,
) -> dict[str, Any]:
    from psycopg2 import extensions  # noqa: PLC0415 -- inspect only the selected backend codec.

    from .execution_outcome import (  # noqa: PLC0415 -- selected-backend or cycle-safe import.
        close_cursor,
    )
    from .gp.source_float_wire import (  # noqa: PLC0415 -- selected-backend or cycle-safe import.
        _native_float_kind,
    )

    cursor = connection.cursor()
    try:
        if source.isdecimal():
            oid = int(source)
        else:
            cursor.execute("SELECT %s::regtype::oid", (source,))
            row = cursor.fetchone()
            if row is None or len(row) != 1:
                message = "Cannot resolve source decoder metadata for native text encoding."
                raise InvalidSqlInputError(message)
            oid = int(row[0])
        if oid_cache is not None:
            oid_cache[source] = oid
        kind = _native_float_kind(connection, oid)
        if kind is not None:
            native = "REAL" if kind[0] == _FLOAT32_BYTES else "DOUBLE PRECISION"
            return {"resolved_type": native + ("[]" if kind[1] is not None else "")}
        # Unknown OIDs use libpq text unless a caller registered a custom caster.
        # Such custom output cannot be inferred from type names or source values.
        registries = (
            extensions.string_types,
            getattr(cursor, "string_types", None),
            getattr(connection, "string_types", None),
        )
        if any(isinstance(registry, Mapping) and oid in registry for registry in registries):
            return {}
        return {"raw_text": True}
    finally:
        close_cursor(cursor, backend="gp")


_CAPTURERS = {"ch": _capture_ch, "gp": _capture_gp}
