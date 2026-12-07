"""Resolve the value domains used by native conversion without rewriting DDL."""

from __future__ import annotations


def copy_type(backend: str, native: str) -> str:
    """Use the same logical built-in declaration in selection and validation."""
    if backend == "ch":
        from .ch.storage_types import logical_storage_type  # noqa: PLC0415

        return logical_storage_type(native)
    if backend == "gp":
        from .gp.type_identity import canonical_builtin_type  # noqa: PLC0415

        return canonical_builtin_type(native) or native
    return native


def copy_sql(backend: str, expression: str) -> str:
    if backend == "gp":
        from .gp.native_encoder_sql import catalog_codec_sql  # noqa: PLC0415

        return catalog_codec_sql(expression)
    return expression
