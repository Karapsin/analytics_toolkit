"""Inspect only SDK codec classes used by a native SQL row-codec substitution."""

from __future__ import annotations

from importlib import import_module
from typing import TYPE_CHECKING, Any

from analytics_toolkit.sql.backends.type_resolution import parse_native_type

from .storage_types import logical_storage_type, storage_fields

if TYPE_CHECKING:
    from collections.abc import Iterable

_HTTP_MODULES = (
    "numeric",
    "string",
    "temporal",
    "network",
    "special",
    "container",
    "geometric",
    "dynamic",
    "vector",
)
_GEO_CARRIERS = {
    "Point": ("POINT_DATA_TYPE", "Tuple(Float64, Float64)"),
    "Ring": ("RING_DATA_TYPE", "Array(Tuple(Float64, Float64))"),
    "LineString": ("RING_DATA_TYPE", "Array(Tuple(Float64, Float64))"),
    "Polygon": ("POLYGON_DATA_TYPE", "Array(Array(Tuple(Float64, Float64)))"),
    "MultiLineString": ("POLYGON_DATA_TYPE", "Array(Array(Tuple(Float64, Float64)))"),
    "MultiPolygon": ("MULTI_POLYGON_DATA_TYPE", "Array(Array(Array(Tuple(Float64, Float64))))"),
}


def _http_original(base: str) -> Any:
    # Resolve the SDK definition, never a snapshot of the extensible registry.
    # Looking up this one name does not instantiate unrelated registered classes.
    for name in _HTTP_MODULES:
        module_name = "clickhouse_connect.datatypes." + name
        try:
            module = import_module(module_name)
        except ModuleNotFoundError as exc:
            if exc.name != module_name:
                raise
            continue
        original = vars(module).get(base)
        if isinstance(original, type) and original.__module__ == module.__name__:
            return original
    return None


def _issue(driver: str, native: str) -> str:
    return (
        f"Custom {driver} SDK row codec for used ClickHouse type {native}; "
        "use explicit SQL conversion with a standard codec before writing."
    )


class _HTTPRegistry:
    def __init__(self) -> None:
        self.registry = import_module("clickhouse_connect.datatypes.registry")
        self.seen: set[tuple[str, int]] = set()
        self.dynamic = False

    def check(self, native: str, instance: Any = None) -> str | None:
        base, _, definition = self.registry.parse_name(native)
        original = _http_original(base)
        if instance is None:
            instance = self.registry.type_cache.get(native)
        selected = type(instance) if instance is not None else self.registry.type_map.get(base)
        if original is None or selected is not original:
            return _issue("HTTP", native)
        key = (native, id(instance))
        if key in self.seen:
            return None
        self.seen.add(key)
        self.dynamic |= base in {"Dynamic", "JSON"}
        children = _http_children(base, definition)
        actual = _http_child_instances(base, instance) if instance is not None else ()
        for index, child in enumerate(children):
            problem = self.check(child, actual[index] if index < len(actual) else None)
            if problem:
                return problem
        if base == "Nested" and instance is not None:
            carrier = "Array(Tuple(" + ", ".join(definition.values) + "))"
            return self.check(carrier, object.__getattribute__(instance, "tuple_array"))
        if base in _GEO_CARRIERS:
            attribute, carrier = _GEO_CARRIERS[base]
            module = import_module("clickhouse_connect.datatypes.geometric")
            return self.check(carrier, vars(module).get(attribute))
        return None


def _http_children(base: str, definition: Any) -> tuple[str, ...]:
    if base in {"Array", "Map", "Tuple", "Nested", "Variant"}:
        return tuple(definition.values)
    if base == "SimpleAggregateFunction":
        return (definition.values[1],)
    if base == "JSON":
        return tuple(
            value
            for key, value in zip(definition.keys, definition.values)
            if key not in {"max_dynamic_paths", "max_dynamic_types", "SKIP"}
        )
    return ()


def _http_child_instances(base: str, instance: Any) -> tuple[Any, ...]:
    # The parent has already passed exact class identity. Inspect SDK storage,
    # never get_from_name/build/read methods or user class attribute hooks.
    if base in {"Array", "SimpleAggregateFunction"}:
        return (object.__getattribute__(instance, "element_type"),)
    if base == "Map":
        return tuple(object.__getattribute__(instance, name) for name in ("key_type", "value_type"))
    if base in {"Tuple", "Nested", "Variant"}:
        return tuple(object.__getattribute__(instance, "element_types"))
    if base == "JSON":
        return tuple(object.__getattribute__(instance, "typed_types"))
    return ()


def _native_original(native: str) -> Any:
    parsed = parse_native_type(native)
    name = parsed.original.partition("(")[0].strip()
    modules = {
        "Date": "datecolumn",
        "Date32": "datecolumn",
        "Float32": "floatcolumn",
        "Float64": "floatcolumn",
        "Bool": "boolcolumn",
        "UUID": "uuidcolumn",
        "IPv4": "ipcolumn",
        "IPv6": "ipcolumn",
        "Nothing": "nothingcolumn",
        "Null": "nullcolumn",
    }
    module = modules.get(name)
    integer_name = name[1:] if name.startswith("U") else name
    if integer_name.startswith("Int") and integer_name[3:].isdigit():
        module = "intcolumn"
    elif name.startswith("Interval"):
        module = "intervalcolumn"
    if module is None:
        return None
    return vars(import_module("clickhouse_driver.columns." + module)).get(name + "Column")


def _native_children(native: str) -> tuple[str, ...]:
    parsed = parse_native_type(native)
    if parsed.name in {"nullable", "lowcardinality", "array", "map", "variant"}:
        return parsed.arguments
    if parsed.name == "simpleaggregatefunction":
        return (parsed.arguments[1],)
    fields = storage_fields(native)
    if fields is not None:
        return tuple(child for _, child in fields)
    logical = logical_storage_type(native)
    return (logical,) if logical != native else ()


def _native_issue(native_types: Iterable[str], dynamic_types: Iterable[str]) -> str | None:
    service = import_module("clickhouse_driver.columns.service")
    pending = list(native_types)
    deferred = iter(dynamic_types)
    seen: set[str] = set()
    while pending:
        native = pending.pop()
        if native in seen:
            continue
        seen.add(native)
        original = _native_original(native)
        if original is not None and service.column_by_type.get(native) is not original:
            return _issue("native", native)
        if parse_native_type(native).name in {"dynamic", "json", "object"}:
            pending.extend(member for member in deferred if member != "None")
        pending.extend(_native_children(native))
    return None


def used_codec_registry_issue(
    driver: str,
    native_types: Iterable[str],
    *,
    dynamic_types: Iterable[str] = (),
) -> str | None:
    """Return an unsupported used-codec reason without reading rows or invoking codecs.

    The caller supplies only selected source/destination declarations and relevant
    Dynamic members discovered through its existing metadata inventory. Recheck
    after deferred member discovery and immediately before replacing a row codec.
    """
    if driver == "http":
        registry = _HTTPRegistry()
        for native in native_types:
            problem = registry.check(native)
            if problem:
                return problem
        if registry.dynamic:
            for native in dynamic_types:
                if native != "None":
                    problem = registry.check(native)
                    if problem:
                        return problem
        return None
    if driver != "native":
        message = "Expected ClickHouse HTTP or native transport."
        raise ValueError(message)
    return _native_issue(native_types, dynamic_types)
