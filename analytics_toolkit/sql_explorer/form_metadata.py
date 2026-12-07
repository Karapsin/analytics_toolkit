"""Restrict form refresh events to the relation explicitly entered by the user."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, cast

from sqlglot import exp
from sqlglot.errors import SqlglotError
from sqlglot.optimizer.normalize_identifiers import normalize_identifiers

from .quiet_sql import quiet_parse_one

if TYPE_CHECKING:
    from collections.abc import Iterable

_MUTATIONS = {"create", "alter", "drop", "rename", "insert"}


def _identity(
    obj: dict[str, Any], backend: str, defaults: dict[str, Any]
) -> tuple[str | None, str | None, str] | None:
    if not isinstance(obj, dict) or obj.get("kind") not in {"table", "view"} or not obj.get("name"):
        return None
    catalog = obj.get("catalog") or (defaults.get("catalog") if backend == "trino" else None)
    schema = obj.get("schema") or defaults.get("database" if backend == "ch" else "schema")
    parts = catalog, schema, obj["name"]
    if any(part is not None and not isinstance(part, str) for part in parts):
        return None
    # Trino identifiers are case insensitive; GP parser descriptors already
    # preserve quoted spelling and fold unquoted names, as does our target parse.
    return cast(
        "tuple[str | None, str | None, str]",
        tuple(part.lower() if backend == "trino" and part is not None else part for part in parts),
    )


def form_mutation_statements(
    event: dict[str, Any], statements: Iterable[dict[str, Any]]
) -> list[dict[str, Any]]:
    context, backend = event["context"], event["backend"]
    if not isinstance(context, dict):
        return []
    name = context.get("table_name")
    if not isinstance(name, str) or not name.strip():
        return []
    defaults = context.get("metadata", {})
    if not isinstance(defaults, dict):
        return []
    dialect = {"gp": "postgres", "ch": "clickhouse"}.get(backend, backend)
    try:
        table = cast("exp.Table", quiet_parse_one(name, read=dialect, into=exp.Table))
        table = normalize_identifiers(table, dialect=dialect)
    except (SqlglotError, ValueError, TypeError, RecursionError):
        return []
    if not isinstance(table.this, exp.Identifier) or table.alias:
        return []
    target = _identity(
        {
            "kind": "table",
            "catalog": table.catalog or None,
            "schema": table.db or None,
            "name": table.name,
        },
        backend,
        defaults,
    )
    result = []
    for statement in statements:
        if statement.get("action") not in _MUTATIONS:
            continue
        objects = statement.get("objects", [])
        original_targets = statement.get("targets", [])
        targets = original_targets
        if statement["action"] == "insert" and not targets:
            # Parsed INSERT descriptors enumerate their destination first.
            targets = objects[:1]
        if target is None or not any(
            _identity(obj, backend, defaults) == target for obj in targets
        ):
            continue
        result.append(
            {
                **statement,
                "objects": [obj for obj in objects if _identity(obj, backend, defaults) == target],
                "targets": [
                    obj for obj in original_targets if _identity(obj, backend, defaults) == target
                ],
            }
        )
    return result
