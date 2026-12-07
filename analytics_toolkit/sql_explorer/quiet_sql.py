"""Parse private editor SQL without SQLGlot's raw-command fallback logging."""

from __future__ import annotations

from functools import lru_cache
from typing import Any, cast

from sqlglot import Dialect, exp
from sqlglot.errors import ParseError


class _QuietCommands:
    def _warn_unsupported(self) -> None:
        """A supported parser fallback must not print private editor text."""


@lru_cache(maxsize=16)
def _parser_type(base: type[Any]) -> type[Any]:
    return type("PrivateEditorParser", (_QuietCommands, base), {})


def quiet_parse(sql: str, *, read: Any = None, into: Any = None) -> list[exp.Expression | None]:
    dialect = Dialect.get_or_raise(read)
    parser = _parser_type(dialect.parser_class)(dialect=dialect)
    tokens = dialect.tokenize(sql)
    result = parser.parse_into(into, tokens, sql) if into is not None else parser.parse(tokens, sql)
    return cast("list[exp.Expression | None]", result)


def quiet_parse_one(sql: str, *, read: Any = None, into: Any = None) -> exp.Expression:
    parsed = quiet_parse(sql, read=read, into=into)
    if not parsed or parsed[0] is None:
        message = "No SQL expression was parsed."
        raise ParseError(message)
    return exp.Block(expressions=parsed) if len(parsed) > 1 else parsed[0]
