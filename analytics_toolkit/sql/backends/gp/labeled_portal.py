"""Keep toolkit labels visible while libpq fetches one bounded portal page."""

from __future__ import annotations

from numbers import Integral
from typing import TYPE_CHECKING, Any, cast

from sqlparse import lexer, tokens

from analytics_toolkit.sql.execution.cursor_cleanup import cursor_scope
from analytics_toolkit.sql.execution.observation import _ObservedConnection

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator


def with_labeled_fetch(cursor: Any, query: str) -> Any:
    from psycopg2 import extensions  # noqa: PLC0415 -- optional selected backend.

    from .source_codecs import _registration_cursor  # noqa: PLC0415 -- wrapper cycle.

    prefix = _toolkit_comments(query)
    raw = _registration_cursor(cursor)
    if prefix and isinstance(raw, extensions.cursor):
        return _LabeledPortalCursor(cursor, raw, prefix)
    return cursor


def _toolkit_comments(query: str) -> str:
    comments = []
    tokenize = cast("Callable[[str], Iterator[tuple[Any, str]]]", lexer.tokenize)
    for kind, value in tokenize(query):
        if kind in tokens.Whitespace:
            continue
        if kind not in tokens.Comment:
            break
        if value.startswith("/* analytics_toolkit "):
            comments.append(value.rstrip())
    return "\n".join(comments)


class _LabeledPortalCursor:
    def __init__(self, cursor: Any, raw: Any, prefix: str) -> None:
        self._cursor = cursor
        self._raw = raw
        self._prefix = prefix
        self._description = None

    def __getattr__(self, name: str) -> Any:
        return getattr(self._cursor, name)

    @property
    def description(self) -> Any:
        return self._description if self._description is not None else self._cursor.description

    def fetchmany(self, size: int | None = None) -> Any:
        from psycopg2 import extensions  # noqa: PLC0415 -- selected driver quoting/codecs.

        count = self._raw.arraysize if size is None else size
        if not isinstance(count, Integral) or count <= 0:
            return self._cursor.fetchmany() if size is None else self._cursor.fetchmany(size)
        try:
            with cursor_scope(self._raw.connection) as page:
                _copy_decoders(self._raw, page)
                portal = extensions.quote_ident(self._raw.name, self._raw.connection)
                statement = f"{self._prefix}\nFETCH FORWARD {int(count)} FROM {portal}"
                page.execute(statement)
                if self._description is None:
                    self._description = page.description
                rows = page.fetchmany(int(count))
        except BaseException as error:
            self._finish_submission(error)
            raise
        if not rows:
            self._finish_submission(None)
        return rows

    def _finish_submission(self, error: BaseException | None) -> None:
        if isinstance(self._cursor, _ObservedConnection):
            self._cursor._finish_submission(  # noqa: SLF001 -- same observer submission, not a second FETCH record.
                type(error) if error is not None else None,
                error,
                error.__traceback__ if error is not None else None,
            )


def _copy_decoders(source: Any, target: Any) -> None:
    from psycopg2 import extensions  # noqa: PLC0415 -- optional selected backend.

    for attribute in ("string_types", "binary_types"):
        for caster in (getattr(source, attribute, None) or {}).values():
            extensions.register_type(caster, target)
    target.tzinfo_factory = source.tzinfo_factory
