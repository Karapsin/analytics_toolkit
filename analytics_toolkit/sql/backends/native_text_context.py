"""Bind metadata-only native text encoding to the effective source decoder policy."""

from __future__ import annotations

import os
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
    target_config: Any = None,
    target_connection: Any = None,
) -> dict[str, Any] | None:
    """Inspect configured/effective codec metadata, never source rows or samples."""
    if config.backend not in {"gp", "ch"} and not any(
        parse_native_type(native).base.name in TEXT_COPY_TARGETS for native in target_types.values()
    ):
        return None
    capture = _CAPTURERS.get(config.backend)
    if capture is None:
        return None
    if cache.get("_native_raw_replay"):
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
    if config.backend == "ch" and source_types:
        _capture_source_type_metadata(actual, source_types)
    writer = _capture_writer_context(
        cache,
        config,
        actual,
        (source_types or {}, target_types),
        (
            target_config or config,
            target_connection if target_connection is not None else connection,
        ),
    )
    previous = cache.get("native_text_context")
    previous_source = (
        {
            key: value
            for key, value in previous.items()
            if not key.startswith(("json_writer_", "target_"))
        }
        if previous is not None
        else None
    )
    if previous_source is not None and _relevant_policy(
        previous_source, source_types, cache
    ) != _relevant_policy(actual, source_types, cache):
        message = "Source text encoding context differs from the native checkpoint."
        raise InvalidSqlInputError(message)
    if "native_writer_context" in cache and cache["native_writer_context"] != writer:
        message = "Destination JSON writer encoding context differs from the native checkpoint."
        raise InvalidSqlInputError(message)
    if writer:
        cache["native_writer_context"] = writer
    if config.backend == "ch" and source_types is not None:
        cache["native_text_source_types"] = dict(source_types)
    result = {**actual, **writer}
    cache["native_text_context"] = result
    return result


def _capture_source_type_metadata(actual: dict[str, Any], source_types: dict[str, str]) -> None:
    from .ch.native_json_metadata import declared_json_paths  # noqa: PLC0415

    declared = {path: types for path, types in declared_json_paths(source_types).items() if types}
    if declared:
        actual["json_declared_types"] = declared
    zones = _canonical_source_zones(actual, source_types, {})
    if zones:
        from .ch.native_json_timezone_descriptor import (  # noqa: PLC0415 -- optional backend metadata or import cycle.
            canonical_timezone_rule_identity,
        )

        actual["canonical_timezone_rules"] = {
            zone: canonical_timezone_rule_identity(zone) for zone in sorted(zones)
        }


def _capture_writer_context(
    cache: dict[str, Any],
    config: Any,
    actual: dict[str, Any],
    schemas: tuple[dict[str, str], dict[str, str]],
    destination: tuple[Any, Any],
) -> dict[str, Any]:
    writer: dict[str, Any] = {}
    if config.backend != "ch" or not cache.get("native_decoded_replay"):
        return writer
    source_types, target_types = schemas
    selected_config, connection = destination
    from .ch.native_json_replay import (  # noqa: PLC0415 -- only historical decoded JSON writers need this receipt.
        capture_json_writer_metadata,
    )
    from .ch.native_json_replay_scope import (  # noqa: PLC0415 -- metadata-only paired schema selection.
        replay_json_columns,
    )

    if replay_json_columns(source_types, target_types, actual):
        writer = capture_json_writer_metadata(
            selected_config.driver,
            connection=connection,
            config=selected_config,
        )
    if any(
        parse_native_type(native).base.name in TEXT_COPY_TARGETS | {"fixedstring"}
        for native in target_types.values()
    ):
        from .ch.native_json_replay import capture_target_string_metadata  # noqa: PLC0415

        writer.update(
            capture_target_string_metadata(
                selected_config.driver,
                connection=connection,
                config=selected_config,
            )
        )
    for key in ("target_strings_encoding", "json_writer_encoding"):
        if key in writer:
            writer[key] = _encoding_name(writer[key])
    target_settings = getattr(selected_config, "settings", None) or {}
    if "max_query_size" in target_settings:
        writer["target_max_query_size"] = int(target_settings["max_query_size"])
    return writer


