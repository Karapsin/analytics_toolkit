"""Render exact source text in ClickHouse without returning row payloads to Python.

The JSON tree matches ``exact_values.encode_value`` after the connection-local
exact CH source codecs. JSON strings are escaped explicitly: ClickHouse's JSON
writer also escapes slashes/U+2028, unlike the toolkit's ensure_ascii=False codec.
"""

from __future__ import annotations

import json
import socket
from contextlib import suppress
from dataclasses import dataclass, field
from ipaddress import IPv6Address
from typing import TYPE_CHECKING, Any, Tuple

from sqlglot import exp, parse_one

from analytics_toolkit.sql.backends.nested_types import nested_descriptor
from analytics_toolkit.sql.backends.type_resolution import NativeType, parse_native_type

from .native_source_carrier import stored_string_sql
from .native_text_key_context import (
    key_hashable_condition,
    key_identity_expression,
    key_nan_condition,
)
from .native_text_opaque import (
    opaque_node_expression,
    opaque_top_expression,
    raw_http_geo_expression,
    source_path,
)
from .native_text_read_formats import (
    numeric_format_node_expression,
    numeric_format_top_expression,
    selected_source_context,
)
from .storage_types import logical_storage_type

if TYPE_CHECKING:
    from collections.abc import Callable

_TupleField = Tuple[str, str]
_DECIMAL_FIXED_EXPONENT_LIMIT = 6
_MAP_FIELD_COUNT = 2


class _UnsupportedTextTypeError(ValueError):
    pass


def _literal(value: str) -> str:
    escaped = value.replace("\\", "\\\\").replace("'", "\\'")
    for character, replacement in (("\0", "\\0"), ("\n", "\\n"), ("\r", "\\r"), ("\t", "\\t")):
        escaped = escaped.replace(character, replacement)
    return "'" + escaped + "'"


def _concat(*parts: str) -> str:
    return "concat(" + ", ".join(parts) + ")"


