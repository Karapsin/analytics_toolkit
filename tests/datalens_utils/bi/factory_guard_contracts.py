"""Offline factory validation keeps authentication and deployment boundaries explicit."""

from contextlib import nullcontext
from types import SimpleNamespace

import pytest
from analytics_toolkit.datalens_utils import bi_connections, bi_containers
from analytics_toolkit.datalens_utils.auth import client as auth
from analytics_toolkit.datalens_utils.deployment import BIProjectDeployment, TargetLocation
from analytics_toolkit.datalens_utils.errors import DataLensConfigurationError, DataLensUtilsError


@pytest.mark.parametrize(
    ("kind", "reference"), [("unknown", "id"), ("workbook", "unknown"), ("path", "key")]
)
def test_target_locations_cannot_mix_folder_and_workbook_references(kind, reference):
    with pytest.raises(DataLensConfigurationError, match=r"target location|Folder targets"):
        TargetLocation(kind, "target", reference)


@pytest.mark.parametrize(
    "options",
    [
        {"target": "folder"},
        {"installation": "unknown"},
        {"installation": "enterprise", "base_url": "https://user:password@example.test"},
    ],
)
def test_invalid_deployment_is_rejected_before_client_creation(options):
    values = {"target": TargetLocation.path("Users/team"), **options}
    with pytest.raises(
        DataLensConfigurationError, match=r"target must|installation must|without credentials"
    ):
        BIProjectDeployment("Dashboard", **values)


@pytest.mark.parametrize("installation", ["yc", "enterprise"])
def test_explicit_authentication_reference_uses_the_selected_sdk_provider(
    monkeypatch, installation
):
    monkeypatch.setenv("ATK_TEST_DATALENS_TOKEN", "synthetic-token")
    deployment = SimpleNamespace(
        base_url="https://enterprise.example.test", token_env="ATK_TEST_DATALENS_TOKEN"
    )
    state = SimpleNamespace(
        runtime={
            "installation": installation,
            "organization_id": "synthetic-org",
            "request_interval_seconds": 0,
        },
        deployment=deployment,
        client_factory=None,
    )
    monkeypatch.setattr(auth, "session", lambda: state)
    factories = []

    def factory(**kwargs):
        factories.append(kwargs)
        return nullcontext("offline-client")

    monkeypatch.setattr(auth, "DataLensClientYC", factory)
    monkeypatch.setattr(auth, "DataLensClientEnterprise", factory)
    with auth.datalens_client() as client:
        assert client == "offline-client"
    assert len(factories) == 1
    assert "auth" in factories[0]
    assert ("base_url" in factories[0]) is (installation == "enterprise")
    monkeypatch.delenv("ATK_TEST_DATALENS_TOKEN")
    missing_auth = pytest.raises(
        DataLensUtilsError, match="Missing authentication environment reference"
    )
    with missing_auth, auth.datalens_client():
        pytest.fail("A missing environment reference must not yield a client")


def test_connector_metadata_allowlist_and_embedded_url_credentials_are_rejected():
    builder = SimpleNamespace(fields_help=lambda: {"url": {}, "unsupported_field": {}})
    for parameters, message in [
        ({"unsupported_field": "value"}, "nonsecret metadata allowlist"),
        ({"url": "https://user:password@example.test"}, "URLs must not contain credentials"),
        ({"url": "https://example.test?api_key=synthetic"}, "URLs must not contain credentials"),
    ]:
        with pytest.raises(DataLensConfigurationError, match=message):
            bi_connections.validate_connection_fields(builder, {"parameters": parameters})


@pytest.mark.parametrize(
    "definition",
    [
        {"family": "wizard", "type": "missing"},
        {"family": "wizard", "type": "line", "links": {"dataset": "sales"}},
    ],
)
def test_chart_factory_inventory_does_not_imply_multi_dataset_capability(definition):
    client = SimpleNamespace(
        INSTALLATION="yacloud", capabilities={"chart_factories": {"wizard": ["line"]}}
    )
    with pytest.raises(DataLensUtilsError):
        bi_connections.validate_factory(
            client, SimpleNamespace(kind="chart", definition=definition), None
        )


def test_workbook_resolution_checks_the_returned_identifier(monkeypatch):
    deployment = BIProjectDeployment("Dashboard", TargetLocation.workbook(by_id="expected"))
    monkeypatch.setattr(
        bi_containers, "current_session", lambda: SimpleNamespace(deployment=deployment)
    )
    client = SimpleNamespace(
        get=SimpleNamespace(workbook=lambda **_kwargs: SimpleNamespace(id="wrong"))
    )
    with pytest.raises(DataLensUtilsError, match="workbook identity differs"):
        bi_containers.resolve_location(client, {})
