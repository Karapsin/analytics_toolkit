"""Keep physical decoder provenance separate from nested conversion metadata."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from sqlglot import exp, parse_one

from .ch.native_text_read_formats import selected_source_context


def _path(source_sql: str, backend: str) -> tuple[Any, ...]:
    parsed = parse_one(
        source_sql, read={"ch": "clickhouse", "gp": "postgres"}.get(backend, backend)
    )
    return (parsed.name,) if isinstance(parsed, exp.Column) else ()


def selected_copy_context(
    backend: str, source_sql: str, context: dict[str, Any] | None
) -> dict[str, Any] | None:
    """Select a root decoder snapshot once, before lambda identifiers replace it."""
    if backend != "ch" or context is None:
        return context
    if "_native_copy_path" in context:
        return context
    selected = selected_source_context(source_sql, context)
    path = _path(source_sql, backend)
    frozen = {**selected, "_native_copy_path": path}
    if path:
        frozen.setdefault("_selected_source_column", path[0])
    return frozen


def require_nested_text_encoding(
    adapter: Any,
    column: str,
    source_type: str,
    target_type: str,
    context: dict[str, Any] | None,
) -> None:
    """Never substitute a native CAST when a nested exact codec is unavailable."""
    if context and context.get("_native_nested_conversion"):
        from .native_copy_pending import (  # noqa: PLC0415 -- dispatcher and proof initialization cycle.
            require_supported_native_text_copy,
        )

        require_supported_native_text_copy(
            adapter, {column: source_type}, {column: target_type}, context=context
        )


@dataclass
class NativeChildContexts:
    backend: str
    source_sql: str
    context: dict[str, Any] | None
    children: dict[str, dict[str, Any]] = field(default_factory=dict)

    def bind(self, child_sql: str, token: tuple[Any, ...]) -> None:
        """Bind one generated child expression without changing the parent snapshot."""
        context = self.context or {}
        path = context.get("_native_copy_path", _path(self.source_sql, self.backend))
        self.children[child_sql] = {
            **context,
            "_native_copy_path": (*path, *token),
            "_native_nested_conversion": True,
            # A generated variable is not a physical preencoded checkpoint
            # column, even when a user chose the same spelling for a column.
            "preencoded_text": (),
        }

    def get(self, child_sql: str) -> dict[str, Any] | None:
        return self.children.get(child_sql, self.context)
