"""Reproduce an old decoded HTTP JSON replay entirely inside ClickHouse.

Ordinary JSON is serialized here, without tagged fallback envelopes. This path
is selected only when the old operation decoded and replayed source rows. The
metadata-proven raw INSERT SELECT lane deliberately retains server values.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any
from urllib.parse import unquote

from sqlglot import exp, parse_one

from analytics_toolkit.sql.backends.type_resolution import parse_native_type
from analytics_toolkit.sql.connection.errors import InvalidSqlInputError

from .native_text_float_repr import python_float_text_expression
from .native_text_read_formats import effective_source_carrier, selected_source_context

if TYPE_CHECKING:
    from .native_text_opaque import OpaqueEncoder


def capture_json_writer_metadata(driver: str) -> dict[str, str]:
    """Read the selected standard SDK writer policy without rows or callbacks."""
    if driver == "native":
        return {"json_writer_serializer": "native_v2", "json_writer_format": "native"}
    from clickhouse_connect import json_impl  # noqa: PLC0415 -- standard serializer identities.
    from clickhouse_connect.datatypes import dynamic  # noqa: PLC0415 -- selected writer metadata.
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
    context = InsertContext("_native_json_metadata", ["payload"], [datatype])
    context.start_column("payload")
    return {
        "json_writer_serializer": serializer,
        "json_writer_format": str(datatype.write_format(context)),
    }


def _literal(value: str) -> str:
    return "'" + value.replace("\\", "\\\\").replace("'", "\\'") + "'"


def _concat(*values: str) -> str:
    return "concat(" + ", ".join(values) + ")"


def _scalar(value: str, native: str, serializer: str, encoder: OpaqueEncoder) -> str | None:
    if serializer == "native_v2":
        from .native_json_native_writer import (  # noqa: PLC0415 -- selected native writer contract.
            native_json_writer_leaf_sql,
        )

        return native_json_writer_leaf_sql(value, native, encoder=encoder)
    from .native_text_opaque import (  # noqa: PLC0415 -- codec dispatch cycle.
        _json_string,
        _json_value,
    )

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
        return _json_value(expression, semantic, serializer, encoder)
    name = parse_native_type(native).base.name
    if name in {"float32", "float64"}:
        floating = f"toFloat64({value})"
        finite = python_float_text_expression(floating)
        # The toolkit normalizer maps floating NaN to None before the SDK.
        nan = "null"
        positive = "null" if serializer == "orjson" else "Infinity"
        negative = "null" if serializer == "orjson" else "-Infinity"
        return (
            f"multiIf(isNaN({floating}), {_literal(nan)}, "
            f"isInfinite({floating}), if({floating} < 0, {_literal(negative)}, "
            f"{_literal(positive)}), {finite})"
        )
    # These primitive JSON carriers have stable shared/promoted SDK decoding.
    # The existing serializer models exact strings, bools and integer bounds.
    if name in {"string", "bool"} or name.startswith(("int", "uint")):
        return _json_value(value, native, serializer, encoder)
    return None


def _object_text(
    value: str, members: dict[str, tuple[str, ...]], serializer: str, encoder: OpaqueEncoder
) -> str:
    from .native_text_opaque import (  # noqa: PLC0415 -- existing metadata-key serializer.
        _json_literal,
    )

    trie: dict[str | None, Any] = {}
    for raw_path, types in members.items():
        node = trie
        for segment in raw_path.split("."):
            key = unquote(segment) if encoder.context.get("driver") == "http" else segment
            node = node.setdefault(key, {})
        node[None] = (raw_path, types)
    all_paths = f"JSONAllPaths({value})"

    def leaf(raw_path: str, types: tuple[str, ...]) -> str:
        selected = f"toDynamic(getSubcolumn({value}, {_literal(raw_path)}))"
        branches: list[str] = []
        for native in types:
            member = f"dynamicElement({selected}, {_literal(native)})"
            text = _scalar(member, native, serializer, encoder)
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
            raw_path, types = node[None]
            present = f"has({all_paths}, {_literal(raw_path)})"
            text = f"if({present}, {leaf(raw_path, types)}, {text})"
            exists = f"({present} OR {exists})"
        return exists, text

    return render(trie)[1]


def native_json_replay_expression(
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
        or parse_native_type(source_type).base.name != "json"
        or parse_native_type(target_type).base.name != "json"
    ):
        return None
    from .native_text_encoding import _Encoder  # noqa: PLC0415 -- selected codec initialization.
    from .native_text_opaque import (  # noqa: PLC0415 -- source provenance initialization.
        source_path,
    )

    context = selected_source_context(column_sql, context)
    serializer = context.get("json_writer_serializer")
    if serializer not in {"orjson", "ujson", "python", "native_v2"}:
        message = "Decoded JSON replay requires frozen writer serializer metadata."
        raise InvalidSqlInputError(message)
    read_format = context.get("read_formats", {}).get(
        "json", context.get("registered_formats", {}).get("json", "native")
    )
    if read_format == "string" and (
        serializer in {"orjson", "python"}
        or context.get("json_writer_format", "native") != "string"
    ):
        message = (
            "The selected JSON reader returns bytes rejected by the standard JSON insert path; "
            "use an explicit SQL conversion before writing."
        )
        raise InvalidSqlInputError(message)
    path = tuple(context.get("_native_copy_path") or source_path(column_sql))
    inventory = context.get("json_paths", {})
    if path not in inventory:
        message = "Decoded JSON replay requires frozen JSON path/type metadata."
        raise InvalidSqlInputError(message)
    encoder = _Encoder(context)
    encoder.reserved.update(
        identifier.name.casefold()
        for identifier in parse_one(column_sql, read="clickhouse").find_all(exp.Identifier)
    )
    encoder.paths[column_sql] = path
    text = _object_text(column_sql, inventory[path], str(serializer), encoder)
    expression = f"if(isNull({column_sql}), NULL, CAST({text} AS {target_type}))"
    return encoder.finish(expression)
