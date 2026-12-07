"""Native copying checks the old GP cursor's actual decoder dependencies."""

from __future__ import annotations

import importlib.util
import json
from datetime import timezone

import pytest
from analytics_toolkit.sql.backends.gp import native_source_decoders as decoders
from analytics_toolkit.sql.backends.type_resolution import resolve_profile
from analytics_toolkit.sql.backends.value_profiles import ColumnProfile
from analytics_toolkit.sql.connection.errors import InvalidSqlInputError
from psycopg2 import _psycopg, extensions


class MetadataConnection:
    def __init__(self, *, local=None, cursor_local=None, result=(90001,), factory=timezone):
        self.string_types = local
        self.cursor_local = cursor_local
        self.result = result
        self.factory = factory
        self.queries = []
        self.closed = 0
        self.mutations = []

    def cursor(self):
        connection = self

        class Cursor:
            string_types = connection.cursor_local
            tzinfo_factory = connection.factory

            def execute(self, query, parameters):
                assert query == "SELECT %s::regtype::oid"
                connection.queries.append(parameters)

            def fetchone(self):
                return connection.result

            def fetchall(self):
                pytest.fail("decoder inspection must never fetch source rows")

            def fetchmany(self, _size=None):
                pytest.fail("decoder inspection must never fetch source rows")

            def close(self):
                connection.closed += 1

        return Cursor()


def _custom(oid):
    def offset(value, _cursor):
        return None if value is None else int(value) + 1

    return extensions.new_type((oid,), "OWNER_OFFSET_INT", offset), offset


def test_actual_registered_int_callback_changes_old_valid_assignment_but_guard_precedes_mutation(
    monkeypatch,
):
    caster, callback = _custom(23)
    # C typecast.c decodes UTF8 text then invokes this retained Python callback.
    # Do not invoke its C wrapper without a live cursor/connection ABI.
    value = callback("1", None)
    profile = ColumnProfile(native_type="INTEGER", source_backend="gp")
    profile.add(value)
    resolved = resolve_profile(
        profile, "gp", source_type="INTEGER", source_backend="gp", authoritative_type="INTEGER"
    )
    assert resolved.convert(value) == 2
    assert caster == _psycopg.INTEGER  # OID equality would incorrectly bless this callback.
    monkeypatch.setitem(extensions.string_types, 23, caster)
    connection = MetadataConnection()

    def create_checkpoint():
        decoders.capture_source_decoders(connection, ["INTEGER"])
        connection.mutations.append("create checkpoint")

    with pytest.raises(InvalidSqlInputError, match="custom Greenplum decoder for OID 23"):
        create_checkpoint()
    assert connection.mutations == []
    assert connection.queries == []
    assert connection.closed == 1


def test_callbacks_registered_before_helper_import_do_not_become_the_default_baseline(monkeypatch):
    caster, _callback = _custom(23)
    monkeypatch.setitem(extensions.string_types, 23, caster)
    spec = importlib.util.spec_from_file_location(
        "analytics_toolkit.sql.backends.gp._decoder_probe", decoders.__file__
    )
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    with pytest.raises(InvalidSqlInputError, match="OID 23"):
        module.capture_source_decoders(MetadataConnection(), ["INTEGER"])


@pytest.mark.parametrize("scope", ["connection", "cursor"])
def test_effective_registry_precedence_rejects_actual_callback(scope):
    caster, _callback = _custom(23)
    connection = MetadataConnection(
        local={23: caster} if scope == "connection" else {23: _psycopg.INTEGER},
        cursor_local={23: caster} if scope == "cursor" else None,
    )
    with pytest.raises(InvalidSqlInputError, match="OID 23"):
        decoders.capture_source_decoders(connection, ["INTEGER"])


def test_cursor_stock_decoder_shadows_custom_connection_and_global_registration(monkeypatch):
    caster, _callback = _custom(23)
    monkeypatch.setitem(extensions.string_types, 23, caster)
    connection = MetadataConnection(local={23: caster}, cursor_local={23: _psycopg.INTEGER})
    assert decoders.capture_source_decoders(connection, ["INTEGER", "INTEGER"]) == (
        ("effective", 23, "INTEGER"),
    )
    assert connection.queries == []
    assert connection.closed == 1


def test_stock_connection_decoder_shadows_unused_global_callback(monkeypatch):
    monkeypatch.setitem(extensions.string_types, 23, _custom(23)[0])
    connection = MetadataConnection(local={23: _psycopg.INTEGER})
    assert decoders.capture_source_decoders(connection, ["INTEGER"]) == (
        ("effective", 23, "INTEGER"),
    )


def test_unknown_alias_uses_its_actual_cursor_oid_instead_of_text_carrier_oid():
    receipt = decoders.capture_source_decoders(MetadataConnection(), ['"pg_catalog"."unknown"'])
    assert receipt == (("effective", 705, "UNKNOWN"),)


def test_toolkit_overrides_and_exact_array_leaf_codecs_ignore_unused_registrations(monkeypatch):
    for oid in (114, 3802, 1083, 1186, 1700, 16, 23, 2950, 1007):
        monkeypatch.setitem(extensions.string_types, oid, _custom(oid)[0])
    assert (
        decoders.capture_source_decoders(
            MetadataConnection(),
            [
                "JSON",
                "JSONB",
                "TIME",
                "INTERVAL",
                "NUMERIC",
                "INTEGER[]",
                "BOOLEAN[]",
                "UUID[]",
                "TEXT[]",
            ],
        )
        == ()
    )


