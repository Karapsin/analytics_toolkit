"""Reproduce an old decoded HTTP JSON replay entirely inside ClickHouse.

Ordinary JSON is serialized here, without tagged fallback envelopes. This path
is selected only when the old operation decoded and replayed source rows. The
metadata-proven raw INSERT SELECT lane deliberately retains server values.
"""

from __future__ import annotations

from functools import partial
from typing import TYPE_CHECKING, Any
from urllib.parse import unquote

from sqlglot import exp, parse_one

from analytics_toolkit.sql.backends.type_resolution import integer_domain, parse_native_type
from analytics_toolkit.sql.connection.errors import InvalidSqlInputError

from .native_json_paths import bind_carrier, path_collision_guard
from .native_legacy_json import legacy_field_name
from .native_text_float_repr import python_float_text_expression
from .native_text_read_formats import effective_source_carrier, selected_source_context

if TYPE_CHECKING:
    from .native_text_opaque import OpaqueEncoder


def capture_target_string_metadata(
    driver: str, connection: Any = None, config: Any = None
) -> dict[str, str]:
    """Freeze the independently selected destination String writer's codec."""
    if driver != "native":
        return {"target_driver": driver, "target_strings_encoding": "utf-8"}
    settings = _native_writer_settings(connection, config)
    return {
        "target_driver": driver,
        "target_strings_encoding": str(settings.get("strings_encoding", "utf-8")),
    }


def _native_writer_settings(connection: Any, config: Any) -> dict[str, Any]:
    from .client_validation import _native_client_chain  # noqa: PLC0415 -- writer context only.
    from .native_client_policy import native_client_defaults  # noqa: PLC0415

    settings = dict(getattr(config, "settings", None) or {})
    for client in _native_client_chain(connection):
        defaults = native_client_defaults(client)
        if defaults is not None:
            settings.update(defaults[0])
        else:
            context = getattr(client, "context", None)
            settings.update(getattr(context, "client_settings", None) or {})
    return settings


def capture_json_writer_metadata(
    driver: str, connection: Any = None, config: Any = None
) -> dict[str, str]:
    """Read the selected standard SDK writer policy without rows or callbacks."""
    if driver == "native":
        settings = _native_writer_settings(connection, config)
        return {
            "json_writer_serializer": "native_v2",
            "json_writer_format": "native",
            "json_writer_encoding": str(settings.get("strings_encoding", "utf-8")),
        }
    from importlib import import_module  # noqa: PLC0415 -- optional SDK generation.

    from clickhouse_connect import json_impl  # noqa: PLC0415 -- standard serializer identities.

    try:
        dynamic = import_module("clickhouse_connect.datatypes.dynamic")
    except ImportError:
        return {"json_writer_serializer": "unsupported", "json_writer_format": "native"}
    from clickhouse_connect.datatypes.registry import get_from_name  # noqa: PLC0415
    from clickhouse_connect.driver.insert import InsertContext  # noqa: PLC0415

    function = dynamic.any_to_json
    serializers = json_impl._to_json  # noqa: SLF001 -- SDK identities, never serializer callbacks.
    serializer = next(
        (
            name
            for name, candidate in serializers.items()
            if candidate is not None and function is candidate
        ),
        "unsupported",
    )
    datatype = get_from_name("JSON")
    settings = dict(getattr(config, "settings", None) or {})
    context = InsertContext("_native_json_metadata", ["payload"], [datatype], settings=settings)
    context.start_column("payload")
    return {
        "json_writer_serializer": serializer,
        "json_writer_format": str(datatype.write_format(context)),
    }


def _literal(value: str) -> str:
    return "'" + value.replace("\\", "\\\\").replace("'", "\\'") + "'"


def _concat(*values: str) -> str:
    return "concat(" + ", ".join(values) + ")"


