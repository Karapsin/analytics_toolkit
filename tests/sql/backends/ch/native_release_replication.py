"""Release regressions preserve direct Keeper evidence and failure classification."""

from __future__ import annotations

from contextlib import contextmanager
from types import SimpleNamespace

import pytest
from analytics_toolkit.sql.backends.ch import replication_identity as probe
from analytics_toolkit.sql.backends.ch.outage_topology import Host
from analytics_toolkit.sql.connection.errors import ClickHouseClusterTopologyError

_SERVER = "5663bda8-44bd-4659-9b09-c3e572998f79"


def _scope():
    return SimpleNamespace(observed_instances={1: (_SERVER, 9000)}, probe_settings={})


@pytest.mark.parametrize("malformed", [False, True])
def test_direct_replica_evidence_binds_observer_and_always_closes(monkeypatch, malformed):
    observer = Host(1, 1, 1, "host", 9000)
    connection = object()
    events = []

    @contextmanager
    def host(scope, selected):
        assert selected is observer
        events.append("open")
        try:
            yield connection
        finally:
            events.append("close")

    def rows(client, statement, **options):
        assert client is connection
        assert statement == "SELECT replica metadata"
        assert options == {"settings": {}, "text_columns": (0, 1, 4, 5)}
        return [] if malformed else [("/path", "replica", 0, 0, "keeper", _SERVER, 9000)]

    monkeypatch.setattr(probe, "host_connection", host)
    monkeypatch.setattr(probe, "query_rows", rows)
    if malformed:
        with pytest.raises(ClickHouseClusterTopologyError, match="Incomplete direct replica"):
            probe._direct_replica_row(_scope(), "SELECT replica metadata", observer)
    else:
        assert probe._direct_replica_row(_scope(), "SELECT replica metadata", observer) == (
            1,
            "/path",
            "replica",
            0,
            0,
            "keeper",
            _SERVER,
            9000,
        )
    assert events == ["open", "close"]


@pytest.mark.parametrize("permission", [False, True])
def test_direct_replica_probe_preserves_or_classifies_original_failure(monkeypatch, permission):
    error = (
        PermissionError("access denied")
        if permission
        else ClickHouseClusterTopologyError("bad metadata")
    )

    @contextmanager
    def host(*_args):
        yield object()

    def rows(*_args, **_kwargs):
        raise error

    monkeypatch.setattr(probe, "host_connection", host)
    monkeypatch.setattr(probe, "query_rows", rows)
    with pytest.raises(ClickHouseClusterTopologyError) as caught:
        probe._direct_replica_row(_scope(), "SELECT replica metadata", Host(1, 1, 1, "host", 9000))
    assert (caught.value.__cause__ if permission else caught.value) is error


def test_layout_requires_evidence_for_every_selected_replica():
    with pytest.raises(
        ClickHouseClusterTopologyError, match=r"Missing replica metadata for db\.events"
    ):
        probe.require_replica_layout([Host(1, 1, 1, "host", 9000)], {}, "db.events")


def test_malformed_cross_peer_lease_evidence_is_not_reclassified(monkeypatch):
    error = ClickHouseClusterTopologyError("malformed Keeper evidence")

    @contextmanager
    def host(*_args):
        yield object()

    def rows(*_args, **_kwargs):
        raise error

    monkeypatch.setattr(probe, "host_connection", host)
    monkeypatch.setattr(probe, "query_rows", rows)
    peers = [Host(1, 1, 1, "a", 9000), Host(2, 1, 2, "b", 9000)]
    metadata = {index: (index, "/path", f"r{index}", 0, 0, "keeper") for index in (1, 2)}
    with pytest.raises(ClickHouseClusterTopologyError) as caught:
        probe._certify_direct(_scope(), peers, metadata)
    assert caught.value is error


@pytest.mark.parametrize("rows", [[], [("only-one-field",)], [(1, 2), (3, 4)]])
def test_lease_evidence_requires_one_complete_row(rows):
    with pytest.raises(ClickHouseClusterTopologyError, match="Incomplete Keeper replication lease"):
        probe._lease(rows, _SERVER)


def test_cross_peer_observers_must_see_the_same_active_lease(monkeypatch):
    servers = {1: _SERVER, 2: "00000000-0000-0000-0000-000000000002"}
    scope = SimpleNamespace(
        observed_instances={index: (server, 9000) for index, server in servers.items()},
        probe_settings={},
    )
    peers = [Host(1, 1, 1, "a", 9000), Host(2, 1, 2, "b", 9000)]
    visited = []

    @contextmanager
    def host(_scope, observer):
        visited.append(observer.position)
        yield observer

    def rows(observer, statement, **_kwargs):
        member = 1 if "/replicas/r1'" in statement else 2
        return [
            (
                servers[observer.position],
                9000,
                f"UUID_'{servers[member]}'",
                observer.position * 100 + member,
            )
        ]

    monkeypatch.setattr(probe, "host_connection", host)
    monkeypatch.setattr(probe, "query_rows", rows)
    metadata = {index: (index, "/path", f"r{index}", 0, 0, "keeper") for index in (1, 2)}
    with pytest.raises(ClickHouseClusterTopologyError, match="same live Keeper replication leases"):
        probe._certify_direct(scope, peers, metadata)
    assert visited == [1, 2]