def _declared_zones(native: str) -> set[str]:
    from .ch.storage_types import logical_storage_type  # noqa: PLC0415
    from .nested_types import nested_descriptor  # noqa: PLC0415

    base = parse_native_type(logical_storage_type(native)).base
    result: set[str] = set()
    if base.name in {"datetime", "datetime64"} and len(base.arguments) > (
        base.name == "datetime64"
    ):
        result.add(str(parse_one(base.arguments[-1], read="clickhouse").this))
    children = (
        base.arguments
        if base.name == "variant"
        else tuple(child for _name, child in nested_descriptor(base.original)[1])
    )
    for child in children:
        result.update(_declared_zones(child))
    return result


def _context_zones(policy: dict[str, Any]) -> set[str]:
    zones = {policy.get("native_json_naive_timezone"), policy.get("dynamic_default_timezone")}
    zones.update(policy.get("dynamic_column_timezones", {}).values())
    for child in policy.get("source_columns", {}).values():
        zones.update(_context_zones(child))
    return {str(zone) for zone in zones if zone and not str(zone).startswith(("+", "-"))}


def _canonical_source_zones(
    policy: dict[str, Any], sources: dict[str, str], cache: dict[str, Any]
) -> set[str]:
    if not any(
        _type_names(native) & {"json", "object", "dynamic", "variant"}
        for native in sources.values()
    ):
        return set()
    types = list(sources.values())
    types.extend(
        native for values in cache.get("native_dynamic_types", {}).values() for native in values
    )
    types.extend(
        native
        for fields in cache.get("native_json_paths", {}).values()
        for values in fields.values()
        for native in values
    )
    types.extend(
        native
        for fields in policy.get("json_declared_types", {}).values()
        for native in fields.values()
    )
    zones = _context_zones(policy)
    for native in types:
        zones.update(_declared_zones(native))
    return {zone for zone in zones if not zone.startswith(("+", "-"))}


def _type_names(native: str) -> set[str]:
    from .ch.storage_types import logical_storage_type  # noqa: PLC0415
    from .nested_types import nested_descriptor  # noqa: PLC0415

    base = parse_native_type(logical_storage_type(native)).base
    result = {base.name}
    children = (
        base.arguments
        if base.name == "variant"
        else tuple(child for _name, child in nested_descriptor(base.original)[1])
    )
    for child in children:
        result.update(_type_names(child))
    return result


def _relevant_policy(
    policy: dict[str, Any], sources: dict[str, str] | None, cache: dict[str, Any]
) -> dict[str, Any]:
    if sources is None or policy.get("driver") != "http":
        return policy
    types = list(sources.values())
    types.extend(
        native for values in cache.get("native_dynamic_types", {}).values() for native in values
    )
    types.extend(
        native
        for fields in cache.get("native_json_paths", {}).values()
        for values in fields.values()
        for native in values
    )
    used = set().union(*(_type_names(native) for native in types)) if types else set()
    result = dict(policy)
    for key in ("registered_formats", "read_formats"):
        result[key] = {name: value for name, value in policy.get(key, {}).items() if name in used}
    if "tuple" not in used:
        result.pop("tuple_format", None)
        result.pop("named_tuples_as_map", None)
    if not used & {"json", "object", "tuple"}:
        result.pop("json_serializer", None)
    if "source_columns" in policy:
        result["source_columns"] = {
            name: _relevant_policy(value, {name: sources[name]}, cache)
            for name, value in policy["source_columns"].items()
            if name in sources
        }
    return result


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
            "native_source_session",
            "native_text_source_types",
        )
    ):
        return context
    resolved = dict(context or {})
    for cache_key, context_key in (
        ("native_dynamic_types", "dynamic_types"),
        ("native_preencoded_text", "preencoded_text"),
        ("native_json_paths", "json_paths"),
        ("native_text_scopes", "text_conversion_paths"),
        ("native_decoded_replay", "native_decoded_replay"),
        ("native_source_session", "gp_session"),
    ):
        if cache_key in cache:
            resolved[context_key] = cache[cache_key]
    _resolve_discovered_context(resolved, cache)
    return resolved


