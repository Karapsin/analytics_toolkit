"""Failed destructive query publication retains its certified original input."""

from __future__ import annotations

from copy import deepcopy

import pytest
from analytics_toolkit import sql

from tests.conftest import DEFAULT_SQL_CONNECTIONS
from tests.sql._support.adaptive_transfer import track_spools
from tests.sql._support.query_native_assignment import install_query_native


@pytest.mark.parametrize("failure_type", [ConnectionError, KeyboardInterrupt])
def test_public_self_replacement_retains_certified_input_after_terminal_publication_failure(
    monkeypatch, write_sql_connections, capsys, failure_type
):
    configs = deepcopy(DEFAULT_SQL_CONNECTIONS)
    configs["gp"]["transfer_staging_schema"] = None
    write_sql_connections(configs)
    rows = [(1,), (2,)]
    database, _aliases, _connect = install_query_native(monkeypatch, rows, native_type="BIGINT")
    paths = track_spools(monkeypatch)
    failure = failure_type("Publication stopped after source replacement")
    submissions = []
    insert = database._insert

    def fail_target_population(tree, identity, params):
        if identity == ("sandbox", "events"):
            submissions.append(tree.copy())
            raise failure
        return insert(tree, identity, params)

    monkeypatch.setattr(database, "_insert", fail_target_population)
    try:
        with pytest.raises(failure_type, match="Publication stopped") as caught:
            sql.create_table(
                "gp",
                "sandbox.events",
                sql="SELECT payload FROM sandbox.events",
                insert_data=True,
                drop_if_exists=True,
                retry_cnt=2,
                timeout_increment=0,
            )

        assert caught.value is failure
        retained = failure.analytics_toolkit_sql_retained_query_checkpoints
        assert retained["row_count"] == len(rows)
        assert retained["final_stage"]
        assert submissions
        assert database.python_selected_rows == []
        assert database.python_reads == []
        assert paths == []
        checkpoints = {
            identity: table
            for identity, table in database.tables.items()
            if identity not in {("sandbox", "events"), ("sandbox", "source_rows")}
        }
        assert checkpoints, "Certified native self-source was discarded after mutation"
        assert any(
            table.rows == [{"payload": row[0]} for row in rows] for table in checkpoints.values()
        )
        assert "Retaining native query checkpoints" in capsys.readouterr().out
        assert database.opened
        assert len(database.closed) == len(database.opened)
    finally:
        assert paths == []
