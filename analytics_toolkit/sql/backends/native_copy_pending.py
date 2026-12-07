"""Fail closed for native text encodings whose serialization policy is unresolved."""

from __future__ import annotations

from typing import Any

from analytics_toolkit.sql.connection.errors import InvalidSqlInputError

from .ch.native_text_formats import require_native_numeric_source_formats
from .native_copy_types import copy_type
from .native_text_dispatch import native_text_copy_expression
from .type_resolution import integer_domain, parse_native_type

_TEXT = {"string", "text", "varchar", "char", "character", "character varying", "fixedstring"}
_PLAIN = {"decimal", "numeric", "dec", "uuid", "ipv4", "inet", "cidr"}


def require_supported_native_text_copy(
    adapter: Any,
    source_types: dict[str, str],
    target_types: dict[str, str],
    *,
    context: dict[str, Any] | None = None,
) -> None:
    """Never publish database CAST text in place of a required exact encoding."""
    for name, target_type in target_types.items():
        if parse_native_type(copy_type(adapter.backend, target_type)).base.name not in _TEXT:
            continue
        source_type = source_types[name]
        if adapter.backend == "ch":
            require_native_numeric_source_formats(name, source_type, context)
        if (
            native_text_copy_expression(
                adapter, adapter.quote_identifier(name), source_type, target_type, context=context
            )
            is not None
        ):
            continue
        source_name = parse_native_type(source_type).base.name
        if adapter.backend != "ch" and (
            (source_name in _TEXT and adapter.backend != "ch")
            or source_name in _PLAIN
            or integer_domain(source_type, backend=adapter.backend) is not None
        ):
            continue
        message = (
            f"Native exact text serialization for {source_type!r} is not implemented; "
            "use explicit SQL conversion before writing; query rows cannot fall back to Python."
        )
        raise InvalidSqlInputError(message)
