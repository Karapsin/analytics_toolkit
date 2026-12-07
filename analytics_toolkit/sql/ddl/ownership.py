"""Report acknowledged CREATE ownership before readiness checks."""

from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

import sqlglot
from sqlglot import exp

from analytics_toolkit.sql.connection.errors import InvalidSqlInputError
from analytics_toolkit.sql.execution.backend_options import preflight_sql_statements

from .creation_resources import (
    CreatedTableResource,
    configuration_digest,
    execute_scoped_create,
    scoped_creation_observer,
    skipped_creation_count,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator, Sequence


@dataclass
class CreationOwnership:
    resources: list[str] = field(default_factory=list)
    acknowledged_creates: list[str] = field(default_factory=list)
    pending_resource: str | None = None
    submitted: bool = False
    scoped_resources: list[CreatedTableResource] = field(default_factory=list)


_CREATION_OWNERSHIP: ContextVar[CreationOwnership | None] = ContextVar(
    "analytics_toolkit_creation_ownership", default=None
)


@contextmanager
def capture_creation_ownership(ownership: CreationOwnership) -> Iterator[None]:
    token = _CREATION_OWNERSHIP.set(ownership)
    try:
        yield
    finally:
        _CREATION_OWNERSHIP.reset(token)


def acknowledge_created_resource(name: str) -> None:
    ownership = _CREATION_OWNERSHIP.get()
    if ownership is not None:
        ownership.submitted = True
        if name not in ownership.resources:
            ownership.resources.append(name)
        ownership.pending_resource = None


def acknowledge_created_table_resource(resource: CreatedTableResource) -> None:
    ownership = _CREATION_OWNERSHIP.get()
    if ownership is not None:
        if resource not in ownership.scoped_resources:
            ownership.scoped_resources.append(resource)
        ownership.submitted = True
        if resource.name not in ownership.resources:
            ownership.resources.append(resource.name)


def _created_table_header(sql: str, dialect: Any) -> tuple[str | None, bool, bool, bool]:
    """Parse the target header without interpreting backend-specific table bodies."""
    tokens = sqlglot.Dialect.get_or_raise(dialect).tokenize(sql)
    words = [token.text.upper() for token in tokens]
    if not words or words[0] != "CREATE" or "TABLE" not in words[:4]:
        return None, False, False, False
    table_index = words.index("TABLE") + 1
    replace = words[1:3] == ["OR", "REPLACE"]
    exists = words[table_index : table_index + 3] == ["IF", "NOT", "EXISTS"]
    if exists:
        table_index += 3
    if table_index >= len(tokens):
        return None, False, False, False
    end_index = table_index
    while end_index + 2 < len(tokens) and words[end_index + 1] == ".":
        end_index += 2
    target_sql = sql[tokens[table_index].start : tokens[end_index].end + 1]
    target = sqlglot.parse_one(target_sql, read=dialect, into=exp.Table)
    if not isinstance(target, exp.Table) or not isinstance(target.this, exp.Identifier):
        return None, False, False, False
    cluster = words[end_index + 1 : end_index + 3] == ["ON", "CLUSTER"]
    return target.sql(dialect=dialect), cluster, not exists and not replace, replace


def execute_owned_create_sqls(  # noqa: C901, PLR0913 -- ordered acknowledgments and coordinator mirrors.
    adapter: Any,
    connection: Any,
    sqls: Sequence[str],
    on_resource_created: Callable[[str], None] | None,
    *,
    on_scoped_resource_created: Callable[[CreatedTableResource], None] | None = None,
    connection_key: str | None = None,
    capture_replacements: bool = False,
) -> None:
    preflight_sql_statements(connection, sqls)
    clustered: set[str] = set()
    dialect = adapter.sqlglot_dialect
    headers = [_created_table_header(sql, dialect) for sql in sqls]
    if any(name is None for name, _cluster, _plain, _replace in headers):
        message = "Owned creation requires a statically named CREATE TABLE statement."
        raise InvalidSqlInputError(message)
    for original_sql, (name, has_cluster, original_plain_create, replaces) in zip(sqls, headers):
        sql, plain_create = original_sql, original_plain_create
        if name is not None and has_cluster:
            clustered.add(name)
        context = adapter.local_creation_context(connection, local=not has_cluster)
        ownership = (
            _CREATION_OWNERSHIP.get()
            if on_resource_created is acknowledge_created_resource
            or on_scoped_resource_created is acknowledge_created_table_resource
            else None
        )
        capture_replace = capture_replacements and replaces
        with context:
            skipped = False
            if name in clustered and not has_cluster and not plain_create:
                from analytics_toolkit.sql.backends.creation_resources import (  # noqa: PLC0415 -- actual backend mirror acquisition, independent of naming conventions.
                    cluster_creation_covers_coordinator,
                    prepare_coordinator_mirror,
                )

                if capture_replace and cluster_creation_covers_coordinator(ownership, name):
                    continue
                sql, plain_create = prepare_coordinator_mirror(adapter, connection, sql)
            if ownership is not None and name is not None:
                ownership.submitted = True
                ownership.pending_resource = name
            resource = None
            if (
                (plain_create or capture_replace)
                and name is not None
                and on_scoped_resource_created is not None
            ):
                resource = CreatedTableResource(
                    name,
                    adapter.backend,
                    connection_key=connection_key,
                    configuration_digest=configuration_digest(connection_key),
                )
                with scoped_creation_observer(on_scoped_resource_created):
                    before_skipped = skipped_creation_count()
                    execute_scoped_create(
                        adapter, connection, sql, resource, capture_replace=capture_replace
                    )
                    skipped = skipped_creation_count() != before_skipped
            else:
                adapter.execute_command(connection, sql)
        if ownership is not None and name is not None:
            ownership.pending_resource = None
            if not skipped:
                ownership.acknowledged_creates.append(name)
        if not skipped and plain_create and name is not None and on_resource_created is not None:
            on_resource_created(name)


__all__ = ["execute_owned_create_sqls"]