def _scalar(value: str, native: str, serializer: str, encoder: OpaqueEncoder) -> str | None:  # noqa: C901, PLR0911 -- decoded wrapper/container and scalar writer policies differ.
    if serializer == "native_v2":
        from .native_json_native_writer import (  # noqa: PLC0415 -- selected native writer contract.
            native_json_writer_leaf_sql,
        )

        return native_json_writer_leaf_sql(value, native, encoder=encoder)
    from .native_text_opaque import (  # noqa: PLC0415 -- codec dispatch cycle.
        _json_string,
        _json_value,
    )

    parsed = parse_native_type(native)
    if parsed.name in {"nullable", "lowcardinality"}:
        child = _scalar(f"assumeNotNull({value})", parsed.arguments[0], serializer, encoder)
        if child is None:
            return None
        # Numeric-string null finalizers run outside the Nullable wrapper.
        if effective_source_carrier(value, native, encoder.context) is None:
            return f"if(isNull({value}), 'null', {child})" if parsed.name == "nullable" else child
    if parsed.name == "array":
        variable = encoder.source_child(encoder.variable(), value, ("array",))
        child = _scalar(variable, parsed.arguments[0], serializer, encoder)
        return (
            None
            if child is None
            else f"concat('[', arrayStringConcat("
            f"arrayMap({variable} -> {child}, {value}), ','), ']')"
        )
    if parsed.base.name == "string":
        value = f"ifNull({value}, '')"
    view = effective_source_carrier(value, native, encoder.context)
    if view is not None:
        semantic, expression = view
        if parse_native_type(semantic).base.name == "string":
            # A numeric finalizer's str is already decoded Unicode. Applying
            # the physical String bytes/charset settings again changes it.
            def quote(bound: str) -> str:
                nullable = parse_native_type(semantic).name == "nullable"
                selected = f"assumeNotNull({bound})" if nullable else bound
                encoded = _json_string(selected, serializer, encoder)
                return f"if(isNull({bound}), 'null', {encoded})" if nullable else encoded

            return encoder.bind(expression, quote)
        if parse_native_type(semantic).name == "nullable":
            return f"if(isNull({expression}), 'null', toString(assumeNotNull({expression})))"
        return f"toString({expression})"
    name = parse_native_type(native).base.name
    if name in {"float32", "float64"}:
        floating = f"toFloat64({value})"
        finite = python_float_text_expression(floating)
        # The toolkit normalizer maps floating NaN to None before the SDK.
        nan = "null"
        positive = "null" if serializer == "orjson" else "Infinity"
        negative = "null" if serializer == "orjson" else "-Infinity"
        rendered = (
            f"multiIf(isNaN({floating}), {_literal(nan)}, "
            f"isInfinite({floating}), if({floating} < 0, {_literal(negative)}, "
            f"{_literal(positive)}), {finite})"
        )
        if encoder.context.get("_native_legacy_json_writer"):
            return (
                f"substring({rendered}, 1 + throwIf(isInfinite({floating}), "
                "'Legacy JSON rejects nonfinite numeric values'))"
            )
        return rendered
    # These primitive JSON carriers have stable shared/promoted SDK decoding.
    # The existing serializer models exact strings, bools and integer bounds.
    if name in {"string", "bool"} or integer_domain(native, backend="ch") is not None:
        return _json_value(value, native, serializer, encoder)
    return None


def _object_text(  # noqa: C901, PLR0913 -- typed/dynamic/legacy JSON paths have distinct codecs.
    value: str,
    members: dict[str, tuple[str, ...]],
    serializer: str,
    encoder: OpaqueEncoder,
    declared: dict[str, str] | None = None,
    *,
    legacy: bool = False,
) -> str:
    from .native_text_opaque import (  # noqa: PLC0415 -- existing metadata-key serializer.
        _json_literal,
    )

    trie: dict[str | None, Any] = {}
    for raw_path, types in members.items():
        node = trie
        for segment in [raw_path] if legacy else raw_path.split("."):
            key = unquote(segment) if encoder.context.get("driver") == "http" else segment
            node = node.setdefault(key, {})
        node.setdefault(None, []).append((raw_path, types))
    all_paths = (
        "[" + ", ".join(_literal(name) for name in members) + "]"
        if legacy
        else f"JSONAllPaths({value})"
    )

    def leaf(raw_path: str, types: tuple[str, ...]) -> str:
        if declared and raw_path in declared:
            physical = legacy_field_name(raw_path) if legacy else raw_path
            text = _scalar(
                f"getSubcolumn({value}, {_literal(physical)})",
                declared[raw_path],
                serializer,
                encoder,
            )
            if text is None:
                message = "Typed JSON replay requires explicit SQL conversion before writing."
                raise InvalidSqlInputError(message)
            return text
        selected = f"CAST(getSubcolumn({value}, {_literal(raw_path)}) AS Dynamic)"
        branches: list[str] = []
        for native in types:
            member = f"dynamicElement({selected}, {_literal(native)})"
            text = bind_carrier(
                member,
                encoder,
                partial(_scalar, native=native, serializer=serializer, encoder=encoder),
            )
            if text is None:
                message = (
                    "Decoded JSON replay has an unproved writer carrier; "
                    "use an explicit SQL conversion before writing."
                )
                raise InvalidSqlInputError(message)
            branches.extend(
                (f"dynamicType({selected}) = toTypeName(assumeNotNull({member}))", text)
            )
        return "multiIf(" + ", ".join([*branches, "'null'"]) + ")" if branches else "'null'"

    def render(node: dict[str | None, Any]) -> tuple[str, str]:
        fields: list[str] = []
        conditions: list[str] = []
        for name in sorted(key for key in node if key is not None):
            exists, child = render(node[name])
            pair = _concat(_json_literal(name, serializer), _literal(":"), child)
            fields.append(f"if({exists}, {pair}, '')")
            conditions.append(exists)
        body = "''"
        if fields:
            variable = encoder.variable()
            body = (
                f"arrayStringConcat(arrayFilter({variable} -> {variable} != '', "
                f"[{', '.join(fields)}]), ',')"
            )
        text = _concat(_literal("{"), body, _literal("}"))
        exists = "(" + " OR ".join(conditions) + ")" if conditions else "false"
        if None in node:
            checks = []
            for raw_path, types in node[None]:
                present = f"has({all_paths}, {_literal(raw_path)})"
                checks.append(f"toUInt8({present})")
                text = f"if({present}, {leaf(raw_path, types)}, {text})"
                exists = f"({present} OR {exists})"
            text = path_collision_guard(text, checks)
        return exists, text

    return render(trie)[1]


