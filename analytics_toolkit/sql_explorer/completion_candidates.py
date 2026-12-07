"""Build rendered menu choices while retaining their exact source identities."""

from __future__ import annotations

from dataclasses import replace
from typing import Any

import sqlglot
from sqlglot import exp

from .completion import schema_completion_values
from .identifier_completion import completion_identifier_parts, quote_completion_name
from .quiet_sql import quiet_parse


def history_request(context: Any, text: str) -> Any:
    if not context.local_relations:
        return context.request
    scope = (
        text[: context.replacement_start]
        + "__explorer_relation__"
        + text[context.replacement_end :]
    )
    return replace(context.request, context=scope)


def relation_candidates(
    context: Any, coordinator: Any, *, catalog_only: bool = False
) -> dict[str, tuple[str, str]]:
    request = context.request
    prefix = request.prefix.casefold()
    choices: dict[str, tuple[str, str]] = {}
    catalogs_pending = (
        request.backend == "trino"
        and request.catalog is None
        and coordinator is not None
        and coordinator.known_catalogs() is None
    )
    namespace_kind = (
        "catalog" if request.backend == "trino" and request.catalog is None else "schema"
    )
    namespace_position = request.schema is None
    if coordinator is not None and namespace_position:
        namespaces = (
            coordinator.known_catalogs()
            if namespace_kind == "catalog"
            else schema_completion_values(coordinator.cached_schemas(request.catalog))
        )
        for name in namespaces or ():
            if name.casefold().startswith(prefix):
                choices[quote_completion_name(name, request.backend) + "."] = (namespace_kind, name)
    table_position = (
        not catalog_only
        and not catalogs_pending
        and not (
            request.backend == "trino" and request.catalog is not None and request.schema is None
        )
    )
    if table_position:
        for name in coordinator.cached(request) or () if coordinator is not None else ():
            if name.casefold().startswith(prefix):
                choices[quote_completion_name(name, request.backend)] = ("table", name)
    if not catalog_only and request.schema is None and request.catalog is None:
        for name in context.local_relations:
            raw = completion_identifier_parts(name, request.backend)[-1]
            if raw.casefold().startswith(prefix):
                choices[name] = ("local_table", raw)
    return _display_choices(choices)


def _display_choices(choices: dict[str, tuple[str, str]]) -> dict[str, tuple[str, str]]:
    if choices and all(kind in {"schema", "catalog"} for kind, _name in choices.values()):
        choices = {name: (kind, name) for kind, name in choices.values()}
    return dict(sorted(choices.items(), key=lambda item: (item[0].casefold(), item[0])))


def namespace_blocks_tables(context: Any, coordinator: Any, catalog_scope: Any) -> bool:
    request = context.request
    return catalog_scope == request.scope or (
        request.backend == "trino"
        and (
            (request.catalog is None and coordinator.known_catalogs() is None)
            or (request.catalog is not None and request.schema is None)
        )
    )


def automatic_keywords(
    text: str, offset: int, replacement_start: int, backend: str
) -> tuple[str, ...]:
    """Offer statement starts or SELECT clauses, not arbitrary syntax at whitespace."""
    from .completion import keyword_suggestions  # noqa: PLC0415 -- facade compatibility.

    prefix = text[replacement_start:offset]
    preceding = text[:replacement_start].strip()
    if not preceding or preceding.endswith((";", "(")):
        allowed = {"select", "insert into", "update", "delete from", "create table"}
    else:
        try:
            statement = quiet_parse(
                preceding, read={"gp": "postgres", "ch": "clickhouse"}.get(backend, backend)
            )[-1]
        except (sqlglot.errors.SqlglotError, IndexError):
            return ()
        if not isinstance(statement, exp.Select) or not statement.expressions:
            return ()
        allowed = _select_clauses(statement)
    return tuple(value for value in keyword_suggestions(prefix) if value in allowed)


def _select_clauses(statement: exp.Select) -> set[str]:
    if not (statement.args.get("from_") or statement.args.get("from")):
        return {"from"}
    for clause, choices in (
        ("limit", ()),
        ("order", ("limit",)),
        ("having", ("order by", "limit")),
        ("group", ("having", "order by", "limit")),
        ("where", ("group by", "order by", "limit")),
    ):
        if statement.args.get(clause):
            return set(choices)
    return {
        "where",
        "group by",
        "order by",
        "having",
        "join",
        "left join",
        "right join",
        "inner join",
        "limit",
    }