def _resolve_discovered_context(resolved: dict[str, Any], cache: dict[str, Any]) -> None:
    source_types = cache.get("native_text_source_types")
    if source_types:
        from .ch.native_json_metadata import (  # noqa: PLC0415 -- optional backend metadata or import cycle.
            declared_json_paths,
        )

        declared = {
            path: types
            for path, types in declared_json_paths(
                source_types, dynamic_types=cache.get("native_dynamic_types")
            ).items()
            if types
        }
        if declared:
            resolved["json_declared_types"] = declared
        zones = _canonical_source_zones(resolved, source_types, cache)
        if zones:
            from .ch.native_json_timezone_descriptor import (  # noqa: PLC0415 -- optional backend metadata or import cycle.
                canonical_timezone_rule_identity,
            )

            rules = {zone: canonical_timezone_rule_identity(zone) for zone in sorted(zones)}
            previous = cache.get("native_canonical_timezone_rules", {})
            if any(
                zone in rules and rules[zone] != identity for zone, identity in previous.items()
            ):
                message = (
                    "Canonical timezone rules differ from the native checkpoint; "
                    "use explicit SQL conversion."
                )
                raise InvalidSqlInputError(message)
            cache["native_canonical_timezone_rules"] = {**previous, **rules}
            resolved["canonical_timezone_rules"] = cache["native_canonical_timezone_rules"]


def _ch_policy_settings(
    config: Any, chain: tuple[Any, ...]
) -> tuple[dict[str, Any], dict[str, Any], Any, bool]:
    client_settings: dict[str, Any] = {}
    server_settings = dict(config.settings or {})
    selected_context = None
    native_defaults_seen = False
    for client in reversed(chain):
        attributes = vars(client) if hasattr(client, "__dict__") else {}
        defaults = None
        if config.driver == "native":
            from .ch.native_client_policy import native_client_defaults  # noqa: PLC0415

            defaults = native_client_defaults(client)
        if defaults is not None:
            client_settings, server_settings = defaults
            native_defaults_seen = True
        else:
            settings = attributes.get("client_settings")
            if isinstance(settings, Mapping):
                client_settings.update(settings)
        context = attributes.get("context")
        if context is None:
            native_connection = attributes.get("connection")
            context = getattr(native_connection, "context", None)
        if context is not None:
            selected_context = context
            if defaults is None:
                client_settings.update(getattr(context, "client_settings", {}) or {})
                server_settings.update(getattr(context, "settings", {}) or {})
    return client_settings, server_settings, selected_context, native_defaults_seen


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
    chain = tuple(_native_client_chain(connection))
    client_settings, server_settings, selected_context, native_defaults_seen = _ch_policy_settings(
        config, chain
    )
    needs_temporal_policy = any(
        bool(_type_names(native) & {"dynamic", "variant", "json", "object"})
        for native in (sources or {}).values()
    )
    response_zone = (
        _bind_source_session_timezone(connection, source_query, driver=driver)
        if needs_temporal_policy
        else None
    )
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
        if "max_query_size" in server_settings:
            result["max_query_size"] = int(server_settings["max_query_size"])
        if sources:
            from .ch.native_json_metadata import (  # noqa: PLC0415 -- native JSON decoder metadata only.
                contains_json,
            )

            if any(contains_json(native) for native in sources.values()):
                result.update(
                    _native_json_source_timezone_policy(
                        selected_context,
                        response_zone,
                        effective_settings=server_settings if native_defaults_seen else None,
                    )
                )
        return result
    return _capture_http(chain, sources, response_zone)


