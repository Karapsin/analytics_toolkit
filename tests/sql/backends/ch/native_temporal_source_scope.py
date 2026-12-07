"""Ordinary native source decoding bypasses stock JSON timezone/float behavior."""

from __future__ import annotations

import struct
from io import BytesIO

import pytest
from analytics_toolkit.sql.backends.ch.native_codec import read_column
from analytics_toolkit.sql.backends.ch.native_text_encoding import native_text_expression
from analytics_toolkit.sql.backends.type_resolution import resolve_profile
from analytics_toolkit.sql.backends.value_profiles import ColumnProfile
from analytics_toolkit.sql.core.exact_values import ExactTemporal

from tests.sql.backends.ch._support.exact_transport import native_context
from tests.sql.backends.ch._support.native_text_engine import NativeTextEngine


@pytest.mark.parametrize(
    ("native", "ticks", "scale", "packing"),
    [
        ("DateTime('Europe/Berlin')", 1711846799, 0, "<I"),
        ("DateTime64(9, 'Europe/Berlin')", 1711846799999999999, 9, "<q"),
        ("DateTime64(9, 'Europe/Berlin')", -2208988800000000000, 9, "<q"),
        ("DateTime64(9, 'Europe/Berlin')", 2224756800000000000, 9, "<q"),
        ("Array(DateTime64(9, 'Europe/Berlin'))", 1711846799999999999, 9, "<Qq"),
    ],
)
def test_ordinary_source_temporal_carriers_preserve_exact_utc_instead_of_json_decoder_rules(
    native, ticks, scale, packing
):
    context = native_context()
    context._atk_exact_source_values = True
    context.server_info.get_timezone = lambda: "Europe/Berlin"
    wire = (
        struct.pack(packing, 1, ticks)
        if native.startswith("Array")
        else struct.pack(packing, ticks)
    )
    carrier = read_column(context, native, 1, BytesIO(wire))[0]
    exact = ExactTemporal(ticks, scale, "UTC")
    assert carrier == ([exact] if native.startswith("Array") else exact)
    profile = ColumnProfile(native_type=native, source_backend="ch")
    profile.add(carrier)
    mapping = resolve_profile(
        profile, "ch", source_type=native, source_backend="ch", authoritative_type="String"
    )
    sql = native_text_expression("payload", native, context={"driver": "native"})
    assert sql is not None
    assert NativeTextEngine(carrier).run(sql) == mapping.convert(carrier)
