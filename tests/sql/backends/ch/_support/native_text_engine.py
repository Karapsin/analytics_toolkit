"""Execute generated SQL through independently implemented CH primitives.

Unknown syntax/functions fail: no oracle result comes from string matching or
from the production Python value encoder.
"""

from __future__ import annotations

import base64
import math
import operator
import re
import struct
from datetime import date
from ipaddress import IPv6Address
from typing import Any

from analytics_toolkit.sql.core.exact_values import OrderedMapPairs
from sqlglot import exp, parse_one


def _string(value):
    if isinstance(value, bytes):
        return value
    if isinstance(value, IPv6Address) and value.ipv4_mapped:
        return "::ffff:" + str(value.ipv4_mapped)
    return str(value)


def _text(value):
    return value.decode("utf-8") if isinstance(value, bytes) else str(value)


def _bytes(value):
    return value if isinstance(value, bytes) else value.encode()


def _integer_div(left, right):
    return (abs(left) // abs(right)) * (-1 if (left < 0) != (right < 0) else 1)


def _pairs(value):
    return value.pairs if isinstance(value, OrderedMapPairs) else tuple(value.items())


def _uint32(value):
    numeric = (
        (value - date(1970, 1, 1)).days
        if isinstance(value, date)
        else getattr(value, "ticks", value)
    )
    return int(numeric) & (2**32 - 1)


def _reinterpret(value, native):
    if native == "FixedString(4)" and isinstance(value, date):
        return (value - date(1970, 1, 1)).days.to_bytes(4, "little", signed=True)
    if native == "Int32":
        assert isinstance(value, bytes)
        return int.from_bytes(value, "little", signed=True)
    assert native == "Int64"
    return value.ticks


def _hex(value):
    if isinstance(value, str):
        return value.encode().hex().upper()
    if isinstance(value, (bytes, bytearray)):
        return value.hex().upper()
    text = format(value, "x").upper()
    return ("0" if len(text) % 2 else "") + text


def _valid_utf8(value):
    try:
        _text(value)
    except UnicodeDecodeError:
        return False
    return True


def _not_null(value):
    assert value is not None
    return value


def _charset(value, source, target):
    decoded = _bytes(value).decode(source, errors="replace")
    return (
        decoded if target.lower() in {"utf-8", "utf8"} else decoded.encode(target, errors="replace")
    )


def _throw_if(condition, message):
    if condition:
        raise ValueError(message)
    return 0


def _array_slice(value, start, length=None):
    start -= 1
    return value[start:] if length is None else value[start : start + length]


def _array_sort(*values):
    return sorted(values[0]) if len(values) == 1 else sorted(values[1], key=values[0])


def _ast_array_sort(node, evaluate):
    # ClickHouse's one-array forms normalize to ArraySort in newer SQLGlot.
    # Its lambda/key forms remain Anonymous, handled by _array_sort above.
    assert node.args.get("expression") is None
    values = evaluate(node.this)
    missing = [value for value in values if value is None]
    nan = [value for value in values if isinstance(value, float) and math.isnan(value)]
    ordered = [
        value
        for value in values
        if value is not None and not (isinstance(value, float) and math.isnan(value))
    ]
    ascending = node.args.get("asc")
    reverse = ascending is not None and not evaluate(ascending)
    nulls_first = node.args.get("nulls_first")
    assert nulls_first is None or not evaluate(nulls_first)
    return [*sorted(ordered, reverse=reverse), *nan, *missing]


def _array_split(callback, values, previous):
    assert len(values) == len(previous)
    result = []
    for value, old in zip(values, previous):
        if not result or callback(value, old):
            result.append([])
        result[-1].append(value)
    return result


def _array_element(values, index):
    if index and -len(values) <= index <= len(values):
        return values[index - 1 if index > 0 else index]
    return type(values[0])() if values else 0


def _int32_or_zero(value):
    if not re.fullmatch(r"[+-]?[0-9]+", _text(value)):
        return 0
    result = int(value) % 2**32
    return result - 2**32 if result >= 2**31 else result


def _regex_replace(value, pattern, replacement):
    if isinstance(value, bytes):
        return re.sub(pattern.encode(), replacement.encode(), value, count=1)
    return re.sub(pattern, replacement, _text(value), count=1)


def _pad(node, evaluate):
    value = _text(evaluate(node.this))
    length = evaluate(node.expression)
    fill = evaluate(node.args["fill_pattern"]) * max(0, length - len(value))
    return (fill + value if node.args["is_left"] else value + fill)[:length]


def _substring(node, evaluate):
    value = evaluate(node.this)
    value = value if isinstance(value, bytes) else _text(value)
    start = evaluate(node.args["start"]) - 1
    length = evaluate(node.args["length"]) if node.args.get("length") is not None else None
    return value[start:] if length is None else value[start : start + length]


def _ast_array_slice(node, evaluate):
    length = evaluate(node.args["end"]) if node.args.get("end") is not None else None
    return _array_slice(evaluate(node.this), evaluate(node.args["start"]), length)


def _coalesce(node, evaluate):
    for item in [node.this, *node.expressions]:
        value = evaluate(item)
        if value is not None:
            return value
    return None


_BINARY = {
    exp.Add: operator.add,
    exp.Sub: operator.sub,
    exp.Mul: operator.mul,
    exp.Div: operator.truediv,
    exp.EQ: operator.eq,
    exp.NEQ: operator.ne,
    exp.LT: operator.lt,
    exp.LTE: operator.le,
    exp.GT: operator.gt,
    exp.GTE: operator.ge,
    exp.And: lambda left, right: left and right,
    exp.Or: lambda left, right: left or right,
}

# Each AST handler receives the node, its recursive evaluator, the engine and
# lexical environment. Lazy If/Coalesce/Lambda semantics remain explicit.
_AST = {
    exp.ArraySum: lambda n, ev, engine, env: sum(ev(n.this)),
    exp.Paren: lambda n, ev, engine, env: ev(n.this),
    exp.Alias: lambda n, ev, engine, env: ev(n.this),
    exp.Column: lambda n, ev, engine, env: env[n.name],
    exp.Identifier: lambda n, ev, engine, env: env[n.name],
    exp.Null: lambda n, ev, engine, env: None,
    exp.Boolean: lambda n, ev, engine, env: bool(n.this),
    exp.Literal: lambda n, ev, engine, env: n.this if n.is_string else int(n.this),
    exp.Neg: lambda n, ev, engine, env: -ev(n.this),
    exp.Not: lambda n, ev, engine, env: not ev(n.this),
    exp.If: lambda n, ev, engine, env: ev(n.args["true"] if ev(n.this) else n.args["false"]),
    exp.Between: lambda n, ev, engine, env: ev(n.args["low"]) <= ev(n.this) <= ev(n.args["high"]),
    exp.Array: lambda n, ev, engine, env: [ev(item) for item in n.expressions],
    exp.Tuple: lambda n, ev, engine, env: tuple(ev(item) for item in n.expressions),
    exp.Struct: lambda n, ev, engine, env: tuple(ev(item) for item in n.expressions),
    exp.Lambda: lambda n, ev, engine, env: engine.lambda_node(n, env),
    exp.Transform: lambda n, ev, engine, env: list(map(ev(n.expression), ev(n.this))),
    exp.Concat: lambda n, ev, engine, env: "".join(_text(ev(item)) for item in n.expressions),
    exp.Pad: lambda n, ev, engine, env: _pad(n, ev),
    exp.Substring: lambda n, ev, engine, env: _substring(n, ev),
    exp.Split: lambda n, ev, engine, env: _text(ev(n.this)).split(_text(ev(n.expression))),
    exp.Right: lambda n, ev, engine, env: _text(ev(n.this))[-ev(n.expression) :],
    exp.Unhex: lambda n, ev, engine, env: bytes.fromhex(ev(n.this)),
    exp.Hex: lambda n, ev, engine, env: engine.function("hex", [ev(n.this)]),
    exp.StrPosition: lambda n, ev, engine, env: (
        _bytes(ev(n.this)).find(_bytes(ev(n.args["substr"]))) + 1
    ),
    exp.LowerHex: lambda n, ev, engine, env: engine.function("hex", [ev(n.this)]).lower(),
    exp.ArrayFilter: lambda n, ev, engine, env: list(filter(ev(n.expression), ev(n.this))),
    exp.ArraySlice: lambda n, ev, engine, env: _ast_array_slice(n, ev),
    exp.Lower: lambda n, ev, engine, env: _text(ev(n.this)).lower(),
    exp.Abs: lambda n, ev, engine, env: abs(ev(n.this)),
    exp.Length: lambda n, ev, engine, env: len(ev(n.this)),
    exp.Coalesce: lambda n, ev, engine, env: _coalesce(n, ev),
    exp.IsNan: lambda n, ev, engine, env: engine.function("isnan", [ev(n.this)]),
    exp.IsInf: lambda n, ev, engine, env: engine.function("isinfinite", [ev(n.this)]),
    exp.Greatest: lambda n, ev, engine, env: max(ev(n.this), *(ev(item) for item in n.expressions)),
    exp.Repeat: lambda n, ev, engine, env: ev(n.this) * ev(n.args["times"]),
    exp.Anonymous: lambda n, ev, engine, env: engine.anonymous(n, ev),
}

_ARRAY_MAX = getattr(exp, "ArrayMax", None)
if _ARRAY_MAX is not None:
    _AST[_ARRAY_MAX] = lambda node, evaluate, _engine, _env: max(evaluate(node.this))

_ARRAY_SORT = getattr(exp, "ArraySort", None)
if _ARRAY_SORT is not None:
    _AST[_ARRAY_SORT] = lambda node, evaluate, _engine, _env: _ast_array_sort(node, evaluate)

_FUNCTIONS = {
    "convertcharset": _charset,
    "throwif": _throw_if,
    "tostring": _string,
    "toint32": lambda value: int(getattr(value, "ticks", value)),
    "toint64": lambda value: int(getattr(value, "ticks", value)),
    "toint128": lambda value: int(getattr(value, "ticks", value)),
    "touint32": _uint32,
    "tofloat64": float,
    "reinterpretasuint64": lambda value: struct.unpack("<Q", struct.pack("<d", value))[0],
    "reinterpretasuint8": lambda value: _bytes(value)[0],
    "reinterpret": _reinterpret,
    "bitshiftright": operator.rshift,
    "bitand": operator.and_,
    "isnan": lambda value: None if value is None else math.isnan(value),
    "isinfinite": lambda value: None if value is None else math.isinf(value),
    "toint32orzero": _int32_or_zero,
    "replaceall": lambda value, original, replacement: value.replace(original, replacement),
    "isnull": lambda value: value is None,
    "ifnull": lambda value, replacement: replacement if value is None else value,
    "assumenotnull": _not_null,
    "hex": _hex,
    "isvalidutf8": _valid_utf8,
    "isascii": operator.methodcaller("isascii"),
    "base64encode": lambda value: base64.b64encode(_bytes(value)).decode(),
    "lengthutf8": lambda value: len(_text(value)),
    "substringutf8": lambda value, start, length: _text(value)[start - 1 : start - 1 + length],
    "range": lambda *values: list(range(*values)),
    "arrayelement": _array_element,
    "tupleelement": lambda values, index: values[index - 1],
    "arraystringconcat": lambda values, separator: separator.join(map(_text, values)),
    "touint64": int,
    "touint8": int,
    "arraymap": lambda callback, *values: list(map(callback, *values)),
    "arraylast": lambda callback, values: next(item for item in reversed(values) if callback(item)),
    "arraysort": _array_sort,
    "arraysplit": _array_split,
    "arrayzip": lambda *values: list(zip(*values)),
    "arraypopback": lambda values: values[:-1],
    "arraypushfront": lambda values, first: [first, *values],
    "arrayfilter": lambda callback, values: list(filter(callback, values)),
    "arraycount": lambda callback, values: sum(bool(callback(value)) for value in values),
    "arrayall": lambda callback, values: all(callback(value) for value in values),
    "arrayexists": lambda callback, values: any(callback(value) for value in values),
    "arrayuniq": lambda values: len(set(values)),
    "arraymax": max,
    "arrayfirstindex": lambda callback, values: next(
        (index + 1 for index, value in enumerate(values) if callback(value)), 0
    ),
    "arraylastindex": lambda callback, values: max(
        (index + 1 for index, value in enumerate(values) if callback(value)), default=0
    ),
    "arrayslice": _array_slice,
    "mapkeys": lambda value: [key for key, _item in _pairs(value)],
    "mapvalues": lambda value: [item for _key, item in _pairs(value)],
    "length": len,
    "replaceregexpone": _regex_replace,
    "ipv6stringtonum": lambda value: IPv6Address(value).packed,
    "todecimalstring": lambda value, scale: format(value, f".{scale}f"),
    "intdiv": _integer_div,
    "modulo": lambda value, divisor: value - _integer_div(value, divisor) * divisor,
}


class NativeTextEngine:
    def __init__(self, value: Any):
        self.environment = {"payload": value}

    def run(self, expression: str):
        return self.evaluate(parse_one(expression, read="clickhouse"), self.environment)

    def evaluate(self, node, environment):
        def evaluate(item):
            return self.evaluate(item, environment)

        binary = _BINARY.get(type(node))
        if binary is not None:
            return binary(evaluate(node.this), evaluate(node.expression))
        handler = _AST.get(type(node))
        if handler is None:
            message = f"Unsupported native encoder SQL AST: {type(node).__name__}: {node}"
            raise AssertionError(message)
        return handler(node, evaluate, self, environment)

    def lambda_node(self, node, environment):
        def call(*values):
            names = [item.name for item in node.expressions]
            return self.evaluate(node.this, {**environment, **dict(zip(names, values))})

        return call

    def anonymous(self, node, evaluate):
        if node.name.lower() != "multiif":
            return self.function(node.name.lower(), [evaluate(item) for item in node.expressions])
        for index in range(0, len(node.expressions) - 1, 2):
            if evaluate(node.expressions[index]):
                return evaluate(node.expressions[index + 1])
        return evaluate(node.expressions[-1])

    def function(self, name, values):
        handler = _FUNCTIONS.get(name)
        if handler is None:
            message = f"Unsupported native encoder SQL function: {name}"
            raise AssertionError(message)
        return handler(*values)
