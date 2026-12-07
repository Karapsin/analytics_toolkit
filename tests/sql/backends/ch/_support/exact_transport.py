from __future__ import annotations

from importlib import import_module
from io import BytesIO
from struct import pack
from types import SimpleNamespace
from typing import Any


class BinaryNativeSource(BytesIO):
    def read_one(self) -> int:
        return self.read(1)[0]

    def read_strings(self, count: int, encoding: str = "utf-8") -> tuple[str, ...]:
        from clickhouse_driver.reader import read_binary_bytes  # noqa: PLC0415

        return tuple(read_binary_bytes(self).decode(encoding) for _ in range(count))


def native_context() -> Any:
    from clickhouse_driver.context import Context  # noqa: PLC0415

    context = Context()
    context.settings = {}
    context.client_settings = {
        "use_numpy": False,
        "strings_encoding": "utf-8",
        "strings_as_bytes": False,
    }
    context.server_info = SimpleNamespace(used_revision=0, get_timezone=lambda: "UTC")
    return context


def http_source(payload: bytes, close: Any = None, *, python_buffer: bool = False) -> Any:
    from clickhouse_connect.driver.buffer import ResponseBuffer  # noqa: PLC0415
    from clickhouse_connect.driver.ctypes import RespBuffCls  # noqa: PLC0415

    buffer_type = ResponseBuffer if python_buffer else RespBuffCls
    return buffer_type(SimpleNamespace(gen=iter([payload]), close=close or (lambda: None)))


def http_query_context(**kwargs: Any) -> Any:
    """Use the same UTC-naive fixture policy across HTTP driver generations."""
    from clickhouse_connect.driver.query import QueryContext  # noqa: PLC0415

    context = QueryContext(query_tz="UTC", **kwargs)
    if not callable(context.active_tz):
        context.query_tz = None
        context.active_tz = None
    return context


def http_dynamic_module() -> Any | None:
    """The legacy SDK can import and decode ordinary types without Dynamic."""
    name = "clickhouse_connect.datatypes.dynamic"
    try:
        return import_module(name)
    except ModuleNotFoundError as exc:
        if exc.name != name:
            raise
        return None


def http_type_or_unsupported(native: str, *optional_members: str) -> Any | None:
    """Exercise the real factory and certify the old SDK's unavailable branch."""
    from analytics_toolkit.sql.backends.ch.codec_registry import (  # noqa: PLC0415
        used_codec_registry_issue,
    )
    from clickhouse_connect.datatypes.registry import get_from_name  # noqa: PLC0415
    from clickhouse_connect.driver.exceptions import InternalError  # noqa: PLC0415

    try:
        return get_from_name(native)
    except InternalError as exc:
        prefix = "Unrecognized ClickHouse type base: "
        message = str(exc)
        assert message.startswith(prefix)
        member = message[len(prefix) :].split(" name:", 1)[0].strip()
        assert member in optional_members, message
        issue = used_codec_registry_issue("http", [native])
        assert issue is not None
        assert member in issue
        return None


def http_dynamic_wire(member: str, payload: bytes, extra_prefix: bytes = b"") -> bytes:
    """Match the selected SDK's Dynamic discriminator ordering from its prefix."""
    from clickhouse_connect.datatypes.registry import get_from_name  # noqa: PLC0415

    encoded = member.encode()
    prefix = pack("<Q", 2) + bytes([1, len(encoded)]) + encoded + pack("<Q", 0) + extra_prefix
    state = get_from_name("Dynamic").read_column_prefix(http_source(prefix), http_query_context())
    member_name = get_from_name(member).name
    discriminator = next(
        index for index, datatype in enumerate(state.variant_types) if datatype.name == member_name
    )
    return prefix + bytes([discriminator]) + payload
