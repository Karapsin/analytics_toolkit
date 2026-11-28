"""Native scalar and frozen-input boundaries reject coercion and incomplete evidence."""

import datetime as dt
from decimal import Decimal
from types import SimpleNamespace

import numpy as np
import pytest
from analytics_toolkit.sql.backends import decimal_values, native_scalars, source_codecs
from analytics_toolkit.sql.backends.ch import boolean_values as ch_boolean
from analytics_toolkit.sql.backends.ch import timestamp_keys
from analytics_toolkit.sql.backends.gp import boolean_values as gp_boolean
from analytics_toolkit.sql.backends.gp import numeric_text, temporal_assignment
from analytics_toolkit.sql.backends.gp import source_codecs as gp_codecs
from analytics_toolkit.sql.backends.trino import boolean_values as trino_boolean
from analytics_toolkit.sql.backends.trino import timestamp_capabilities as trino_timestamps
from analytics_toolkit.sql.backends.value_profiles import ColumnProfile
from analytics_toolkit.sql.core import exact_values
from analytics_toolkit.sql.dml.transfer.flow import conversion_validation
from analytics_toolkit.sql.dml.transfer.flow import storage_capabilities as storage
from analytics_toolkit.sql.execution.observation import _ObservedConnection


@pytest.mark.parametrize("boolean", [True, False])
def test_native_boolean_carriers_follow_backend_semantics(boolean):
    value = np.bool_(boolean)
    assert gp_boolean.boolean_value(value) is boolean
    assert ch_boolean.boolean_value(value) is boolean
    assert timestamp_keys.is_timestamp_key_type("Array(Tuple(UInt8, DateTime64(6)))")
    assert not timestamp_keys.is_timestamp_key_type("Array(UInt8)")


@pytest.mark.parametrize(
    ("module", "native"), [(ch_boolean, "Bool(1)"), (trino_boolean, "BOOLEAN(1)")]
)
def test_boolean_declarations_do_not_accept_parameterized_domains(module, native):
    with pytest.raises(ValueError, match=r"unparameterized|without wrapper"):
        module.is_boolean_type(native)


@pytest.mark.parametrize("value", [Decimal(1), Decimal("sNaN"), Decimal("Infinity"), "NaN"])
def test_native_decimal_nan_carrier_cannot_label_an_unrelated_value(value):
    with pytest.raises(ValueError, match="decoded quiet NaN"):
        native_scalars.NativeDecimalNaN(value)


def test_huge_decimal_declaration_fails_without_integer_string_limit_leaking():
    # Older Python parses the integer before checking the decimal domain;
    # newer Python can reject its length first. Both need a toolkit error.
    with pytest.raises(
        ValueError,
        match=r"Authoritative decimal type (?:has invalid|exceeds supported) precision or scale",
    ):
        decimal_values.validate_decimal_type("Decimal(" + "9" * 5000 + ")", "ch")


def test_gp_numeric_assignment_preserves_nan_and_array_bounds():
    handled, value = numeric_text.convert_authoritative_numeric(float("nan"), "NUMERIC")
    assert handled
    assert isinstance(value, native_scalars.NativeDecimalNaN)
    array = native_scalars.ExactArray((Decimal("Infinity"), Decimal("-Infinity")), (2,), (-1,))
    converted = numeric_text.numeric_assignment_value(array, "NUMERIC[]")
    assert converted.lower_bounds == (-1,)
    assert converted.values == ("Infinity", "-Infinity")
    assert numeric_text.numeric_assignment_value([Decimal("Infinity")], "NUMERIC[]") == ["Infinity"]


def test_gp_float_decoder_distinguishes_native_nan_from_sql_null():
    assert gp_codecs._float_value(None, None) is None
    assert isinstance(gp_codecs._float_value("NaN", None), native_scalars.NativeFloatNaN)
    assert gp_codecs._float_value("1.25", None) == 1.25


def test_cyclic_observed_source_cursor_is_rejected_without_registration():
    cursor = object.__new__(_ObservedConnection)
    object.__setattr__(cursor, "_target", cursor)
    with pytest.raises(ValueError, match="cyclic wrapper"):
        gp_codecs._registration_cursor(cursor)


def test_exact_source_cursor_requires_rendered_sql_and_delegates_connection_metadata():
    cursor = source_codecs._ExactSourceCursor("trino", None, object(), None)
    with pytest.raises(ValueError, match="already rendered SELECT"):
        cursor.execute("SELECT ?", [1])
    connection = source_codecs._ExactSourceConnection("gp", SimpleNamespace(encoding="UTF8"), None)
    assert connection.encoding == "UTF8"


@pytest.mark.parametrize("text", ["not-a-date", "10000-01-01T00:00:00.000000001"])
def test_exact_datetime_decoder_rejects_invalid_or_unrepresentable_calendar_text(text):
    with pytest.raises(ValueError, match=r"calendar encoding|sub-microsecond calendar"):
        exact_values._decode_wall_datetime(text)


