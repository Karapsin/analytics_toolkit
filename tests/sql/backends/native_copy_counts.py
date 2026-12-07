"""Native proof aggregates fail closed without changing ordinary count routes."""

from __future__ import annotations

from decimal import Decimal
from types import MethodType, SimpleNamespace

import pytest
from analytics_toolkit.sql.backends import native_copy_validation, source_count
from analytics_toolkit.sql.backends.ch import codec_registry
from analytics_toolkit.sql.backends.native_copy_validation import validate_native_copy
from analytics_toolkit.sql.connection.errors import InvalidSqlInputError

pytestmark = pytest.mark.usefixtures("scalar_proof")


class CountConnection:
    def __init__(self, row):
        self.row = row
        self.statements = []
        self.closed = 0

    def cursor(self):
        return SimpleNamespace(
            execute=self.statements.append, fetchone=lambda: self.row, close=self.close
        )

    def close(self):
        self.closed += 1


def _adapter(backend="gp"):
    adapter = SimpleNamespace(
        backend=backend,
        quote_identifier=lambda name: f'"{name}"',
        build_source_count_sql=lambda query, **kwargs: f"SELECT COUNT(*) FROM ({query}) AS probe",
    )
    adapter.count_source_rows = MethodType(source_count.count_source_rows, adapter)
    return adapter


@pytest.fixture
def scalar_proof(monkeypatch):
    monkeypatch.setattr(
        native_copy_validation, "native_copy_condition", lambda *args, **kwargs: "FALSE"
    )
    monkeypatch.setattr(
        native_copy_validation, "native_copy_expression", lambda *args, **kwargs: '"payload"'
    )


@pytest.mark.parametrize(
    "row", [None, [], [0, 1], [None], [0.0], [True], ["0"], [Decimal("NaN")], [Decimal("0.5")]]
)
def test_absent_or_malformed_native_count_never_certifies_conversion(row):
    connection = CountConnection(row)
    with pytest.raises(InvalidSqlInputError, match="aggregate count"):
        validate_native_copy(
            _adapter(), connection, "owned", {"payload": "INTEGER"}, {"payload": "SMALLINT"}
        )
    assert len(connection.statements) == connection.closed == 1
    # The scope resets on the failure, so ordinary count callers retain their
    # existing absent-row contract.
    assert _adapter().count_source_rows(CountConnection(None), "SELECT 1") == 0


@pytest.mark.parametrize("value", [0, Decimal(0)])
def test_present_exact_zero_certifies_conversion(value):
    validate_native_copy(
        _adapter(),
        CountConnection([value]),
        "owned",
        {"payload": "INTEGER"},
        {"payload": "SMALLINT"},
    )


@pytest.mark.parametrize("value", [-1, 1, Decimal(2)])
def test_any_nonzero_signed_representation_fails_proof(value):
    with pytest.raises(InvalidSqlInputError, match="not lossless"):
        validate_native_copy(
            _adapter(),
            CountConnection([value]),
            "owned",
            {"payload": "INTEGER"},
            {"payload": "SMALLINT"},
        )


def test_custom_used_uint64_control_codec_is_rejected_before_count_execution(
    monkeypatch,
):
    inspected = []

    def issue(driver, types):
        inspected.append((driver, tuple(types)))
        return "Custom UInt64 control decoder"

    monkeypatch.setattr(codec_registry, "used_codec_registry_issue", issue)
    connection = CountConnection([0])
    with pytest.raises(InvalidSqlInputError, match="Custom UInt64"):
        validate_native_copy(
            _adapter("ch"),
            connection,
            "owned",
            {"payload": "Bool"},
            {"payload": "Int8"},
            context={"driver": "http"},
        )
    assert inspected == [("http", ("UInt64",))]
    assert connection.statements == []
