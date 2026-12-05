"""Native String values preserve the selected text or binary encoder mode."""

from __future__ import annotations

from copy import deepcopy
from struct import pack
from types import GeneratorType

import pytest

from tests.sql.backends.ch._support.native_string_insert import native_string_target


@pytest.mark.parametrize(
    ("native", "value", "wire"),
    [
        ("Array(String)", ["Ω"], pack("<Q", 1) + b"\x02\xce\xa9"),
        ("Tuple(String)", ("Ω",), b"\x02\xce\xa9"),
        ("Map(String, String)", {"Ω": "λ"}, pack("<Q", 1) + b"\x02\xce\xa9\x02\xce\xbb"),
        ("Array(Nullable(String))", [None, "Ω"], pack("<Q", 2) + b"\x01\x00\x00\x02\xce\xa9"),
    ],
)
@pytest.mark.parametrize("strings_as_bytes", [False, True])
def test_native_binary_string_insert_encodes_nested_unicode_under_selected_bytes_mode(
    monkeypatch, native, value, wire, strings_as_bytes
):
    store, endpoint = native_string_target(monkeypatch, {"payload": "String", "labels": native})
    store.rows.clear()
    endpoint.raw.client_settings["strings_as_bytes"] = strings_as_bytes
    rows = [(b"\xff", value)]
    original = deepcopy(rows)

    assert (
        endpoint.client.insert("sandbox.events", rows, ["payload", "labels"], ["String", native])
        == 1
    )

    assert store.wire_columns == [("payload", "String", b"\x01\xff"), ("labels", native, wire)]
    assert rows == original
    assert endpoint.insert_attempts == 1


def test_native_wire_endpoint_consumes_generator_in_driver_sized_blocks(monkeypatch):
    store, endpoint = native_string_target(monkeypatch, {"payload": "String", "labels": "String"})
    store.rows.clear()
    endpoint.raw.client_settings["insert_block_size"] = 2
    rows = [("a", "Ω"), ("b", "λ"), ("c", "π")]
    original = deepcopy(rows)
    consumed = 0
    published = []
    execute = endpoint.execute
    insert = store.insert

    def observed_execute(statement, data=None, **kwargs):
        if data is None:
            return execute(statement, data, **kwargs)
        assert isinstance(data, GeneratorType)

        def observed_rows():
            nonlocal consumed
            for row in data:
                consumed += 1
                yield row

        return execute(statement, observed_rows(), **kwargs)

    def observed_insert(names, block):
        published.append((len(block), consumed))
        return insert(names, block)

    monkeypatch.setattr(endpoint.raw, "execute", observed_execute)
    monkeypatch.setattr(store, "insert", observed_insert)

    assert (
        endpoint.client.insert("sandbox.events", rows, ["payload", "labels"], ["String", "String"])
        == 3
    )

    assert published == [(2, 2), (1, 3)]
    assert store.wire_columns == [
        ("payload", "String", b"\x01a\x01b"),
        ("labels", "String", b"\x02\xce\xa9\x02\xce\xbb"),
        ("payload", "String", b"\x01c"),
        ("labels", "String", b"\x02\xcf\x80"),
    ]
    assert store.bound_rows == rows
    assert rows == original