def _compile_json_replay_expression(
    column_sql: str,
    source_type: str,
    target_type: str,
    *,
    context: dict[str, Any] | None = None,
) -> str | None:
    """Return a decoded-replay JSON assignment; None means another lane."""
    if (
        not context
        or not context.get("native_decoded_replay")
        or context.get("driver") not in {"http", "native"}
        or parse_native_type(source_type).base.name not in {"json", "object"}
        or parse_native_type(target_type).base.name != parse_native_type(source_type).base.name
    ):
        return None
    from .native_text_encoding import _Encoder  # noqa: PLC0415 -- selected codec initialization.
    from .native_text_opaque import (  # noqa: PLC0415 -- source provenance initialization.
        source_path,
    )

    context = selected_source_context(column_sql, context)
    legacy = parse_native_type(source_type).base.name == "object"
    serializer = "python" if legacy else context.get("json_writer_serializer")
    if serializer not in {"orjson", "ujson", "python", "native_v2"}:
        message = "Decoded JSON replay requires frozen writer serializer metadata."
        raise InvalidSqlInputError(message)
    read_format = context.get("read_formats", {}).get(
        "json", context.get("registered_formats", {}).get("json", "native")
    )
    if context.get("driver") == "http" and (
        read_format == "string" or context.get("json_writer_format", "native") == "string"
    ):
        message = (
            "The selected JSON reader returns bytes rejected by the standard JSON insert path; "
            "use an explicit SQL conversion before writing."
        )
        raise InvalidSqlInputError(message)
    if legacy and not context.get("named_tuples_as_map", True):
        return (
            f"CAST(substring('{{}}', 1 + throwIf(length(toJSONString({column_sql})) > 0, "
            f"'Legacy Object decoder requires dictionary carriers')), {_literal(target_type)})"
        )
    path = tuple(context.get("_native_copy_path") or source_path(column_sql))
    inventory = context.get("json_paths", {})
    if path not in inventory:
        message = "Decoded JSON replay requires frozen JSON path/type metadata."
        raise InvalidSqlInputError(message)
    encoder = _Encoder({**context, **({"_native_legacy_json_writer": True} if legacy else {})})
    encoder.reserved.update(
        identifier.name.casefold()
        for identifier in parse_one(column_sql, read="clickhouse").find_all(exp.Identifier)
    )
    encoder.paths[column_sql] = path
    from .native_json_metadata import typed_json_paths  # noqa: PLC0415 -- declaration-only helper.

    text = _object_text(
        column_sql,
        inventory[path],
        str(serializer),
        encoder,
        (
            {name: types[0] for name, types in inventory[path].items()}
            if legacy
            else typed_json_paths(source_type)
        ),
        legacy=legacy,
    )
    converted = (
        f"CAST({text}, {_literal(target_type)})" if legacy else f"CAST({text} AS {target_type})"
    )
    expression = f"if(isNull({column_sql}), NULL, {converted})"
    return encoder.finish(expression)


def native_json_replay_expression(
    column_sql: str, source_type: str, target_type: str, *, context: dict[str, Any] | None = None
) -> str | None:
    """Return an exact replay expression or fail before writing at compiler bounds."""
    try:
        return _compile_json_replay_expression(
            column_sql, source_type, target_type, context=context
        )
    except RecursionError:
        message = (
            "Decoded JSON replay exceeds native SQL compilation depth; "
            "use an explicit SQL conversion before writing."
        )
        raise InvalidSqlInputError(message) from None
