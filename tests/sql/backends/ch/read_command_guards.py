"""Public reads retain structural replay guards and native SQL compatibility."""

from __future__ import annotations

import importlib

import pytest
from analytics_toolkit import sql
from analytics_toolkit.sql.execution.backend_options import backend_operation

from tests.sql._support.outage import Client


@pytest.mark.parametrize("operation", ["read", "execute_read"])
def test_final_read_command_ack_loss_keeps_structural_no_replay_guard(
    monkeypatch, outage, operation
):
    _cluster, _configure = outage
    submitted = []
    original = Client.query

    def query(client, statement, **kwargs):
        if statement.startswith("TRUNCATE TABLE"):
            submitted.append(statement)
            message = "lost acknowledgement after destructive submission"
            raise OSError(message)
        return original(client, statement, **kwargs)

    monkeypatch.setattr(Client, "query", query)
    with backend_operation() as state:
        with pytest.raises(sql.AmbiguousSqlReplaceError):
            getattr(sql, operation)(
                "ch", "TRUNCATE TABLE db.events ON CLUSTER core", retry_cnt=3, timeout_increment=0
            )
        assert state.preserve_recovery
        assert state.structural_replay_blocked
    assert len(submitted) == 1


def test_deep_public_execute_submits_without_frontend_grouping_or_ast_recursion(
    monkeypatch, outage
):
    _cluster, configure = outage
    configure(cluster_routing=None)
    outage_module = importlib.import_module("analytics_toolkit.sql.backends.ch.outage_client")
    pure_module = importlib.import_module("analytics_toolkit.sql.backends.pure_queries")

    def parser(*_args, **_kwargs):
        raise RecursionError

    monkeypatch.setattr(outage_module, "parse_one", parser)
    monkeypatch.setattr(pure_module.sqlglot, "parse", parser)
    submitted = []
    monkeypatch.setattr(
        Client, "command", lambda _client, statement, **_k: submitted.append(statement)
    )
    query = "SELECT " + "(" * 1000 + "1" + ")" * 1000
    sql.execute("ch", query, retry_cnt=1)
    assert submitted == [query]