@dataclass
class _Encoder:
    context: dict[str, Any] = field(default_factory=dict)
    sequence: int = 0
    paths: dict[str, tuple[Any, ...]] = field(default_factory=dict)
    reserved: set[str] = field(default_factory=set)
    constants: dict[str, str] = field(default_factory=dict)

    def source_child(self, expression: str, parent: str, token: tuple[Any, ...] = ()) -> str:
        path = self.paths.get(parent)
        if path is not None:
            self.paths[expression] = (*path, *token)
        return expression

    def variable(self) -> str:
        self.sequence += 1
        while f"_atk_text_{self.sequence}" in self.reserved:
            self.sequence += 1
        variable = f"_atk_text_{self.sequence}"
        self.reserved.add(variable)
        return variable

    def constant(self, literal_sql: str) -> str:
        """Bind one literal-only metadata value once across the compiled root."""
        if literal_sql not in self.constants:
            self.constants[literal_sql] = self.variable()
        return self.constants[literal_sql]

    def finish(self, expression: str) -> str:
        """Supply shared metadata outside every data-dependent expression."""
        for literal, variable in reversed(tuple(self.constants.items())):
            expression = f"arrayElement(arrayMap({variable} -> {expression}, [{literal}]), 1)"
        return expression

    def bind(self, expression: str, body: Callable[[str], str]) -> str:
        variable = self.variable()
        return f"arrayElement(arrayMap({variable} -> {body(variable)}, [{expression}]), 1)"

    def quote(self, expression: str) -> str:
        char = self.variable()
        ordinal = f"reinterpretAsUInt8({char})"
        escaped = (
            "multiIf("
            + ", ".join(
                [
                    f"{char} = {_literal(chr(34))}",
                    _literal('\\"'),
                    f"{char} = {_literal(chr(92))}",
                    _literal("\\\\"),
                    f"{ordinal} = 8",
                    _literal("\\b"),
                    f"{ordinal} = 9",
                    _literal("\\t"),
                    f"{ordinal} = 10",
                    _literal("\\n"),
                    f"{ordinal} = 12",
                    _literal("\\f"),
                    f"{ordinal} = 13",
                    _literal("\\r"),
                    f"{ordinal} < 32",
                    _concat(_literal("\\u00"), f"leftPad(lower(hex({ordinal})), 2, '0')"),
                    char,
                ]
            )
            + ")"
        )
        index = self.variable()
        chars = (
            f"arrayMap({index} -> substringUTF8({expression}, {index}, 1), "
            f"range(1, lengthUTF8({expression}) + 1))"
        )
        body = f"arrayStringConcat(arrayMap({char} -> {escaped}, {chars}), '')"
        return _concat(_literal('"'), body, _literal('"'))

    def tag(self, name: str, *values: str) -> str:
        parts = [_literal("[" + json.dumps(name, ensure_ascii=False))]
        for value in values:
            parts.extend((_literal(","), value))
        parts.append(_literal("]"))
        return _concat(*parts)

    def float_hex(self, expression: str) -> str:
        return self.bind(f"reinterpretAsUInt64(toFloat64({expression}))", self._float_bits)

    def _float_bits(self, bits: str) -> str:
        sign = f"if(bitShiftRight({bits}, 63) != 0, '-', '')"
        exponent = f"toInt32(bitAnd(bitShiftRight({bits}, 52), 2047))"
        mantissa = f"bitAnd({bits}, 4503599627370495)"
        fraction = f"leftPad(right(lower(hex({mantissa})), 13), 13, '0')"
        power = f"({exponent} - 1023)"
        normal = _concat(
            sign,
            _literal("0x1."),
            fraction,
            _literal("p"),
            f"if({power} >= 0, '+', '')",
            f"toString({power})",
        )
        small = _concat(sign, _literal("0x0."), fraction, _literal("p-1022"))
        zero = _concat(sign, _literal("0x0.0p+0"))
        infinity = _concat(sign, _literal("inf"))
        return (
            f"multiIf({exponent} = 2047, {infinity}, "
            f"{exponent} = 0 AND {mantissa} = 0, {zero}, "
            f"{exponent} = 0, {small}, {normal})"
        )

    def float_node(self, expression: str) -> str:
        bits = f"leftPad(lower(hex(reinterpretAsUInt64(toFloat64({expression})))), 16, '0')"
        native_nan = self.tag("native_float_nan", self.quote(bits))
        ordinary = self.tag("float", self.quote(self.float_hex(expression)))
        return f"if(isNaN({expression}), {native_nan}, {ordinary})"

    def string(self, expression: str, *, node: bool, fixed: bool = False) -> str:
        expression = stored_string_sql(expression, fixed=fixed)
        driver = self.context.get("driver", "native")
        settings = self.context.get("client_settings", {})
        bytes_mode = self.context.get("strings_as_bytes", settings.get("strings_as_bytes", False))
        if fixed:
            bytes_mode = self.context.get("fixed_strings_as_bytes", driver == "http" or bytes_mode)
        encoding = self.context.get(
            "strings_encoding", settings.get("strings_encoding", "utf-8")
        ).lower()
        if encoding not in {"utf8", "utf-8", "ascii", "us-ascii", "cp1251"} and not bytes_mode:
            raise _UnsupportedTextTypeError("String encoding " + encoding)
        if bytes_mode:
            encoded = f"base64Encode({expression})"
            return self.tag("bytes", self.quote(encoded)) if node else expression
        text = expression
        if fixed:
            text = f"replaceRegexpOne({text}, {_literal(chr(0) + '+$')}, '')"
        if encoding == "cp1251":
            valid = f"position({text}, unhex('98')) = 0"
            decoded = f"convertCharset(if({valid}, {text}, ''), 'Windows-1251', 'UTF-8')"
            if not node and driver == "native" and "target_driver" not in self.context:
                # Same alias uses the same source/target codec. The valid
                # CP1251 decode+encode is a byte identity; invalid input keeps
                # its raw bytes through ResolvedColumn's native_bytes path.
                return f"if({valid}, {text}, {expression})"
            text = decoded
        else:
            predicate = "isASCII" if encoding in {"ascii", "us-ascii"} else "isValidUTF8"
            valid = f"{predicate}({text})"
        text = f"if({valid}, {text}, '')"
        if driver == "http":
            decoded = f"if({valid}, {text}, lower(hex({expression})))"
            return (
                self.tag("str", self.quote(decoded))
                if node
                else self._encode_unicode_output(decoded)
            )
        if node:
            ordinary = self.tag("str", self.quote(text))
            binary = self.tag("bytes", self.quote(f"base64Encode({expression})"))
            return f"if({valid}, {ordinary}, {binary})"
        return f"if({valid}, {self._encode_unicode_output(text)}, {expression})"

    def encode_output(self, expression: str, source_type: str) -> str:
        if parse_native_type(logical_storage_type(source_type)).base.name in {
            "string",
            "fixedstring",
        }:
            return expression
        return self._encode_unicode_output(expression)

    def _encode_unicode_output(self, expression: str) -> str:
        encoding = self.context.get(
            "target_strings_encoding",
            self.context.get(
                "strings_encoding",
                self.context.get("client_settings", {}).get("strings_encoding", "utf-8"),
            ),
        ).lower()
        driver = self.context.get("target_driver", self.context.get("driver", "native"))
        if driver != "native" or encoding in {"utf-8", "utf8"}:
            return expression
        if encoding == "cp1251":
            return self.bind(expression, self._encode_cp1251)
        if encoding in {"ascii", "us-ascii"}:
            return (
                f"substring({expression}, 1 + throwIf(NOT isASCII({expression}), "
                "'Native String target codec cannot encode the exact source text'))"
            )
        raise _UnsupportedTextTypeError("Target String encoding " + encoding)

    def _encode_cp1251(self, text: str) -> str:
        encoded = f"convertCharset({text}, 'UTF-8', 'Windows-1251')"
        roundtrip = f"convertCharset({encoded}, 'Windows-1251', 'UTF-8')"
        return (
            f"substring({encoded}, 1 + throwIf({roundtrip} != {text} "
            f"OR position({encoded}, unhex('98')) != 0, "
            "'Native String target codec cannot encode the exact source text'))"
        )

    def decimal(self, expression: str, parsed: NativeType, *, scientific: bool) -> str:
        scale = _decimal_scale(parsed)
        fixed = f"toDecimalString({expression}, {scale})"
        if self.context.get("driver", "native") == "native" and scale:
            fixed = (
                f"replaceRegexpOne(replaceRegexpOne({fixed}, '0+$', ''), "
                f"{_literal(chr(92) + '.$')}, '')"
            )
        if not scientific or scale <= _DECIMAL_FIXED_EXPONENT_LIMIT:
            return fixed
        return self.bind(fixed, self._decimal_scientific)

    def _decimal_scientific(self, fixed: str) -> str:
        negative = f"substring({fixed}, 1, 1) = '-'"
        unsigned = f"if({negative}, substring({fixed}, 2), {fixed})"
        fraction = f"substring({unsigned}, 3)"
        digits = f"replaceRegexpOne({fraction}, '^0+', '')"
        leading = f"(length({fraction}) - length({digits}))"
        mantissa = _concat(
            f"substring({digits}, 1, 1)",
            f"if(length({digits}) > 1, concat('.', substring({digits}, 2)), '')",
        )
        nonzero = _concat(
            f"if({negative}, '-', '')", mantissa, _literal("E-"), f"toString({leading} + 1)"
        )
        zero = _concat(_literal("0E-"), f"toString(length({fraction}))")
        encoded = f"if(length({digits}) = 0, {zero}, {nonzero})"
        return f"if(substring({unsigned}, 1, 8) = '0.000000', {encoded}, {fixed})"

    def array(self, expression: str, inner: str, depth: int) -> str:
        item = self.variable()
        self.source_child(item, expression, ("array",))
        nodes = (
            f"arrayStringConcat(arrayMap({item} -> "
            f"{self.node(item, inner, depth + 1)}, {expression}), ',')"
        )
        return self.tag("array", _concat(_literal("["), nodes, _literal("]")))

    def tuple(self, expression: str, fields: list[tuple[str, str]], depth: int) -> str:
        nodes = [
            self.node(
                self.source_child(
                    f"tupleElement({expression}, {index + 1})", expression, ("tuple", index + 1)
                ),
                native,
                depth + 1,
            )
            for index, (_, native) in enumerate(fields)
        ]
        return self.tag(
            "tuple",
            _concat(
                _literal("["),
                *(part for value in nodes[:-1] for part in (value, _literal(","))),
                *(nodes[-1:] or []),
                _literal("]"),
            ),
        )

    def map(self, expression: str, key_type: str, value_type: str, depth: int) -> str:
        key, value = self.variable(), self.variable()
        self.source_child(key, expression, ("mapkey",))
        self.source_child(value, expression, ("mapvalue",))
        pair = _concat(
            _literal("["),
            self.node(key, key_type, depth + 1),
            _literal(","),
            self.node(value, value_type, depth + 1),
            _literal("]"),
        )
        pairs = (
            f"arrayStringConcat(arrayMap(({key}, {value}) -> {pair}, "
            f"mapKeys({expression}), mapValues({expression})), ',')"
        )
        contents = _concat(_literal("["), pairs, _literal("]"))
        keys = f"mapKeys({expression})"
        key_name = self.variable()
        self.source_child(key_name, expression, ("mapkey",))
        nan = key_nan_condition(key_name, key_type, self)
        hashable = key_hashable_condition(key_name, key_type, self)
        if nan is None or hashable is None:
            message = "Map key source metadata"
            raise _UnsupportedTextTypeError(message)
        filtered = f"arrayFilter({key_name} -> NOT ({nan}), {keys})"
        decoded = (
            f"arrayMap({key_name} -> "
            f"{self.equality_node(key_name, key_type, depth + 1)}, {filtered})"
        )
        unique = (
            f"arrayAll({key_name} -> {hashable}, {keys}) AND arrayUniq({decoded}) "
            f"+ arrayCount({key_name} -> {nan}, {keys}) = length({keys})"
        )
        return f"if({unique}, {self.tag('map', contents)}, {self.tag('map_pairs', contents)})"

    def equality_node(self, expression: str, native: str, depth: int) -> str:
        identity = key_identity_expression(expression, native, self, depth=depth)
        if identity is None:
            message = "Map key source metadata"
            raise _UnsupportedTextTypeError(message)
        return identity

    def ticks(self, expression: str, name: str) -> str:
        return (
            f"reinterpret({expression}, 'Int64')"
            if name == "datetime64"
            else f"toInt64(toUInt32({expression}))"
        )

    def node(  # noqa: C901, PLR0911, PLR0912 -- ordered native scalar/container grammar.
        self, expression: str, native: str, depth: int = 0
    ) -> str:
        formatted = numeric_format_node_expression(expression, native, encoder=self)
        if formatted is not None:
            return formatted
        geo = raw_http_geo_expression(
            expression, native, encoder=self, source_label=None, depth=depth
        )
        if geo is not None:
            return geo
        parsed = parse_native_type(native)
        containers = {"array", "tuple", "map", "nullable", "lowcardinality"}
        logical = native if parsed.name in containers else logical_storage_type(native)
        if logical != native:
            return self.node(expression, logical, depth + 1)
        parsed = parse_native_type(native)
        name = parsed.name
        if name == "nullable":
            selected = self.source_child(f"assumeNotNull({expression})", expression)
            missing = _literal('["null"]')
            encoded = self.node(selected, parsed.arguments[0], depth + 1)
            return f"if(isNull({expression}), {missing}, {encoded})"
        if name == "lowcardinality":
            return self.node(expression, parsed.arguments[0], depth + 1)
        if name == "nothing":
            return _literal('["null"]')
        if name == "bool":
            return self.tag("bool", f"if({expression}, 'true', 'false')")
        if name.startswith(("uint", "int")):
            return self.tag("int", self.quote(f"toString({expression})"))
        if name in {"float32", "float64"}:
            return self.float_node(expression)
        if name.startswith("decimal"):
            return self.tag(
                "decimal", self.quote(self.decimal(expression, parsed, scientific=True))
            )
        if name in {"string", "fixedstring"}:
            return self.string(expression, node=True, fixed=name == "fixedstring")
        scalar = self.metadata_scalar_node(expression, parsed)
        if scalar is not None:
            return scalar
        kind, fields = nested_descriptor(native)
        if kind == "array" and len(fields) == 1:
            return self.array(expression, fields[0][1], depth)
        if kind == "tuple":
            return self.tuple_node(expression, native, fields, depth)
        if kind == "map" and len(fields) == _MAP_FIELD_COUNT:
            return self.map(expression, fields[0][1], fields[1][1], depth)
        opaque = opaque_node_expression(expression, native, encoder=self, depth=depth)
        if opaque is not None:
            return opaque
        raise _UnsupportedTextTypeError(native)

    def metadata_scalar_node(self, expression: str, parsed: NativeType) -> str | None:
        name = parsed.name
        if name in {"enum8", "enum16"}:
            numeric = self.read_format(name) == "int"
            rendered = f"toString(toInt64({expression}))" if numeric else f"toString({expression})"
            return self.tag("int" if numeric else "str", self.quote(rendered))
        if name in {"date", "date32"}:
            numeric = self.read_format(name) == "int"
            rendered = self.date_integer(expression, name) if numeric else f"toString({expression})"
            return self.tag("int" if numeric else "date", self.quote(rendered))
        if name in {"datetime", "datetime64"}:
            scale = int(parsed.arguments[0]) if name == "datetime64" else 0
            return self.tag(
                "ticks",
                self.quote(f"toString({self.ticks(expression, name)})"),
                str(scale),
                _literal('"UTC"'),
                _literal("false"),
            )
        if name == "uuid":
            tag = "str" if self.read_format(name) == "string" else "uuid"
            return self.tag(tag, self.quote(f"toString({expression})"))
        if name in {"ipv4", "ipv6"}:
            source_format = self.read_format(name)
            numeric = name == "ipv4" and source_format == "int"
            rendered = (
                f"toString(toUInt32({expression}))"
                if numeric
                else self.ip(expression, name, string_format=source_format == "string")
            )
            tag = "int" if numeric else "str" if source_format == "string" else "ip"
            return self.tag(tag, self.quote(rendered))
        return None

    def tuple_node(
        self, expression: str, native: str, fields: list[_TupleField], depth: int
    ) -> str:
        if _named_tuple(native):
            if "driver" not in self.context and "named_tuples_as_map" not in self.context:
                message = "Named Tuple source codec context"
                raise _UnsupportedTextTypeError(message)
            if self.context.get("tuple_format") == "json":
                opaque = opaque_node_expression(expression, native, encoder=self, depth=depth)
                if opaque is None:
                    message = "Tuple JSON source format"
                    raise _UnsupportedTextTypeError(message)
                return opaque
            if _named_as_map(self.context):
                pairs = [
                    _concat(
                        _literal("["),
                        self.tag("str", _literal(json.dumps(name, ensure_ascii=False))),
                        _literal(","),
                        self.node(
                            self.source_child(
                                f"tupleElement({expression}, {index + 1})",
                                expression,
                                ("tuple", index + 1),
                            ),
                            child,
                            depth + 1,
                        ),
                        _literal("]"),
                    )
                    for index, (name, child) in enumerate(fields)
                ]
                contents = _concat(
                    _literal("["),
                    *(part for value in pairs[:-1] for part in (value, _literal(","))),
                    *(pairs[-1:] or []),
                    _literal("]"),
                )
                return self.tag("map", contents)
        return self.tuple(expression, fields, depth)

    def read_format(self, name: str) -> str:
        registered = self.context.get("registered_formats", {}).get(name, "native")
        return str(self.context.get("read_formats", {}).get(name, registered))

    def date_integer(self, expression: str, name: str) -> str:
        raw = (
            f"reinterpret(reinterpret({expression}, 'FixedString(4)'), 'Int32')"
            if name == "date32"
            else f"toUInt32({expression})"
        )
        return f"toString({raw})"

    def ip(self, expression: str, name: str, *, string_format: bool = False) -> str:
        if name == "ipv4":
            return f"toString({expression})"
        digits = f"lower(hex(IPv6StringToNum(toString({expression}))))"
        index = self.variable()
        token = (
            f"replaceRegexpOne(substring({digits}, {index} * 4 + 1, 4), "
            f"'^0+(.)', {_literal(chr(92) + '1')})"
        )
        tokens = f"arrayMap({index} -> {token}, range(8))"
        compressed = self.bind(tokens, self._ipv6_tokens)
        mapped_dotted = self.context.get(
            "ipv6_mapped_as_ipv4", "." in str(IPv6Address("::ffff:192.0.2.1"))
        )
        compatible_dotted = False
        if string_format:
            mapped_dotted = self.context.get(
                "ipv6_string_mapped_as_ipv4",
                "." in socket.inet_ntop(socket.AF_INET6, IPv6Address("::ffff:192.0.2.1").packed),
            )
            compatible_dotted = self.context.get(
                "ipv6_compatible_as_ipv4",
                "." in socket.inet_ntop(socket.AF_INET6, IPv6Address("::192.0.2.1").packed),
            )
        if mapped_dotted or compatible_dotted:
            mapped = f"substring({digits}, 1, 24) = '00000000000000000000ffff'"
            address = f"IPv6StringToNum(toString({expression}))"
            octets = [
                f"toString(reinterpretAsUInt8(substring({address}, {offset}, 1)))"
                for offset in range(13, 17)
            ]
            prefix = _literal("::ffff:")
            if compatible_dotted:
                compatible = (
                    f"substring({digits}, 1, 24) = '000000000000000000000000' "
                    f"AND substring({digits}, 25, 4) != '0000'"
                )
                prefix = f"if({mapped}, '::ffff:', '::')"
                mapped = f"({mapped} OR ({compatible}))" if mapped_dotted else compatible
            dotted = _concat(
                prefix,
                octets[0],
                _literal("."),
                octets[1],
                _literal("."),
                octets[2],
                _literal("."),
                octets[3],
            )
            return f"if({mapped}, {dotted}, {compressed})"
        return compressed

    def _ipv6_tokens(self, tokens: str) -> str:
        index, item = self.variable(), self.variable()
        tail = f"arraySlice({tokens}, {index})"
        first = f"arrayFirstIndex({item} -> {item} != '0', {tail})"
        lengths = (
            f"arrayMap({index} -> if(arrayElement({tokens}, {index}) = '0', "
            f"if({first} = 0, length({tokens}) - {index} + 1, "
            f"{first} - 1), 0), range(1, 9))"
        )
        return self.bind(lengths, lambda spans: self._ipv6_spans(tokens, spans))

    def _ipv6_spans(self, tokens: str, spans: str) -> str:
        longest = f"arrayMax({spans})"
        item = self.variable()
        begin = f"arrayFirstIndex({item} -> {item} = {longest}, {spans})"
        left = f"arrayStringConcat(arraySlice({tokens}, 1, {begin} - 1), ':')"
        right = f"arrayStringConcat(arraySlice({tokens}, {begin} + {longest}), ':')"
        return (
            f"if({longest} >= 2, {_concat(left, _literal('::'), right)}, "
            f"arrayStringConcat({tokens}, ':'))"
        )

    def top(  # noqa: C901, PLR0911, PLR0912 -- top-level exact scalar family contract.
        self, expression: str, native: str, source_label: str | None = None
    ) -> str:
        source_label = native if source_label is None else source_label
        formatted = numeric_format_top_expression(expression, native, encoder=self)
        if formatted is not None:
            return formatted
        geo = raw_http_geo_expression(expression, native, encoder=self, source_label=source_label)
        if geo is not None:
            return geo
        parsed = parse_native_type(native)
        containers = {"array", "tuple", "map", "nullable", "lowcardinality"}
        logical = native if parsed.name in containers else logical_storage_type(native)
        if logical != native:
            return self.top(expression, logical, source_label)
        parsed = parse_native_type(native)
        name = parsed.name
        if name == "nullable":
            selected = self.source_child(f"assumeNotNull({expression})", expression)
            encoded = self.top(selected, parsed.arguments[0], source_label)
            return f"if(isNull({expression}), NULL, {encoded})"
        if name == "lowcardinality":
            return self.top(expression, parsed.arguments[0], source_label)
        if name == "nothing":
            return "NULL"
        if name in {"string", "fixedstring"}:
            return self.string(expression, node=False, fixed=name == "fixedstring")
        if name in {"enum8", "enum16"}:
            return (
                f"toString(toInt64({expression}))"
                if self.read_format(name) == "int"
                else f"toString({expression})"
            )
        if name.startswith(("uint", "int")):
            return f"toString({expression})"
        if name.startswith("decimal"):
            return self.decimal(expression, parsed, scientific=False)
        if name in {"date", "date32", "uuid"}:
            if name != "uuid" and self.read_format(name) == "int":
                return self.date_integer(expression, name)
            return f"toString({expression})"
        if name in {"ipv4", "ipv6"}:
            if name == "ipv4" and self.read_format(name) == "int":
                return f"toString(toUInt32({expression}))"
            return self.ip(expression, name, string_format=self.read_format(name) == "string")
        if name in {"datetime", "datetime64"}:
            scale = int(parsed.arguments[0]) if name == "datetime64" else 0
            return self.timestamp(self.ticks(expression, name), scale)
        opaque = opaque_top_expression(expression, native, encoder=self, source_label=source_label)
        if opaque is not None:
            return opaque
        node = self.node(expression, native)
        header = (
            json.dumps(
                {
                    "v": 1,
                    "backend": "" if self.context.get("_native_nested_conversion") else "ch",
                    "type": source_label,
                },
                separators=(",", ":"),
                ensure_ascii=False,
            )[:-1]
            + ',"value":'
        )
        return _concat(_literal(header), node, _literal("}"))

    def timestamp(self, ticks: str, scale: int) -> str:
        # Calendar arithmetic uses Int128 and explicit floor division, including
        # expanded years outside the Date/DateTime formatter ranges.
        return self.bind(f"toInt128({ticks})", lambda value: self._timestamp_ticks(value, scale))

    def _timestamp_ticks(self, ticks: str, scale: int) -> str:
        seconds = _floor_div(ticks, 10**scale)
        return self.bind(seconds, lambda value: self._timestamp_seconds(value, ticks, scale))

    def _timestamp_seconds(self, seconds: str, ticks: str, scale: int) -> str:
        days = _floor_div(seconds, 86400)
        return self.bind(days, lambda value: self._timestamp_days(value, seconds, ticks, scale))

    def _timestamp_days(self, days: str, seconds: str, ticks: str, scale: int) -> str:
        shifted = f"({days} + 719468)"
        return self.bind(
            _floor_div(shifted, 146097),
            lambda era: self._calendar_era(era, shifted, days, seconds, ticks, scale),
        )

    def _calendar_era(  # noqa: PLR0913 -- bound Gregorian lambda coordinates.
        self, era: str, shifted: str, days: str, seconds: str, ticks: str, scale: int
    ) -> str:
        day = f"({shifted} - {era} * 146097)"
        year = _floor_div(
            f"({day} - intDiv({day}, 1460) + intDiv({day}, 36524) - intDiv({day}, 146096))", 365
        )
        return self.bind(
            year, lambda value: self._calendar_year(value, day, era, days, seconds, ticks, scale)
        )

    def _calendar_year(  # noqa: PLR0913 -- bound Gregorian lambda coordinates.
        self, year: str, day: str, era: str, days: str, seconds: str, ticks: str, scale: int
    ) -> str:
        ordinal = f"({day} - (365 * {year} + intDiv({year}, 4) - intDiv({year}, 100)))"
        march = f"intDiv(5 * {ordinal} + 2, 153)"
        return self.bind(
            march,
            lambda value: self._calendar_month(
                value, ordinal, year, era, days, seconds, ticks, scale
            ),
        )

    def _calendar_month(  # noqa: PLR0913 -- bound Gregorian lambda coordinates.
        self,
        march: str,
        ordinal: str,
        year: str,
        era: str,
        days: str,
        seconds: str,
        ticks: str,
        scale: int,
    ) -> str:
        month = f"if({march} < 10, {march} + 3, {march} - 9)"
        final_year = f"({year} + {era} * 400 + if({month} <= 2, 1, 0))"
        day = f"({ordinal} - intDiv(153 * {march} + 2, 5) + 1)"
        clock = f"({seconds} - {days} * 86400)"
        year_label = (
            f"if({final_year} BETWEEN 0 AND 9999, "
            f"leftPad(toString({final_year}), 4, '0'), "
            f"concat(if({final_year} > 0, '+', '-'), "
            f"if(abs({final_year}) < 10000, leftPad(toString(abs({final_year})), 4, '0'), "
            f"toString(abs({final_year})))))"
        )
        fields = [
            year_label,
            _literal("-"),
            _pad(month),
            _literal("-"),
            _pad(day),
            _literal("T"),
            _pad(f"intDiv({clock}, 3600)"),
            _literal(":"),
            _pad(f"intDiv(modulo({clock}, 3600), 60)"),
            _literal(":"),
            _pad(f"modulo({clock}, 60)"),
        ]
        if scale:
            fraction = f"({ticks} - {seconds} * {10**scale})"
            fields.extend((_literal("."), f"leftPad(toString({fraction}), {scale}, '0')"))
        fields.append(_literal("+00:00"))
        return _concat(*fields)


