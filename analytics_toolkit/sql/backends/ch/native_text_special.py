"""SQL for additional carriers read by the installed HTTP source codec.

BFloat16/QBit produce plain Python floats (their NaNs differ from patched Float
columns). Time/Time64 produce timedelta or their explicitly selected SDK format.
Only declared type/configuration metadata is handled in Python.
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

from analytics_toolkit.sql.backends.type_resolution import parse_native_type

if TYPE_CHECKING:
    from .native_text_opaque import OpaqueEncoder

_MICROS_PER_SECOND = 1_000_000
_MICROS_PER_DAY = 86_400_000_000
_MAX_TIMEDELTA_DAYS = 999_999_999
_QBIT_ARGUMENT_COUNT = 2
_QBIT_TYPES = {"float32": "Float32", "float64": "Float64", "bfloat16": "BFloat16"}
_TIME64_SCALES = {3, 6, 9}


def _literal(value: str) -> str:
    return "'" + value.replace("\\", "\\\\").replace("'", "\\'") + "'"


def _concat(*values: str) -> str:
    return "concat(" + ", ".join(values) + ")"


def _envelope(value: str, source_label: str, *, encoder: OpaqueEncoder) -> str:
    nested = bool(encoder.context.get("_native_nested_conversion"))
    header = (
        json.dumps(
            {"v": 1, "backend": "" if nested else "ch", "type": "" if nested else source_label},
            separators=(",", ":"),
            ensure_ascii=False,
        )[:-1]
        + ',"value":'
    )
    return _concat(_literal(header), value, _literal("}"))


def _floor_div(expression: str, divisor: int) -> str:
    return (
        f"(intDiv({expression}, {divisor}) - "
        f"if({expression} < 0 AND modulo({expression}, {divisor}) != 0, 1, 0))"
    )


def _guard(expression: str, invalid: str, message: str) -> str:
    return f"substring({expression}, 1 + throwIf({invalid}, {_literal(message)}))"


def _pad(expression: str, width: int) -> str:
    return f"leftPad(toString({expression}), {width}, '0')"


def _elapsed_string(ticks: str, scale: int) -> str:
    seconds = f"intDiv(abs({ticks}), {10**scale})"
    hours = f"toString(intDiv({seconds}, 3600))"
    minimum_hours = f"if(length({hours}) < 3, leftPad({hours}, 3, '0'), {hours})"
    values = [
        f"if({ticks} < 0, '-', '')",
        minimum_hours,
        _literal(":"),
        _pad(f"intDiv(modulo({seconds}, 3600), 60)", 2),
        _literal(":"),
        _pad(f"modulo({seconds}, 60)", 2),
    ]
    if scale:
        values.extend((_literal("."), _pad(f"modulo(abs({ticks}), {10**scale})", scale)))
    return _concat(*values)


def _duration_node(micros: str, encoder: OpaqueEncoder) -> str:
    days = _floor_div(micros, _MICROS_PER_DAY)
    remainder = f"({micros} - {days} * {_MICROS_PER_DAY})"
    seconds = f"intDiv({remainder}, {_MICROS_PER_SECOND})"
    fraction = f"modulo({remainder}, {_MICROS_PER_SECOND})"
    encoded = encoder.tag(
        "timedelta", f"toString({days})", f"toString({seconds})", f"toString({fraction})"
    )
    invalid = f"{days} < {-_MAX_TIMEDELTA_DAYS} OR {days} > {_MAX_TIMEDELTA_DAYS}"
    return _guard(encoded, invalid, "Source duration exceeds the Python timedelta domain")


def _clock_node(ticks: str, scale: int, encoder: OpaqueEncoder) -> str:
    seconds = f"intDiv({ticks}, {10**scale})"
    micros = f"intDiv(modulo({ticks}, {10**scale}) * {_MICROS_PER_SECOND}, {10**scale})"
    clock = _concat(
        _pad(f"intDiv({seconds}, 3600)", 2),
        _literal(":"),
        _pad(f"intDiv(modulo({seconds}, 3600), 60)", 2),
        _literal(":"),
        _pad(f"modulo({seconds}, 60)", 2),
        f"if({micros} != 0, concat('.', {_pad(micros, 6)}), '')",
    )
    encoded = encoder.tag("time", encoder.quote(clock), "'null'", "'0'")
    invalid = f"{ticks} < 0 OR {ticks} >= {86400 * 10**scale}"
    return _guard(encoded, invalid, "Source clock exceeds the Python time domain")


def _time_expression(
    column_sql: str, source_type: str, *, encoder: OpaqueEncoder, source_label: str | None
) -> str | None:
    parsed = parse_native_type(source_type)
    if parsed.name == "time":
        scale, storage = 0, "Int32"
    elif parsed.name == "time64" and len(parsed.arguments) == 1:
        if not parsed.arguments[0].isdigit():
            return None
        scale = int(parsed.arguments[0])
        if scale not in _TIME64_SCALES:
            return None  # This installed SDK constructor rejects other scales.
        storage = "Int64"
    else:
        return None
    # Time/Time64 are not accepted by reinterpret's direct numeric matcher.
    # Its fixed-size byte route accepts both physical clock columns without
    # applying the saturating textual clock formatter or discarding scale.
    width = 4 if parsed.name == "time" else 8
    physical = f"reinterpret({column_sql}, 'FixedString({width})')"
    ticks = f"toInt128(reinterpret({physical}, '{storage}'))"
    selected_format = encoder.read_format(parsed.name)
    if selected_format == "int":
        text = f"toString({ticks})"
        return text if source_label is not None else encoder.tag("int", encoder.quote(text))
    if selected_format == "string":
        text = _elapsed_string(ticks, scale)
        return text if source_label is not None else encoder.tag("str", encoder.quote(text))
    if selected_format == "time":
        node = encoder.bind(ticks, lambda value: _clock_node(value, scale, encoder))
    else:
        # The SDK truncates the magnitude to microseconds before applying sign.
        micros = (
            f"(intDiv(abs({ticks}) * {_MICROS_PER_SECOND}, {10**scale}) * if({ticks} < 0, -1, 1))"
        )
        node = encoder.bind(micros, lambda value: _duration_node(value, encoder))
    return _envelope(node, source_label, encoder=encoder) if source_label is not None else node


def _qbit_node(column_sql: str, source_type: str, encoder: OpaqueEncoder) -> str | None:
    # Imported lazily to keep the opaque-family dispatch free of import cycles.
    from .native_text_opaque import raw_float_node_expression  # noqa: PLC0415

    parsed = parse_native_type(source_type)
    if parsed.name != "qbit" or len(parsed.arguments) != _QBIT_ARGUMENT_COUNT:
        return None
    member = _QBIT_TYPES.get(parsed.arguments[0].lower())
    if member is None or not parsed.arguments[1].isdigit() or int(parsed.arguments[1]) <= 0:
        return None
    item = encoder.variable()
    # Widening is exact for every element supported by this SDK and avoids
    # requiring an experimental BFloat16 destination declaration merely to
    # read an existing BFloat16 QBit column.
    values = f"CAST({column_sql} AS Array(Float64))"
    child = raw_float_node_expression(f"toFloat64({item})", encoder=encoder)
    joined = f"arrayStringConcat(arrayMap({item} -> {child}, {values}), ',')"
    return encoder.tag("array", _concat(_literal("["), joined, _literal("]")))


def _supported(source_type: str, encoder: OpaqueEncoder) -> bool:
    if encoder.context.get("driver", "native") != "http":
        return False
    registered = encoder.context.get("registered_formats")
    return registered is None or parse_native_type(source_type).name in registered


def special_node_expression(
    column_sql: str, source_type: str, *, encoder: OpaqueEncoder, depth: int = 0
) -> str | None:
    """Return the exact encode_value JSON fragment for a supported carrier."""
    from .native_text_opaque import raw_float_node_expression  # noqa: PLC0415 -- dispatch cycle.

    del depth
    if not _supported(source_type, encoder):
        return None
    if parse_native_type(source_type).name == "bfloat16":
        return raw_float_node_expression(f"toFloat32({column_sql})", encoder=encoder)
    qbit = _qbit_node(column_sql, source_type, encoder)
    return (
        qbit
        if qbit is not None
        else _time_expression(column_sql, source_type, encoder=encoder, source_label=None)
    )


def special_top_expression(
    column_sql: str, source_type: str, *, encoder: OpaqueEncoder, source_label: str | None = None
) -> str | None:
    """Return top-level String semantics, including scalar BFloat16 missing NaN."""
    from .native_text_opaque import raw_float_top_expression  # noqa: PLC0415 -- dispatch cycle.

    if not _supported(source_type, encoder):
        return None
    label = source_type if source_label is None else source_label
    if parse_native_type(source_type).name == "bfloat16":
        return raw_float_top_expression(
            f"toFloat32({column_sql})", encoder=encoder, source_label=label
        )
    qbit = _qbit_node(column_sql, source_type, encoder)
    return (
        _envelope(qbit, label, encoder=encoder)
        if qbit is not None
        else _time_expression(column_sql, source_type, encoder=encoder, source_label=label)
    )
