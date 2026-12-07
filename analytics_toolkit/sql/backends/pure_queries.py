"""Conservative result-query classification for server-side streaming."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, cast

import sqlglot
from sqlglot import exp
from sqlparse import lexer, tokens

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator


def is_pure_result_query(statement: str, dialect: str) -> bool:
    """Exclude command batches, SELECT INTO and data-modifying CTEs."""
    classification_sql = _classification_sql(statement)
    if classification_sql is None:
        return False
    try:
        trees = [
            tree for tree in sqlglot.parse(classification_sql, read=dialect) if tree is not None
        ]
    except (sqlglot.errors.SqlglotError, RecursionError):
        return False
    tree = trees[0] if len(trees) == 1 else None
    root = tree
    while isinstance(root, exp.Subquery):
        root = root.this
    return (
        tree is not None
        and isinstance(root, (exp.Select, exp.SetOperation, exp.Values))
        and not tree.args.get("format")
        and not root.args.get("format")
        and not any(
            tree.find(kind) is not None
            for kind in (exp.Insert, exp.Update, exp.Delete, exp.Merge, exp.Into)
        )
    )


def _classification_sql(statement: str) -> str | None:
    """Use the lazy lexer for the prefix and SQLGlot for the complete grammar."""
    # Commands such as large INSERT ... VALUES need no full AST merely to
    # establish that their result is not a pure query, including after opening
    # parentheses. Do not tokenize their potentially large remaining payload.
    offset = 0
    tokenize = cast("Callable[[str], Iterator[tuple[Any, str]]]", lexer.tokenize)
    for token, value in tokenize(statement):
        start = offset
        offset += len(value)
        if token in tokens.Whitespace or token in tokens.Comment or value == "(":
            continue
        leading = value.upper()
        if leading == "TABLE":
            # PostgreSQL's TABLE shorthand is not parsed by SQLGlot. Parse its
            # SELECT equivalent only for classification; submit the user's SQL
            # unchanged. The parser still validates the entire relation/query.
            return statement[:start] + "SELECT * FROM " + statement[offset:]  # noqa: S608 -- classification AST only; never executed.
        return statement if leading in {"SELECT", "WITH", "VALUES"} else None
    return None