def test_legacy_timezone_label_needs_an_encoded_offset():
    with pytest.raises(ValueError, match="no encoded UTC offset"):
        exact_values._decode_datetime(("2024-01-01T00:00:00", "UTC"))


def test_timestamp_nat_and_out_of_range_ticks_keep_the_exact_carrier():
    for value in (exact_values.ExactTemporal(-(2**63), 9), exact_values.ExactTemporal(10**30, 0)):
        assert value.timestamp() is value
    with pytest.raises(ValueError, match="no verifiable UTC offset"):
        exact_values._datetime_zone(
            dt.datetime(2024, 1, 1, tzinfo=dt.timezone.utc).replace(tzinfo=None), dt.timezone.utc
        )


@pytest.mark.parametrize("certified", [False, True])
def test_storage_profiles_require_certified_complete_column_coverage(certified):
    options = SimpleNamespace(input_resolution={})
    spool = SimpleNamespace(certified=certified, columns=["id"])
    with pytest.raises(ValueError, match="complete converted input profiles"):
        storage.cache_converted_profiles(options, spool, [], [])
    assert options.input_resolution == {}


def test_final_storage_profiles_require_frozen_input_and_reuse_exact_receipt():
    schema, logical = {"clock": "TIMESTAMP(3)"}, {"clock": "TIMESTAMP(6)"}
    options = SimpleNamespace(input_resolution={})
    with pytest.raises(ValueError, match="complete frozen input"):
        storage._final_profiles(options, schema, logical, {})
    profiles = {"clock": object()}
    key = ("frozen-identity", tuple(schema.items()), None)
    options.input_resolution = {
        "spool": SimpleNamespace(certified=True, identity="frozen-identity"),
        "final_storage_profiles": (key, profiles),
    }
    assert storage._final_profiles(options, schema, logical, {}) is profiles


def test_final_storage_requires_resolved_native_conversions(monkeypatch):
    monkeypatch.setattr(
        conversion_validation, "resolve_final_conversions", lambda *_args, **_kwargs: None
    )
    spool = SimpleNamespace(certified=True, identity="frozen", columns=["clock"])
    options = SimpleNamespace(
        to_db_backend="trino",
        input_resolution={"spool": spool, "resolutions": [], "source_schema": {}},
    )
    with pytest.raises(ValueError, match="resolved native conversions"):
        storage._final_profiles(
            options, {"clock": "TIMESTAMP(3)"}, {"clock": "TIMESTAMP(6)"}, {"clock": object()}
        )


@pytest.mark.parametrize(
    ("precision", "ticks", "message"),
    [(7, 1, "native precision nine"), (9, 10**30, "signed64 nanosecond")],
)
def test_iceberg_nanos_require_exact_precision_and_signed_storage_range(precision, ticks, message):
    profile = ColumnProfile()
    profile.add(exact_values.ExactTemporal(ticks, precision, wall_time=True))
    with pytest.raises(trino_timestamps.TrinoTimestampCapabilityError, match=message):
        trino_timestamps._validate_iceberg_nanos(
            {"clock": f"TIMESTAMP({precision})"}, {"clock": profile}
        )


def test_iceberg_nanos_skip_unprofiled_and_microsecond_columns():
    profile = ColumnProfile()
    profile.add(exact_values.ExactTemporal(1, 6, wall_time=True))
    trino_timestamps._validate_iceberg_nanos(
        {"missing": "TIMESTAMP(9)", "clock": "TIMESTAMP(6)"}, {"clock": profile}
    )


@pytest.mark.parametrize(
    "properties", ["", "WITH (format = 'PARQUET')", "WITH (format = 'PARQUET', format_version = 3)"]
)
def test_table_properties_do_not_infer_an_iceberg_version_from_other_settings(
    monkeypatch, properties
):
    monkeypatch.setattr(
        trino_timestamps,
        "_query",
        lambda *_args: [("CREATE TABLE iceberg.db.t (id BIGINT) " + properties,)],
    )
    expected = {"format_version": "3"} if "format_version" in properties else {}
    assert trino_timestamps._stored_properties(object(), '"iceberg"."db"."t"') == expected


def test_gp_temporal_assignment_defers_text_and_precision_only_for_native_types():
    assert not temporal_assignment.contains_temporal_type("public.custom")
    assert not temporal_assignment.temporal_text_value_required("unrelated", "public.custom")
    assert (
        temporal_assignment.temporal_assignment_value("unrelated", "public.custom") == "unrelated"
    )
    value = native_scalars.ExactArray(("2024-01-01 00:00:00",), (1,), (-2,))
    assert temporal_assignment.temporal_text_value_required(value, "TIMESTAMP[]")
    profile = ColumnProfile()
    profile.add(dt.timedelta(microseconds=1))
    assert temporal_assignment.requires_temporal_assignment(profile, "INTERVAL(0)")


def test_storage_reuses_and_deduplicates_existing_staging_names():
    state = SimpleNamespace(stage_tables=["db.stage", "db.stage"], stage_table=None)
    assert storage._stage_tables(object(), state) == [("db.stage", False)]
