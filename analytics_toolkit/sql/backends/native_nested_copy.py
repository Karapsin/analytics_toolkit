"""Recursive native container conversions with scalar policy callbacks."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from analytics_toolkit.sql.connection.errors import InvalidSqlInputError

from .ch.value_validation import _permits_null
from .map_key_domains import map_key_conversion_is_injective
from .native_copy_types import copy_type
from .native_tuple_fields import tuple_binary_source, tuple_conversion_fields
from .nested_types import nested_descriptor
from .type_resolution import parse_native_type

if TYPE_CHECKING:
    from collections.abc import Callable


_MAP_ARITY = 2


def native_nested_copy(  # noqa: PLR0913 -- two scalar callbacks bind native conversion and proof policies.
    adapter: Any,
    source_sql: str,
    source_type: str,
    target_type: str,
    *,
    convert: Callable[[str, str, str], str],
    prove: Callable[[str, str, str], str],
    bind: Callable[[str, tuple[Any, ...]], None] | None = None,
    mapping_source: bool = False,
    context: dict[str, Any] | None = None,
) -> tuple[str, str] | None:
    """Build a converted container and a per-value native validity predicate.

    Callbacks own recursive child conversion, permitted normalizations and scalar
    NULL policy. Only SQL expressions and declared type metadata enter Python.
    Optional bind receives each child's local metadata path immediately before
    its callback, so recursive callbacks cannot leak deeper lambda provenance.
    Named dictionary tuple carriers are normalized into destination field order
    by the same selection used by the authoritative decoded prepass.
    """
    backend = adapter.backend
    source_type = copy_type(backend, source_type)
    target_type = copy_type(backend, target_type)
    source_kind, source_fields = nested_descriptor(parse_native_type(source_type).base.original)
    target_kind, target_fields = nested_descriptor(parse_native_type(target_type).base.original)
    if backend == "gp" and source_kind == target_kind == "gp_array":
        from .gp.native_array_copy import native_array_copy  # noqa: PLC0415

        return native_array_copy(
            source_sql, source_type, target_type, convert=convert, prove=prove, bind=bind
        )
    compatible = source_kind == target_kind or {source_kind, target_kind} <= {"row", "tuple"}
    if backend not in {"trino", "ch"} or not source_kind or not compatible:
        return None
    if backend == "ch" and source_kind == "tuple" and tuple_binary_source(source_type, context):
        message = "The selected source tuple decoder returns binary data, not a structured value."
        raise InvalidSqlInputError(message)
    if len(source_fields) != len(target_fields):
        message = "Selected source container width differs from its destination schema."
        raise InvalidSqlInputError(message)
    fields = list(zip(source_fields, target_fields))
    if source_kind == "array" and len(fields) == 1:
        value, valid = _array(source_sql, fields[0], backend, convert, prove, bind=bind)
    elif source_kind in {"row", "tuple"}:
        values: list[str] = []
        proofs: list[str] = []
        selected = tuple_conversion_fields(source_type, target_type, mapping_source=mapping_source)
        for index, source, target in selected:
            item = (
                f"({source_sql})[{index}]"
                if backend == "trino"
                else f"tupleElement({source_sql}, {index})"
            )
            values.append(_invoke(bind, ("tuple", index), convert, item, source, target))
            proofs.append(_invoke(bind, ("tuple", index), prove, item, source, target))
        value = f"ROW({', '.join(values)})" if backend == "trino" else f"tuple({', '.join(values)})"
        valid = " AND ".join(f"({proof})" for proof in proofs) or "TRUE"
    elif source_kind == "map" and len(fields) == _MAP_ARITY:
        value, valid = _map(source_sql, fields, backend, convert, prove, bind=bind)
    else:
        return None
    permits_null = backend == "trino" or _permits_null(target_type)
    converted = f"CAST({value} AS {target_type})"
    if permits_null:
        converted = f"IF({source_sql} IS NULL, CAST(NULL AS {target_type}), {converted})"
    proof = (
        f"(({source_sql} IS NULL AND {'TRUE' if permits_null else 'FALSE'}) OR "
        f"({source_sql} IS NOT NULL AND ({valid})))"
    )
    return converted, proof


def _invoke(  # noqa: PLR0913 -- the optional metadata hook surrounds an unchanged scalar callback.
    bind: Callable[[str, tuple[Any, ...]], None] | None,
    path: tuple[Any, ...],
    callback: Callable[[str, str, str], str],
    value: str,
    source: str,
    target: str,
) -> str:
    if bind is not None:
        bind(value, path)
    return callback(value, source, target)


def _array(  # noqa: PLR0913 -- callbacks and optional provenance hook share a native child boundary.
    source: str,
    field: tuple[tuple[str, str], tuple[str, str]],
    backend: str,
    convert: Callable[[str, str, str], str],
    prove: Callable[[str, str, str], str],
    *,
    bind: Callable[[str, tuple[Any, ...]], None] | None = None,
) -> tuple[str, str]:
    (_, source_type), (_, target_type) = field
    variable = "_atk_nested_item"
    converted = _invoke(bind, ("array",), convert, variable, source_type, target_type)
    proof = _invoke(bind, ("array",), prove, variable, source_type, target_type)
    if backend == "trino":
        return (
            f"transform({source}, {variable} -> {converted})",
            f"all_match({source}, {variable} -> ({proof}))",
        )
    return (
        f"arrayMap({variable} -> {converted}, {source})",
        f"arrayAll({variable} -> ({proof}), {source})",
    )


def _map(  # noqa: PLR0913 -- callbacks and optional provenance hook share a native child boundary.
    source: str,
    fields: list[tuple[tuple[str, str], tuple[str, str]]],
    backend: str,
    convert: Callable[[str, str, str], str],
    prove: Callable[[str, str, str], str],
    *,
    bind: Callable[[str, tuple[Any, ...]], None] | None = None,
) -> tuple[str, str]:
    (_, source_key), (_, target_key) = fields[0]
    (_, source_value), (_, target_value) = fields[1]
    if backend == "ch":
        key, item = "_atk_nested_key", "_atk_nested_value"
        converted_key = _invoke(bind, ("mapkey",), convert, key, source_key, target_key)
        converted_value = _invoke(bind, ("mapvalue",), convert, item, source_value, target_value)
        keys = f"arrayMap({key} -> {converted_key}, mapKeys({source}))"
        values = f"arrayMap({item} -> {converted_value}, mapValues({source}))"
        key_proof = _invoke(bind, ("mapkey",), prove, key, source_key, target_key)
        valid_keys = f"arrayAll({key} -> ({key} IS NOT NULL AND ({key_proof})), mapKeys({source}))"
        item_proof = _invoke(bind, ("mapvalue",), prove, item, source_value, target_value)
        valid_values = f"arrayAll({item} -> ({item_proof}), mapValues({source}))"
        return f"mapFromArrays({keys}, {values})", f"({valid_keys} AND {valid_values})"
    entry = "_atk_nested_entry"
    key, item = f"{entry}[1]", f"{entry}[2]"
    key_value = _invoke(bind, ("mapkey",), convert, key, source_key, target_key)
    converted_key = f"CAST({key_value} AS {target_key})"
    converted_value = _invoke(bind, ("mapvalue",), convert, item, source_value, target_value)
    entries = f"map_entries({source})"
    key_proof = _invoke(bind, ("mapkey",), prove, key, source_key, target_key)
    item_proof = _invoke(bind, ("mapvalue",), prove, item, source_value, target_value)
    valid = f"({converted_key} IS NOT NULL AND ({key_proof}) AND ({item_proof}))"
    proof = f"all_match({entries}, {entry} -> {valid})"
    if not map_key_conversion_is_injective(source_key, target_key, backend, backend):
        keys = f"transform({entries}, {entry} -> {converted_key})"
        unique = f"cardinality(array_distinct({keys})) = cardinality({entries})"
        proof = f"({proof} AND {unique})"
    converted = f"transform({entries}, {entry} -> ROW({converted_key}, {converted_value}))"
    return f"map_from_entries({converted})", proof
