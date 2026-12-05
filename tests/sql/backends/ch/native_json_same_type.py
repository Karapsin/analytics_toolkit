"""Ground the existing Python JSON writer separately from native SQL copy routing."""

from __future__ import annotations

from analytics_toolkit.sql.backends.ch.http_codec import exact_http_type
from analytics_toolkit.sql.backends.type_resolution import declared_domain_fits, resolve_profile
from analytics_toolkit.sql.backends.value_profiles import ColumnProfile
from clickhouse_connect.datatypes.base import ch_read_formats
from clickhouse_connect.datatypes.registry import get_from_name
from clickhouse_connect.driver.insert import InsertContext
from clickhouse_driver.reader import read_binary_bytes

from tests.sql.backends.ch._support.exact_transport import http_query_context, http_source
from tests.sql.backends.ch.native_text_opaque import NativeJSONBuffer, _native_json_wire


def test_http_json_same_type_profile_and_writer_preserve_decoded_numeric_string_values(monkeypatch):
    monkeypatch.setitem(ch_read_formats, type(get_from_name("Int64")), "string")
    wire = _native_json_wire(("a", 7), ("z", 2))
    datatype = exact_http_type(get_from_name("JSON"), exact_source_values=True)
    source = datatype.read_column(http_source(wire), 1, http_query_context())[0]
    assert source == {"a": "7", "z": "2"}
    assert declared_domain_fits("JSON", "JSON", "ch", source_backend="ch")

    profile = ColumnProfile(native_type="JSON", source_backend="ch")
    profile.add(source)
    resolution = resolve_profile(
        profile,
        "ch",
        source_type="JSON",
        source_backend="ch",
        authoritative_type="JSON",
        allow_pending_native_assignment=True,
    )
    assert resolution.reason == "authoritative"
    assert not resolution.native_assignment_required
    assert not resolution.text_fallback
    converted = resolution.convert(source)
    assert converted == {"a": "7", "z": "2"}

    column = get_from_name("JSON")
    context = InsertContext(
        "_native_json_writer_proof",
        ["payload"],
        [column],
        data=[[converted]],
        column_oriented=False,
    )
    context.start_column("payload")
    encoded = bytearray()
    column.write_column([converted], encoded, context)
    output = NativeJSONBuffer(encoded)
    assert int.from_bytes(output.read(8), "little") == 1
    assert read_binary_bytes(output) == b'{"a":"7","z":"2"}'
    assert output.read() == b""
