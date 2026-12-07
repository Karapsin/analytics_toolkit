"""Apply scalar native policies to every GP array cell without flattening shape."""

from __future__ import annotations

from typing import Any

from .native_encoder_sql import array_alias_prefix, catalog_codec_sql

_MAX_RANK = 6


def native_array_copy(  # noqa: PLR0913 -- recursive conversion and proof callbacks share one native array boundary.
    source: str,
    source_type: str,
    target_type: str,
    *,
    convert: Any,
    prove: Any,
    bind: Any = None,
) -> tuple[str, str]:
    """Rebuild each legal rectangular rank and restore its original lower bounds."""
    source_leaf, target_leaf = source_type, target_type
    while source_leaf.endswith("[]"):
        source_leaf = source_leaf[:-2]
    while target_leaf.endswith("[]"):
        target_leaf = target_leaf[:-2]
    prefix = array_alias_prefix(source, "_atk_copy_array")
    converted = [f"WHEN coalesce(array_ndims({source}), 0) = 0 THEN CAST('{{}}' AS {target_type})"]
    checks = [f"WHEN coalesce(array_ndims({source}), 0) = 0 THEN TRUE"]
    for rank in range(1, _MAX_RANK + 1):
        indexes = [f"{prefix}_i{level}" for level in range(1, rank + 1)]
        item = f"({source})" + "".join(f"[{index}]" for index in indexes)
        if bind is not None:
            bind(item, ("array",))
        value = f"CAST({convert(item, source_leaf, target_leaf)} AS {target_leaf})"
        proof = prove(item, source_leaf, target_leaf)
        # Nested ARRAY constructors preserve rectangular dimensions. Their text
        # codec quotes arbitrary strings/NULL correctly; the explicit original
        # bounds prefix restores non-1 lower bounds after construction.
        for level in range(rank, 0, -1):
            index = indexes[level - 1]
            value = (
                f"ARRAY(SELECT {value} FROM generate_subscripts({source}, {level}) "  # noqa: S608 -- compiler expressions, generated aliases and validated source metadata.
                f"AS {prefix}_s{level}({index}) ORDER BY {index})"
            )
        rebuilt = f"CAST(array_dims({source}) || '=' || CAST({value} AS TEXT) AS {target_type})"
        converted.append(f"WHEN array_ndims({source}) = {rank} THEN {rebuilt}")
        generators = ", ".join(
            f"generate_subscripts({source}, {level}) AS {prefix}_s{level}({index})"
            for level, index in enumerate(indexes, 1)
        )
        check = f"NOT EXISTS(SELECT 1 FROM {generators} WHERE NOT coalesce(({proof}), FALSE))"  # noqa: S608 -- generated aliases and native proof expressions.
        checks.append(f"WHEN array_ndims({source}) = {rank} THEN {check}")
    value = f"CASE WHEN {source} IS NULL THEN CAST(NULL AS {target_type}) {' '.join(converted)} END"
    valid = f"CASE WHEN {source} IS NULL THEN TRUE {' '.join(checks)} ELSE FALSE END"
    return catalog_codec_sql(value), catalog_codec_sql(valid)
