"""Actual JSON wire layouts share the installed HTTP numeric format policy."""

from __future__ import annotations

import json
import struct

import pytest
from analytics_toolkit.sql.backends.ch.native_json_metadata import require_stable_json_carriers
from analytics_toolkit.sql.backends.type_resolution import resolve_profile
from analytics_toolkit.sql.backends.value_profiles import ColumnProfile
from clickhouse_connect.datatypes.base import ch_read_formats
from clickhouse_connect.datatypes.registry import get_from_name

from tests.sql.backends.ch._support.exact_transport import (
    http_dynamic_module,
    http_query_context,
    http_source,
    http_type_or_unsupported,
)
from tests.sql.backends.ch.native_text_opaque import _native_json_wire


@pytest.mark.parametrize(
    ("native", "mode", "payload", "tag", "expected"),
    [
        ("Int64", "string", struct.pack("<q", 7), b"\x0a", "7"),
        ("Float64", "string", struct.pack("<d", 1.5), b"\x0e", "1.5"),
    ],
)
def test_json_promoted_and_shared_numeric_leaves_apply_identical_global_formats(  # noqa: PLR0913 -- independent wire fixture parameters.
    native, mode, payload, tag, expected, monkeypatch
):
    if http_dynamic_module() is None:
        assert http_type_or_unsupported("Dynamic", "Dynamic") is None
        return
    datatype = get_from_name(native)
    monkeypatch.setitem(ch_read_formats, type(datatype), mode)
    outputs = []
    for promoted, shared in (("a", "z"), ("z", "a")):
        wire = _native_json_wire(
            (promoted, 0),
            (shared, 0),
            dynamic_type=native,
            dynamic_payload=payload,
            shared_payload=tag + payload,
        )
        carrier = get_from_name("JSON").read_column(http_source(wire), 1, http_query_context())[0]
        assert carrier == {"a": expected, "z": expected}
        profile = ColumnProfile(native_type="JSON", source_backend="ch")
        profile.add(carrier)
        mapping = resolve_profile(
            profile, "ch", source_type="JSON", source_backend="ch", authoritative_type="String"
        )
        outputs.append(json.loads(mapping.convert(dict(sorted(carrier.items())))))
    assert outputs[0] == outputs[1]
    context = {
        "driver": "http",
        "registered_formats": {native.lower(): mode},
        "json_paths": {("payload",): {"a": (native,), "z": (native,)}},
    }
    require_stable_json_carriers(context)


def test_json_shared_uint64_decoder_obeys_registered_signed_format(monkeypatch):
    dynamic = http_dynamic_module()
    if dynamic is None:
        assert http_type_or_unsupported("Dynamic", "Dynamic") is None
        return
    monkeypatch.setitem(ch_read_formats, type(get_from_name("UInt64")), "signed")
    carrier = dynamic.decode_shared_data_value(
        b"\x04" + struct.pack("<Q", 2**64 - 1), http_query_context()
    )
    assert carrier == -1
    profile = ColumnProfile(native_type="JSON", source_backend="ch")
    profile.add({"number": carrier})
    mapping = resolve_profile(
        profile, "ch", source_type="JSON", source_backend="ch", authoritative_type="String"
    )
    assert json.loads(mapping.convert({"number": carrier}))["value"][1][0][1] == ["int", "-1"]
