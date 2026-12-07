"""Offline factory validation keeps authentication and deployment boundaries explicit."""

from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import Mock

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
    oauth = Mock(return_value=object())
    static_iam = Mock(return_value=object())
    yc = Mock(return_value=nullcontext("yc-client"))
    enterprise = Mock(return_value=nullcontext("enterprise-client"))
    credentials = Mock(side_effect=AssertionError("The explicit token must take precedence."))
    monkeypatch.setattr(auth, "OAuthAuthProvider", oauth)
    monkeypatch.setattr(auth, "StaticYCIAMAuthProvider", static_iam)
    monkeypatch.setattr(auth, "DataLensClientYC", yc)
    monkeypatch.setattr(auth, "DataLensClientEnterprise", enterprise)
    monkeypatch.setattr(auth, "extract_credentials", credentials)
    with auth.datalens_client() as client:
        assert client == f"{installation}-client"
    if installation == "yc":
        static_iam.assert_called_once_with(org_id="synthetic-org", token="synthetic-token")
        oauth.assert_not_called()
        yc.assert_called_once()
        assert yc.call_args.kwargs["auth"] is static_iam.return_value
        assert "base_url" not in yc.call_args.kwargs
        enterprise.assert_not_called()
    else:
        oauth.assert_called_once_with(token="synthetic-token")
        static_iam.assert_not_called()
        enterprise.assert_called_once()
        assert enterprise.call_args.kwargs["auth"] is oauth.return_value
        assert enterprise.call_args.kwargs["base_url"] == deployment.base_url
        yc.assert_not_called()
    credentials.assert_not_called()
    for spy in (yc, enterprise, oauth, static_iam):
        spy.reset_mock()
    monkeypatch.delenv("ATK_TEST_DATALENS_TOKEN")
    missing_auth = pytest.raises(
        DataLensUtilsError, match="Missing authentication environment reference"
    )
    with missing_auth, auth.datalens_client():
        pytest.fail("A missing environment reference must not yield a client")
    for spy in (yc, enterprise, oauth, static_iam, credentials):
        spy.assert_not_called()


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