def _native_json_source_timezone_policy(
    context: Any,
    response_zone: str | None = None,
    *,
    effective_settings: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    from clickhouse_driver.columns.datetimecolumn import (  # noqa: PLC0415 -- stock source timezone selector.
        get_localzone_name_compat,
    )

    from .ch.native_text_timestamps import (  # noqa: PLC0415 -- optional backend metadata or import cycle.
        native_json_timestamp_domain,
    )

    configured = os.environ.get("TZ", "")
    local = (
        configured[1:] if configured.startswith(":") else configured
    ) or get_localzone_name_compat()
    if local.startswith("right/"):
        message = (
            "Exact native JSON conversion cannot use a leap-second system timezone; "
            "use explicit SQL conversion."
        )
        raise InvalidSqlInputError(message)
    settings = (
        effective_settings
        if effective_settings is not None
        else getattr(context, "settings", {}) or {}
    )
    getter = getattr(getattr(context, "server_info", None), "get_timezone", None)
    remote = response_zone if response_zone is not None else getter() if callable(getter) else None
    system = bool(settings.get("use_client_time_zone", False)) or local == remote
    minimum, maximum = native_json_timestamp_domain(system=system)
    aware_minimum, aware_maximum = native_json_timestamp_domain(system=False)
    return {
        "native_json_naive_timezone": local if system else remote,
        "native_json_naive_timezone_mode": "system" if system else "pytz",
        "native_json_timestamp_min_seconds": minimum,
        "native_json_timestamp_max_seconds": maximum,
        "native_json_timestamp_aware_min_seconds": aware_minimum,
        "native_json_timestamp_aware_max_seconds": aware_maximum,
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


def _bind_source_session_timezone(
    connection: Any, source_query: str | None, *, driver: str
) -> str | None:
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
    from .ch.codec_registry import (  # noqa: PLC0415 -- optional backend metadata or import cycle.
        used_codec_registry_issue,
    )

    if driver == "native":
        issue = used_codec_registry_issue(driver, ("String",))
        if issue is not None:
            raise InvalidSqlInputError(issue)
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

    from .ch.native_http_timezone import resolve_http_timezone  # noqa: PLC0415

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
        zone = resolve_http_timezone(response_zone)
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
    needs_temporal_policy = any(
        bool(_type_names(native) & {"dynamic", "variant"}) for native in (sources or {}).values()
    )
    if any(contains_json(native) for native in (sources or {}).values()) or needs_temporal_policy:
        from .ch.native_json_metadata import shared_json_date_supported  # noqa: PLC0415

        read_formats["json"] = _http_original("JSON").read_format(context)
        shared_date = shared_json_date_supported()
    else:
        shared_date = None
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
    settings = getattr(context, "settings", None) or {}
    if "max_query_size" in settings:
        result["max_query_size"] = int(settings["max_query_size"])
    if shared_date is not None:
        result["json_shared_date"] = shared_date
    if tuple_format == "json" or read_formats.get("json") == "string":
        from .ch.native_text_opaque import (  # noqa: PLC0415 -- selected serializer metadata only.
            source_json_serializer,
        )

        result["json_serializer"] = source_json_serializer()
    if needs_temporal_policy:
        from .ch.native_http_timezone import http_timezone_metadata  # noqa: PLC0415

        result.update(http_timezone_metadata(context, _active_timezone(context, None)))
        read_formats["datetime"] = _http_original("DateTime").read_format(context)
        read_formats["datetime64"] = _http_original("DateTime64").read_format(context)
        result["dynamic_default_timezone"] = _timezone_name(_active_timezone(context, None))
        result["dynamic_tz_mode"] = getattr(context, "tz_mode", None)
        result["dynamic_utc_naive"] = _active_timezone(context, timezone.utc) is None
        result["dynamic_column_timezones"] = {
            name: _timezone_name(zone) for name, zone in (context.column_tzs or {}).items()
        }
    return result


def _active_timezone(context: Any, zone: Any) -> Any:
    active = context.active_tz
    return active(zone) if callable(active) else active or zone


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
    from .gp.native_text_session import (  # noqa: PLC0415 -- optional backend metadata or import cycle.
        capture_native_session,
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
    result: dict[str, Any] = {"gp_types": types, "gp_source_decoders": decoders}
    session = capture_native_session(connection, (sources or {}).values(), policies=types)
    if session:
        result["gp_session"] = session
    return result


def _gp_decoder_metadata(
    connection: Any,
    source: str,
    *,
    oid_cache: dict[str, int] | None = None,
) -> dict[str, Any]:
    from .execution_outcome import (  # noqa: PLC0415 -- selected-backend or cycle-safe import.
        close_cursor,
    )
    from .gp.native_source_decoders import (  # noqa: PLC0415 -- optional backend metadata or import cycle.
        source_decoder_is_standard,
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
        if not source_decoder_is_standard(connection, cursor, oid):
            return {}
        return {"raw_text": True}
    finally:
        close_cursor(cursor, backend="gp")


_CAPTURERS = {"ch": _capture_ch, "gp": _capture_gp}
