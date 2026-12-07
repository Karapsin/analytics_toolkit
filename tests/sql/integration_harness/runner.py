from __future__ import annotations

import importlib.util
import json
import types
from dataclasses import replace
from datetime import date, datetime
from pathlib import Path
from urllib.parse import urlsplit

import pytest
from analytics_toolkit.sql.backends import get_backend_adapter
from analytics_toolkit.sql.backends.ch.outage_client import OutageClient
from analytics_toolkit.sql.connection import get_connection_config

from release_routines import sql_integration
from tests.sql.integration import conftest as integration_conftest
from tests.sql.integration._support import resources as integration_resources
from tests.sql.integration.auth import auth as integration_auth
from tests.sql.integration.auth import negative as integration_auth_negative
from tests.sql.integration.core import (
    audit_encoded_values,
    audit_pair_scope,
    audit_transfer_constraints,
    clickhouse_cluster_routing,
)


@pytest.mark.parametrize(
    ("driver", "port"),
    [("http", 18123), ("native", 19000)],
)
def test_canonical_clickhouse_alias_selects_integration_driver(
    monkeypatch: pytest.MonkeyPatch,
    driver: str,
    port: int,
) -> None:
    monkeypatch.setenv("SQL_INTEGRATION_CLICKHOUSE_DRIVER", driver)

    connections = integration_conftest._integration_connections()

    assert connections["ch"]["driver"] == driver
    assert connections["ch"]["port"] == port
    assert "cluster_routing" not in connections["ch"]
    assert connections["ch_source"] == connections["ch"]
    assert connections["ch_target"] == connections["ch"]
    assert connections["ch_limited"]["driver"] == "http"


def test_clickhouse_empty_transfer_fixture_alters_both_definitions_directly(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    submitted: list[tuple[str, str, int]] = []

    def execute(alias: str, statement: str, *, retry_cnt: int) -> None:
        submitted.append((alias, statement, retry_cnt))

    monkeypatch.setattr(clickhouse_cluster_routing.sql, "execute", execute)
    clickhouse_cluster_routing._add_column_omitted_from_empty_transfer("integration.target")

    column = (
        "ADD COLUMN IF NOT EXISTS retained_value Nullable(String) DEFAULT 'retained' "
        "COMMENT 'preserve empty truncate column metadata'"
    )
    on_cluster = "ON CLUSTER integration_replicated_cluster"
    assert submitted == [
        ("ch", f"ALTER TABLE integration.target_shard {on_cluster} {column}", 1),
        ("ch", f"ALTER TABLE integration.target {on_cluster} {column}", 1),
    ]


@pytest.mark.parametrize(
    ("driver", "environment", "published_port"),
    [
        ("http", "SQL_INTEGRATION_CLICKHOUSE_REPLICA_PORT", 18124),
        ("native", "SQL_INTEGRATION_CLICKHOUSE_REPLICA_NATIVE_PORT", 19002),
    ],
)
def test_direct_clickhouse_replica_uses_its_disposable_loopback_port(
    monkeypatch: pytest.MonkeyPatch, driver: str, environment: str, published_port: int
) -> None:
    config = replace(
        get_connection_config("ch"), host="clickhouse-replica", driver=driver, secure=False
    )
    monkeypatch.delenv(environment, raising=False)
    assert integration_conftest._clickhouse_loopback(config) == replace(
        config, host="127.0.0.1", port=published_port
    )
    monkeypatch.setenv(environment, "29002")
    assert integration_conftest._clickhouse_loopback(config).port == 29002
    with pytest.raises(RuntimeError, match="outside the disposable stack"):
        integration_conftest._clickhouse_loopback(replace(config, host="unlisted-host"))


@pytest.mark.parametrize(
    ("driver", "tls_port", "hostname_port"),
    [("http", 18444, 18448), ("native", 19440, 19448)],
)
def test_clickhouse_auth_aliases_select_transport_tls_frontends(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    driver: str,
    tls_port: int,
    hostname_port: int,
) -> None:
    monkeypatch.setenv("SQL_INTEGRATION_PROFILE", "auth")
    monkeypatch.setenv("SQL_INTEGRATION_CERTS", str(tmp_path))
    monkeypatch.setenv("SQL_INTEGRATION_CLICKHOUSE_DRIVER", driver)

    connections = integration_conftest._integration_connections()

    assert connections["ch_tls"]["driver"] == driver
    assert connections["ch_tls"]["port"] == tls_port
    assert connections["ch_hostname_tls"]["port"] == hostname_port


def test_run_executes_every_profile_for_both_clickhouse_drivers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[str, str]] = []

    def fake_run_profile(**kwargs) -> int:
        calls.append((kwargs["profile"], kwargs["clickhouse_driver"]))
        return 0

    monkeypatch.setattr(sql_integration, "run_profile", fake_run_profile)
    monkeypatch.setattr(
        sql_integration,
        "_assert_transport_scenario_parity",
        lambda **_kwargs: 0,
    )

    result = sql_integration.run(
        profile="all",
        include_greenplum=True,
        clickhouse_driver="both",
    )

    assert result == 0
    assert calls == [
        (profile, driver)
        for profile in ("core", "auth", "fault", "stress")
        for driver in ("http", "native")
    ]


