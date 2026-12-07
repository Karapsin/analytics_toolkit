"""Native SDK defaults for the next query, separate from its last query context."""

from __future__ import annotations

from typing import Any


def native_client_defaults(client: Any) -> tuple[dict[str, Any], dict[str, Any]] | None:
    """Recognize the real SDK without treating context-only wrappers as clients."""
    from clickhouse_driver import Client  # noqa: PLC0415 -- native transport only.

    if not isinstance(client, Client):
        return None
    return dict(client.client_settings), dict(client.settings)