def test_array_delegated_leaf_uses_global_registry_even_when_cursor_and_connection_shadow_it(
    monkeypatch,
):
    caster, _callback = _custom(1082)
    monkeypatch.setitem(extensions.string_types, 1082, caster)
    connection = MetadataConnection(local={1082: _psycopg.DATE}, cursor_local={1082: _psycopg.DATE})
    with pytest.raises(InvalidSqlInputError, match="OID 1082"):
        decoders.capture_source_decoders(connection, ["DATE[]"])


def test_wire_float_and_exact_binary_array_require_different_effective_dependencies(monkeypatch):
    caster, _callback = _custom(17)
    monkeypatch.setitem(extensions.string_types, 17, caster)
    connection = MetadataConnection(cursor_local={17: _psycopg.BINARY})
    assert decoders.capture_source_decoders(connection, ["REAL", "DOUBLE PRECISION[]"]) == (
        ("effective", 17, "BINARY"),
    )
    with pytest.raises(InvalidSqlInputError, match="OID 17"):
        decoders.capture_source_decoders(connection, ["BYTEA[]"])


def test_resolved_domain_float_reuses_wire_metadata_without_oid_query():
    connection = MetadataConnection()
    receipt = decoders.capture_source_decoders(
        connection,
        ["public.float_domain"],
        policies={"public.float_domain": {"resolved_type": "DOUBLE PRECISION[]"}},
    )
    assert receipt == (("effective", 17, "BINARY"),)
    assert connection.queries == []


@pytest.mark.parametrize(
    "native",
    [
        "TIMESTAMP WITH TIME ZONE",
        "TIME WITH TIME ZONE",
        "TIME WITH TIME ZONE[]",
        "TIMESTAMP WITH TIME ZONE[]",
    ],
)
def test_aware_temporal_carriers_guard_cursor_timezone_factory(native):
    connection = MetadataConnection(factory=lambda _offset: timezone.utc)
    with pytest.raises(InvalidSqlInputError, match="custom Greenplum decoder"):
        decoders.capture_source_decoders(connection, [native])
    receipt = decoders.capture_source_decoders(MetadataConnection(), [native])
    assert ("cursor", 0, "datetime.timezone") in receipt


def test_unused_timezone_factory_is_not_a_dependency():
    assert decoders.capture_source_decoders(
        MetadataConnection(factory=object()), ["TIMESTAMP", "DATE"]
    ) == (("effective", 1082, "DATE"), ("effective", 1114, "DATETIME"))


@pytest.mark.parametrize(
    ("native", "oid"),
    [
        ("TIME WITH TIME ZONE[]", 1270),
        ("MACADDR[]", 1040),
        ("INT2VECTOR[]", 1006),
        ("OIDVECTOR[]", 1013),
    ],
)
def test_legacy_arrays_guard_the_original_array_caster(native, oid):
    connection = MetadataConnection(cursor_local={oid: _custom(oid)[0]})
    with pytest.raises(InvalidSqlInputError, match=f"OID {oid}"):
        decoders.capture_source_decoders(connection, [native])


def test_uuid_and_unknown_raw_type_have_no_default_callback_but_reject_arbitrary_new_one():
    assert decoders.capture_source_decoders(MetadataConnection(), ["UUID"]) == (
        ("effective", 2950, "RAW_TEXT"),
    )
    connection = MetadataConnection(cursor_local={2950: _custom(2950)[0]})
    with pytest.raises(InvalidSqlInputError, match="OID 2950"):
        decoders.capture_source_decoders(connection, ["UUID"])
    unknown = MetadataConnection()
    assert decoders.capture_source_decoders(
        unknown,
        ["public.opaque"],
        type_oids={"public.opaque": 90001},
        policies={"public.opaque": {"raw_text": True}},
    ) == (("effective", 90001, "RAW_TEXT"),)
    assert unknown.queries == []


@pytest.mark.parametrize("result", [None, (), (1, 2)])
def test_missing_oid_metadata_closes_owned_cursor_without_source_reads(result):
    connection = MetadataConnection(result=result)
    with pytest.raises(InvalidSqlInputError, match="type metadata"):
        decoders.capture_source_decoders(connection, ["public.opaque"])
    assert connection.closed == 1


def test_standalone_unknown_metadata_uses_stock_metadata_decoders(monkeypatch):
    monkeypatch.setattr(decoders, "_native_float_kind", lambda _connection, _oid: None)
    connection = MetadataConnection()
    receipt = decoders.capture_source_decoders(connection, ["public.opaque"])
    assert receipt == (
        ("effective", 90001, "RAW_TEXT"),
        ("metadata", 18, "STRING"),
        ("metadata", 26, "ROWID"),
    )
    assert connection.queries == [("public.opaque",)]
    assert json.loads(json.dumps(receipt))


def test_unknown_oid_metadata_itself_cannot_use_an_offset_registry_callback():
    connection = MetadataConnection(cursor_local={26: _custom(26)[0]})
    with pytest.raises(InvalidSqlInputError, match="OID 26"):
        decoders.capture_source_decoders(connection, ["public.opaque"])
    assert connection.queries == []
    assert connection.closed == 1


def test_standalone_unknown_float_metadata_uses_wire_dependency(monkeypatch):
    monkeypatch.setattr(decoders, "_native_float_kind", lambda _connection, _oid: (8, None))
    receipt = decoders.capture_source_decoders(MetadataConnection(), ["public.float_domain"])
    assert ("effective", 17, "BINARY") in receipt
    assert all(oid != 90001 for _scope, oid, _token in receipt)


def test_retry_requires_same_only_used_source_decoder_receipt():
    connection = MetadataConnection()
    receipt = decoders.capture_source_decoders(connection, ["INTEGER"])
    decoders.require_source_decoders(connection, ["INTEGER"], receipt)
    with pytest.raises(InvalidSqlInputError, match="differs from the native checkpoint"):
        decoders.require_source_decoders(connection, ["BIGINT"], receipt)
    assert connection.queries == []
