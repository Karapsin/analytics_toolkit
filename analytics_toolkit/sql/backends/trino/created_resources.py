"""Mark private Trino stages with a submitted generation token."""

from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import replace
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from sqlglot import exp, parse_one

from analytics_toolkit.sql.core.identifiers import TableIdentifier
from analytics_toolkit.sql.ddl.creation_resources import (
    CreatedResourceChangedError,
    CreatedTableResource,
    require_resource_configuration,
    resource_retention_message,
)
from analytics_toolkit.sql.execution.cursor_cleanup import cursor_scope

if TYPE_CHECKING:
    from collections.abc import Iterator

_STAGE_CREATION: ContextVar[bool] = ContextVar("trino_stage_creation", default=False)
_MARKER_PREFIX = "analytics-toolkit-owned-stage:"


@contextmanager
def stage_creation_scope() -> Iterator[None]:
    token = _STAGE_CREATION.set(True)
    try:
        yield
    finally:
        _STAGE_CREATION.reset(token)


def stage_creation_active() -> bool:
    return _STAGE_CREATION.get()


def execute_created_stage(
    adapter: Any, connection: Any, sql: str, resource: CreatedTableResource
) -> CreatedTableResource:
    create = parse_one(sql, read="trino")
    if (
        not isinstance(create, exp.Create)
        or create.args.get("exists")
        or create.args.get("replace")
    ):
        raise CreatedResourceChangedError(resource_retention_message(resource))
    marker = _MARKER_PREFIX + uuid4().hex
    properties = create.args.get("properties")
    if properties is None:
        properties = exp.Properties(expressions=[])
        create.set("properties", properties)
    properties.set(
        "expressions",
        [
            item
            for item in properties.expressions
            if not isinstance(item, exp.SchemaCommentProperty)
        ],
    )
    properties.append("expressions", exp.SchemaCommentProperty(this=exp.Literal.string(marker)))
    adapter.execute_command(connection, create.sql(dialect="trino"))
    captured = replace(resource, certificate=marker)
    require_created_resource(connection, captured)
    return captured


def require_created_resource(connection: Any, resource: CreatedTableResource) -> None:
    require_resource_configuration(resource)
    if not isinstance(resource.certificate, str) or not resource.certificate.startswith(
        _MARKER_PREFIX
    ):
        raise CreatedResourceChangedError(resource_retention_message(resource))
    table = TableIdentifier.parse(resource.name, "trino").render_quoted("trino")
    with cursor_scope(connection) as cursor:
        cursor.execute(f"SHOW CREATE TABLE {table}")
        row = cursor.fetchone()
    if row is None or len(row) != 1 or not isinstance(row[0], str):
        raise CreatedResourceChangedError(resource_retention_message(resource))
    create = parse_one(row[0], read="trino")
    comment = create.find(exp.SchemaCommentProperty)
    if comment is None or comment.this.name != resource.certificate:
        raise CreatedResourceChangedError(resource_retention_message(resource))


def drop_created_resource(adapter: Any, connection: Any, resource: CreatedTableResource) -> None:
    require_resource_configuration(resource)
    if not adapter.table_exists(connection, resource.name, connection_key=resource.connection_key):
        return
    require_created_resource(connection, resource)
    adapter.execute_command(connection, adapter.drop_table_sql(resource.name, if_exists=True))