def test_integration_pytest_command_bounds_each_test(tmp_path: Path) -> None:
    command = sql_integration._pytest_command("core", tmp_path)

    assert f"--timeout={sql_integration.TEST_TIMEOUT_SECONDS}" in command
    assert "--timeout-method=signal" in command


def test_resource_cleanup_waits_for_a_restarted_backend(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    attempts = 0

    def drop_table(*_args, **_kwargs) -> None:
        nonlocal attempts
        attempts += 1
        if attempts <= 5:
            message = "Trino server is still initializing"
            raise RuntimeError(message)

    monkeypatch.setattr(integration_resources.sql, "drop_tables", drop_table)
    monkeypatch.setattr(integration_resources.time, "sleep", lambda _seconds: None)
    registry = integration_resources.ResourceRegistry(
        root=tmp_path,
        project=None,
        artifact_dir=tmp_path / "artifacts",
    )
    registry.table("trino", "iceberg.integration.target")

    assert registry.cleanup() == []
    assert attempts == 6


def test_browser_oauth_reopens_initiation_until_keycloak_login_is_visible() -> None:
    class Login:
        attempts = 0

        def wait_for(self, **_kwargs) -> None:
            self.attempts += 1
            if self.attempts <= 2:
                raise TimeoutError

    class Page:
        def __init__(self) -> None:
            self.login = Login()
            self.goto_calls = 0

        def goto(self, url: str, **kwargs) -> None:
            assert url == "https://oauth"
            assert kwargs == {"wait_until": "domcontentloaded"}
            self.goto_calls += 1

        def locator(self, selector: str) -> Login:
            assert selector == "#username"
            return self.login

    page = Page()

    login = integration_auth_negative._open_keycloak_login(page, "https://oauth", TimeoutError)

    assert login is page.login
    assert page.goto_calls == 3


def test_airflow_plain_http_trino_route_never_uses_basic_auth_password() -> None:
    uris = integration_auth._airflow_connection_uris(
        clickhouse_driver="http",
        include_greenplum=False,
    )

    parsed = urlsplit(uris["airflow_trino"])
    assert parsed.scheme == "http"
    assert parsed.username == "integration"
    assert parsed.password is None


@pytest.mark.parametrize(("driver", "selected_port"), [("http", 38123), ("native", 39000)])
def test_parallel_integration_uses_only_its_configured_loopback_endpoints(
    monkeypatch: pytest.MonkeyPatch, driver: str, selected_port: int
) -> None:
    monkeypatch.setenv("SQL_INTEGRATION_TRINO_PORT", "38080")
    monkeypatch.setenv("SQL_INTEGRATION_CLICKHOUSE_PORT", "38123")
    monkeypatch.setenv("SQL_INTEGRATION_CLICKHOUSE_NATIVE_PORT", "39000")
    monkeypatch.setenv("SQL_INTEGRATION_GREENPLUM_PORT", "35432")
    monkeypatch.setenv("SQL_INTEGRATION_MINIO_PORT", "39001")
    uris = integration_auth._airflow_connection_uris(
        clickhouse_driver=driver, include_greenplum=True
    )
    assert {alias: urlsplit(uri).port for alias, uri in uris.items()} == {
        "airflow_trino": 38080,
        "airflow_ch": selected_port,
        "airflow_gp": 35432,
    }
    assert all(urlsplit(uri).hostname == "127.0.0.1" for uri in uris.values())
    assert urlsplit(uris["airflow_trino"]).password is None
    assert (urlsplit(uris["airflow_ch"]).query == "driver=native") == (driver == "native")
    environment = sql_integration._test_environment(
        include_greenplum=True,
        profile="auth",
        run_id="parallel-test",
        fault_group=None,
        clickhouse_driver=driver,
    )
    assert environment["AWS_ENDPOINT_URL"] == "http://127.0.0.1:39001"
    assert environment["AWS_ENDPOINT_URL_S3"] == environment["AWS_ENDPOINT_URL"]


def test_dedicated_https_trino_basic_route_retains_authentication(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setenv("SQL_INTEGRATION_PROFILE", "auth")
    monkeypatch.setenv("SQL_INTEGRATION_CERTS", str(tmp_path))

    connection = integration_conftest._integration_connections()["trino_basic_tls"]

    assert connection["http_scheme"] == "https"
    assert connection["auth_mode"] == "basic"
    assert connection["password"] == "integration"


def test_native_profile_fails_before_compose_when_driver_is_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    real_find_spec = importlib.util.find_spec
    monkeypatch.setattr(
        sql_integration.importlib.util,
        "find_spec",
        lambda name: None if name == "clickhouse_driver" else real_find_spec(name),
    )
    monkeypatch.setattr(
        sql_integration,
        "_run",
        lambda *_args, **_kwargs: pytest.fail("compose must not start"),
    )

    assert (
        sql_integration.run_profile(
            profile="core",
            include_greenplum=False,
            clickhouse_driver="native",
        )
        == 2
    )


def test_transport_scenario_parity_rejects_different_collections(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setattr(sql_integration, "ARTIFACTS_DIR", tmp_path)
    for driver, scenarios in (
        ("http", [{"scenario_id": "same", "node_id": "test_same"}]),
        ("native", [{"scenario_id": "different", "node_id": "test_different"}]),
    ):
        directory = tmp_path / "core" / driver
        directory.mkdir(parents=True)
        (directory / "collected-scenarios.json").write_text(
            json.dumps(scenarios),
            encoding="utf-8",
        )

    assert sql_integration._assert_transport_scenario_parity(profile="core") == 1
    report = json.loads((tmp_path / "core" / "transport-parity.json").read_text())
    assert report["matches"] is False


def test_greenplum_healthcheck_waits_for_stable_final_postmaster() -> None:
    compose = sql_integration.CORE_COMPOSE_FILE.read_text(encoding="utf-8")

    assert "/usr/local/greenplum-db/bin/psql" in compose
    assert "-h 127.0.0.1" in compose
    assert "pg_postmaster_start_time()" in compose
    assert "/data/.auth-tls-ready" in compose


def test_iceberg_integration_namespaces_are_preseeded() -> None:
    init_sql = (sql_integration.INTEGRATION_DIR / "iceberg-catalog" / "init.sql").read_text(
        encoding="utf-8"
    )

    assert "('analytics_toolkit', 'integration', 'exists', 'true')" in init_sql
    assert "('analytics_toolkit', 'integration_stage', 'exists', 'true')" in init_sql
    assert integration_conftest._RUNTIME_SCHEMA_STATEMENTS == ()
    assert (
        integration_conftest._integration_connections()["trino"]["s3_transfer_staging_schema"]
        == "hive.default"
    )


def test_trino_integration_fixture_can_write_hive_and_bind_typed_partitions() -> None:
    hive_catalog = sql_integration.INTEGRATION_DIR / "trino" / "catalog" / "hive.properties"
    assert "hive.non-managed-table-writes-enabled=true" in hive_catalog.read_text(encoding="utf-8")
    template = integration_conftest._integration_connections()["trino"][
        "upsert_partition_drop_sql_template"
    ]
    statements = get_backend_adapter("trino").build_drop_upsert_partition_sqls(
        "iceberg.integration.sample",
        partition_column="event_date",
        partition_values=[date(2026, 4, 1), datetime(2026, 4, 1)],  # noqa: DTZ001 -- naive target.
        trino_partition_drop_sql_template=template,
    )
    assert statements == [
        "DELETE FROM iceberg.integration.sample WHERE \"event_date\" = DATE '2026-04-01'",
        'DELETE FROM iceberg.integration.sample WHERE "event_date" = '
        "TIMESTAMP '2026-04-01 00:00:00.000000'",
    ]


def test_clickhouse_integration_observer_submits_the_command_once(monkeypatch) -> None:
    submitted = []
    raw_command = submitted.append
    client = OutageClient(types.SimpleNamespace(command=raw_command), types.SimpleNamespace())
    adapter = get_backend_adapter("ch")
    monkeypatch.setitem(vars(adapter), "open_connection", lambda: client)
    monkeypatch.setattr(
        OutageClient, "command", lambda connection, sql: connection._client.command(sql)
    )

    with monkeypatch.context() as patch:
        observed = audit_pair_scope._observe_target_commands(patch)
        adapter.open_connection().command("ALTER TABLE disposable")
        assert observed == ["ALTER TABLE disposable"]
        assert client._client.command is raw_command

    assert submitted == ["ALTER TABLE disposable"]
    assert "command" not in vars(client)


def test_target_create_observer_covers_greenplum_transactional_creation(monkeypatch) -> None:
    submitted = []
    resource = object()
    adapter = types.SimpleNamespace(
        execute_command=lambda _connection, statement: submitted.append(statement)
    )

    def execute_owned(_adapter, _connection, statement, owned_resource):
        submitted.append(statement)
        return owned_resource

    creation_identity = audit_encoded_values.creation_identity
    monkeypatch.setattr(creation_identity, "execute_created_table", execute_owned)
    observed = audit_encoded_values._observe_target_creates(monkeypatch, adapter)
    plain = "CREATE TABLE plain_target (id BIGINT)"
    owned = "CREATE TABLE owned_target (id BIGINT)"
    read = "SELECT 1"
    adapter.execute_command(None, plain)
    assert creation_identity.execute_created_table(adapter, None, owned, resource) is resource
    adapter.execute_command(None, read)

    assert observed == [plain, owned]
    assert submitted == [plain, owned, read]


def test_transfer_observer_follows_clickhouse_column_streams(monkeypatch) -> None:
    adapter = get_backend_adapter("ch")
    batches = [("column names",), (1,)]
    monkeypatch.setattr(adapter, "execute_command", lambda *_args: None)
    monkeypatch.setattr(adapter, "iter_read_columns", lambda *_args: iter(batches))
    live, snapshot = "integration.source_rows", "integration.snapshot_rows"
    materialize = f"CREATE TABLE {snapshot} AS SELECT id FROM {live}"
    snapshot_query = f"SELECT id FROM {snapshot}"
    live_query = f"SELECT id FROM {live}"

    with audit_transfer_constraints._observe_transfer(
        monkeypatch, "gp", live, "public.target_rows"
    ) as observed:
        adapter.execute_command(None, materialize)
        assert list(adapter.iter_read_columns(None, snapshot_query)) == batches
        observed.assert_snapshot_used_once()
        assert list(adapter.iter_read_columns(None, live_query)) == batches

    assert observed.materializations == [materialize]
    assert observed.streams == [snapshot_query, live_query]
    assert observed.live_reads == [live_query]


def test_integration_connections_explicitly_activate_loopback_file(tmp_path: Path) -> None:
    def write(connections: dict[str, dict[str, object]]) -> Path:
        path = tmp_path / ".connections"
        path.write_text(json.dumps(connections), encoding="utf-8")
        return path

    try:
        activated_path = integration_conftest._activate_integration_connections(write)
        config = get_connection_config("trino")

        assert activated_path == tmp_path / ".connections"
        assert config.host == "127.0.0.1"
        assert config.catalog == "iceberg"
    finally:
        integration_conftest.general_module.set_connections_path(None)


def test_greenplum_auth_uses_native_tls_behind_tcp_passthrough() -> None:
    compose = sql_integration.AUTH_COMPOSE_FILE.read_text(encoding="utf-8")
    haproxy = (sql_integration.INTEGRATION_DIR / "haproxy" / "auth.cfg").read_text(encoding="utf-8")

    assert "configure-auth-tls.sh" in compose
    assert "SQL_INTEGRATION_REQUIRE_GP_TLS_READY" in compose
    assert "chmod 0644 /certs/server.key" in compose
    assert "bind *:19432\n" in haproxy
    assert "bind *:19432 ssl" not in haproxy


def test_auth_trino_healthchecks_do_not_require_authentication() -> None:
    compose = sql_integration.AUTH_COMPOSE_FILE.read_text(encoding="utf-8")

    assert "&auth-trino-healthcheck" in compose
    assert compose.count("*auth-trino-healthcheck") == 2
    assert "</dev/tcp/127.0.0.1/8080" in compose


def test_auth_certificates_are_streamed_as_root_instead_of_compose_cp() -> None:
    runner = sql_integration.__file__
    assert runner is not None
    source = Path(runner).read_text(encoding="utf-8")

    assert '"--user",\n                        "root"' in source
    assert 'f"/certs/{filename}"' in source
    assert '"cp",\n                        f"auth-' not in source
    assert 'f"auth-proxy:/certs/{filename}"' not in source


def test_greenplum_tls_readiness_requires_three_consecutive_connections(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    outcomes = iter([RuntimeError("recovering"), object(), object(), object()])
    closed: list[object] = []

    def connect(**_kwargs):
        outcome = next(outcomes)
        if isinstance(outcome, Exception):
            raise outcome
        return types.SimpleNamespace(close=lambda: closed.append(outcome))

    monkeypatch.setattr(
        sql_integration,
        "psycopg2",
        types.SimpleNamespace(connect=connect),
    )
    monkeypatch.setattr(sql_integration.time, "sleep", lambda _seconds: None)

    assert sql_integration._wait_for_greenplum_tls(tmp_path) == 0
    assert len(closed) == 3
    report = json.loads((tmp_path.parent / "greenplum-tls-readiness.json").read_text())
    assert report["ready"] is True
    assert len(report["attempts"]) == 4


@pytest.mark.parametrize("recover", [True, False])
def test_browser_oauth_retries_original_url_after_navigation_timeout(recover: bool) -> None:
    failures = [TimeoutError("first navigation"), TimeoutError("second navigation")]
    final_error = TimeoutError("last navigation")

    class Login:
        visible = False

        def wait_for(self, **kwargs) -> None:
            assert kwargs == {"state": "visible", "timeout": 15_000}
            self.visible = True

    class Page:
        def __init__(self) -> None:
            self.login = Login()
            self.calls = 0
            self.url = "about:blank"

        def goto(self, url: str, **kwargs) -> None:
            assert url == "https://oauth/initiate"
            assert kwargs == {"wait_until": "domcontentloaded"}
            self.calls += 1
            if self.calls <= len(failures):
                raise failures[self.calls - 1]
            if not recover:
                raise final_error
            self.url = "https://keycloak/login"

        def reload(self, **_kwargs) -> None:
            pytest.fail("a failed navigation must retry the original initiation URL")

        def locator(self, selector: str) -> Login:
            assert self.url == "https://keycloak/login"
            assert selector == "#username"
            return self.login

    page = Page()
    if recover:
        login = integration_auth_negative._open_keycloak_login(
            page, "https://oauth/initiate", TimeoutError
        )
        assert login is page.login
        assert login.visible
    else:
        with pytest.raises(TimeoutError) as exc_info:
            integration_auth_negative._open_keycloak_login(
                page, "https://oauth/initiate", TimeoutError
            )
        assert exc_info.value is final_error
        assert not page.login.visible
    assert page.calls == 3
