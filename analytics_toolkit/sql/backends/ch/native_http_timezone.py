"""Stock HTTP SDK timezone-provider metadata, without reading query rows."""

from __future__ import annotations

from datetime import timezone
from importlib import import_module
from typing import Any, cast

from pytz.tzinfo import BaseTzInfo

from analytics_toolkit.sql.core.temporal_zones import ZoneInfo


def resolve_http_timezone(name: str) -> Any:
    module_name = "clickhouse_connect.driver.tzutil"
    try:
        module = import_module(module_name)
    except ModuleNotFoundError as exc:
        if exc.name != module_name:
            raise
        module = None
    resolver = getattr(module, "resolve_zone", None)
    if resolver is not None:
        return resolver(name)
    from pytz import timezone as pytz_timezone  # noqa: PLC0415 -- legacy SDK.

    return pytz_timezone(name)


def timezone_provider(zone: Any) -> dict[str, Any]:
    if zone is None:
        return {"kind": "naive"}
    if isinstance(zone, cast("type[object]", ZoneInfo)):
        return {"kind": "zoneinfo"}
    if isinstance(zone, BaseTzInfo):
        return {"kind": "pytz"}
    if isinstance(zone, timezone):
        offset = zone.utcoffset(None)
        return {
            "kind": "fixed",
            "seconds": int(offset.total_seconds()),
            "label": zone.tzname(None),
        }
    from analytics_toolkit.sql.connection.errors import InvalidSqlInputError  # noqa: PLC0415

    message = "HTTP timezone provider cannot be certified; use explicit SQL conversion."
    raise InvalidSqlInputError(message)


def http_timezone_metadata(context: Any, active: Any) -> dict[str, Any]:
    return {
        "dynamic_schema_timezone_provider": timezone_provider(
            resolve_http_timezone("Europe/Berlin")
        ),
        "dynamic_default_timezone_provider": timezone_provider(active),
        "dynamic_column_timezone_providers": {
            name: timezone_provider(zone) for name, zone in (context.column_tzs or {}).items()
        },
    }
