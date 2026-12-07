"""Row-local safety for HTTP JSON paths with percent-decoded key aliases."""

from __future__ import annotations

from typing import Any, Callable


def path_collision_guard(encoded: str, checks: list[str]) -> str:
    """Keep disjoint raw aliases and reject an unprovable same-row winner."""
    if not checks[1:]:
        return encoded
    collision = "arraySum([" + ", ".join(checks) + "]) > 1"
    return (
        f"substring({encoded}, 1 + throwIf({collision}, "
        "'Decoded JSON key collision requires explicit SQL conversion'))"
    )


def bind_carrier(
    expression: str, encoder: Any, callback: Callable[[str], str | None]
) -> str | None:
    """Evaluate one decoded field once before its character/container codecs."""
    variable = encoder.source_child(encoder.variable(), expression)
    body = callback(variable)
    return (
        None if body is None else f"arrayElement(arrayMap({variable} -> {body}, [{expression}]), 1)"
    )