def _pad(expression: str) -> str:
    return f"leftPad(toString({expression}), 2, '0')"


def _floor_div(expression: str, divisor: int) -> str:
    return (
        f"(intDiv({expression}, {divisor}) - if({expression} < 0 "
        f"AND modulo({expression}, {divisor}) != 0, 1, 0))"
    )


def _decimal_scale(parsed: NativeType) -> int:
    return int(parsed.arguments[-1])


def _named_tuple(native: str) -> bool:
    parsed = parse_one(native, read="clickhouse", into=exp.DataType)
    return any(isinstance(field, exp.ColumnDef) for field in parsed.expressions)


def _named_as_map(context: dict[str, Any]) -> bool:
    if "named_tuples_as_map" in context:
        return bool(context["named_tuples_as_map"])
    if context.get("driver") == "http":
        return bool(context.get("tuple_format", "native") != "tuple")
    settings = context.get("client_settings", {})
    return bool(
        settings.get("allow_experimental_object_type") and settings.get("namedtuple_as_json", True)
    )


def native_text_expression(
    column_sql: str, source_type: str, *, context: dict[str, Any] | None = None
) -> str | None:
    """Return exact native text SQL, or None for an unsupported source codec."""
    try:
        encoder = _Encoder(selected_source_context(column_sql, context or {}))
        encoder.reserved.update(
            identifier.name.casefold()
            for identifier in parse_one(column_sql, read="clickhouse").find_all(exp.Identifier)
        )
        path = encoder.context.get("_native_copy_path")
        if path is not None:
            encoder.paths[column_sql] = tuple(path)
        else:
            with suppress(ValueError):
                encoder.paths[column_sql] = source_path(column_sql)
        expression = (
            encoder.top(column_sql, source_type, source_label="")
            if encoder.context.get("_native_nested_conversion")
            else encoder.top(column_sql, source_type)
        )
        expression = encoder.encode_output(expression, source_type)
        return encoder.finish(expression)
    except (_UnsupportedTextTypeError, ValueError, IndexError, RecursionError):
        return None
