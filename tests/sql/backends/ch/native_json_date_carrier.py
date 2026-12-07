"""Shared JSON Date decoding keeps exact expectations for both SDK generations."""

from __future__ import annotations

import json
import struct
from datetime import date

from analytics_toolkit.sql.backends.type_resolution import resolve_profile
from analytics_toolkit.sql.backends.value_profiles import ColumnProfile
from clickhouse_connect.datatypes.registry import get_from_name

from tests.sql.backends.ch._support.exact_transport import (
    http_dynamic_module,
    http_query_context,
    http_source,
    http_type_or_unsupported,
)
from tests.sql.backends.ch.native_text_opaque import _native_json_wire


def test_http_json_date_carrier_depends_on_shared_or_promoted_wire_layout():
    dynamic = http_dynamic_module()
    if dynamic is None:
        assert http_type_or_unsupported("Dynamic", "Dynamic") is None
        return
    datatype = get_from_name("JSON")
    shared_date_supported = 0x0F in getattr(dynamic, "_BINARY_DECODER_DISCRIMINATORS", ())
    encoded_date = struct.pack("<H", 1)
    outputs = []
    for promoted, shared in (("a", "z"), ("z", "a")):
        wire = _native_json_wire(
            (promoted, 0),
            (shared, 0),
            dynamic_type="Date",
            dynamic_payload=encoded_date,
            shared_payload=b"\x0f" + encoded_date,
        )
        carrier = datatype.read_column(http_source(wire), 1, http_query_context())[0]
        assert carrier[promoted] == date(1970, 1, 2)
        if shared_date_supported:
            assert carrier[shared] == date(1970, 1, 2)
        else:
            assert carrier[shared] == b"\x0f\x01\x00"
        profile = ColumnProfile(native_type="JSON", source_backend="ch")
        profile.add(carrier)
        mapping = resolve_profile(
            profile, "ch", source_type="JSON", source_backend="ch", authoritative_type="String"
        )
        outputs.append(json.loads(mapping.convert(carrier)))
    if shared_date_supported:
        expected = [["str", "a"], ["date", "1970-01-02"]]
        other = [["str", "z"], ["date", "1970-01-02"]]
        assert outputs[0]["value"] == ["map", [expected, other]]
        assert outputs[1]["value"] == ["map", [other, expected]]
    else:
        # Legacy SDKs preserve the raw shared-path bytes; fixed SDKs decode Date.
        assert outputs[0]["value"][1][0][1] == ["date", "1970-01-02"]
        assert outputs[0]["value"][1][1][1] == ["bytes", "DwEA"]
        assert outputs[1]["value"][1][0][1] == ["date", "1970-01-02"]
        assert outputs[0] != outputs[1]
