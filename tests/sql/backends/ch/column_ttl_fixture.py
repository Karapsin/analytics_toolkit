"""The TTL integration oracle compares exact rows under the selected read policy."""

from __future__ import annotations

from types import SimpleNamespace

import pandas as pd
import pytest
from analytics_toolkit.sql.execution.plans import SqlOperationMetadata, SqlOperationResult, SqlPlan

from tests.sql.integration.core import audit_reconfiguration as scenario

_DDL = (
    "CREATE TABLE integration.target ("
    "id UInt64 DEFAULT 7 COMMENT 'id TTL stays text', "
    "ts DateTime('UTC') DEFAULT toDateTime('2099-01-01 00:00:00', 'UTC') "
    "COMMENT 'ts comment' TTL ts + INTERVAL 1 DAY, payload String) "
    "ENGINE=MergeTree ORDER BY id"
)


def _corrupt(frame, corruption):
    if corruption == "timestamp":
        frame.loc[0, "ts"] += pd.Timedelta(days=1)
    elif corruption == "epoch":
        frame.loc[0, "ts_epoch"] += 1
    elif corruption == "payload":
        frame.loc[0, "payload"] = "changed"
    elif corruption == "dtype":
        frame["id"] = frame["id"].astype(float)
    elif corruption == "timezone":
        frame["ts"] = frame["ts"].dt.tz_localize("UTC")
    elif corruption == "missing_row":
        frame = frame.iloc[:1]
    return frame


def _invoke(monkeypatch, zone, corruption=None):
    expected = pd.DataFrame(
        {
            "id": pd.array([1, 2], dtype="UInt64"),
            "ts": [pd.Timestamp("2099-01-01", tz=zone)] * 2,
            "ts_epoch": pd.array([4070908800] * 2, dtype="UInt32"),
            "payload": ["first", "second"],
        }
    )
    if corruption is not None and corruption.startswith("seed_"):
        expected = _corrupt(expected, corruption.removeprefix("seed_"))
    state = {"reconfigured": False, "reads": 0}

    def reconfigure(_alias, _table, **options):
        if options.get("dry_run"):
            return SqlPlan("ch_reconfigure_table", options={"strategy": "pair_to_local"})
        state["reconfigured"] = True
        return SqlOperationResult(
            rows=None,
            metadata=SqlOperationMetadata(),
            data={
                "strategy": "local_to_pair",
                "row_count_validated": True,
                "cleanup_complete": True,
            },
        )

    def ddl(_alias, table):
        if not state["reconfigured"] or table.endswith("_shard"):
            return _DDL
        return _DDL.replace(" TTL ts + INTERVAL 1 DAY", "").replace(
            "ENGINE=MergeTree", "ENGINE=Distributed('core', 'integration', 'target_shard', rand())"
        )

    def read(_alias, query, **_options):
        assert "toUnixTimestamp(ts) AS ts_epoch" in query
        state["reads"] += 1
        frame = expected.copy(deep=True)
        if state["reconfigured"]:
            return _corrupt(frame, corruption)
        return frame

    monkeypatch.setattr(scenario, "integration_table", lambda *_args: "integration.target")
    monkeypatch.setattr(scenario, "_label", lambda value: value)
    monkeypatch.setattr(scenario.sql, "execute", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(scenario.sql, "extract_ddl", ddl)
    monkeypatch.setattr(scenario.sql, "read", read)
    monkeypatch.setattr(scenario.sql, "ch_reconfigure_table", reconfigure)
    registry = SimpleNamespace(table=lambda _alias, table, **_kwargs: table)
    scenario.test_local_to_pair_keeps_column_ttl_only_on_physical_storage(registry)
    assert state["reads"] == 3


@pytest.mark.parametrize("zone", [None, "UTC"])
def test_ttl_row_oracle_keeps_both_stock_utc_representations(monkeypatch, zone):
    _invoke(monkeypatch, zone)


@pytest.mark.parametrize(
    "corruption",
    [
        "timestamp",
        "epoch",
        "payload",
        "dtype",
        "timezone",
        "missing_row",
        "seed_epoch",
        "seed_payload",
    ],
)
def test_ttl_row_oracle_rejects_exact_row_or_type_changes(monkeypatch, corruption):
    with pytest.raises(AssertionError):
        _invoke(monkeypatch, None, corruption)
