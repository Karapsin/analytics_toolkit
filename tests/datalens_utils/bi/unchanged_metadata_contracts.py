"""Unchanged optional metadata remains a no-op; unsupported input stays explicit."""

from contextlib import nullcontext
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import Mock

from analytics_toolkit.datalens_utils import bi_dataset_semantics as semantics
from analytics_toolkit.datalens_utils import bi_datasets as datasets
from analytics_toolkit.datalens_utils import bi_import as importing
from analytics_toolkit.datalens_utils import bi_pull_identity, recipe
from analytics_toolkit.datalens_utils.auth import client as auth

from tests.datalens_utils._support.bi import dataset


def test_unavailable_source_factory_is_reported_without_a_partial_dataset():
    context = SimpleNamespace(
        registry=SimpleNamespace(resources={}),
        proposed={"configs/DL objects/datasets.json": {}},
        report={"fidelity": [], "blockers": []},
        dataset_keys={"sales": "sales"},
        connection_keys={"ch": "ch"},
        mode="adopt",
    )
    importing.import_dataset(
        SimpleNamespace(capabilities={"dataset_sources": {}}), dataset(), context
    )
    assert context.proposed["configs/DL objects/datasets.json"] == {}
    assert context.report["blockers"] == [
        {"resource": "dataset:sales", "reason": "Source factory unavailable: CH_TABLE"}
    ]
    assert context.report["fidelity"][0]["status"] == "unsupported"


def test_new_asset_proposal_does_not_write_the_file(tmp_path):
    path = tmp_path / "new.sql"
    merged, report = {}, {"blockers": []}
    importing.merge_file("assets/new.sql", "SELECT 1", path, merged, report, legacy=False)
    assert merged == {"assets/new.sql": "SELECT 1"}
    assert not path.exists()
    assert report["blockers"] == []


def test_unchanged_security_and_filter_rules_do_not_issue_updates():
    handles = {"region": SimpleNamespace(guid="guid")}
    definition = {
        "rls": {"owned": {"field": "region", "subject_id": "user", "allowed_value": "north"}}
    }
    actual = semantics.desired_rls(definition, handles)
    update = Mock()
    datasets.configure_rls(update, SimpleNamespace(rls2=actual), definition, handles, {})
    filters = [
        {
            "id": "filter",
            "field_guid": "guid",
            "default_filters": [{"column": "guid", "operation": "EQ", "values": ["north"]}],
        }
    ]
    datasets.configure_default_filters(
        update,
        SimpleNamespace(default_filters=filters),
        {"default_filters": [{"field": "region", "operator": "EQ", "values": ["north"]}]},
        handles,
        {},
    )
    assert update.mock_calls == []


def test_optional_field_guids_and_missing_calculations_do_not_invent_bindings():
    value = {"fields": {"unowned": {}, "owned": {"guid": "remote"}}}
    bi_pull_identity.normalize_dataset(
        value, {"fields": {"unowned": {}, "owned": {"guid": "original"}}}
    )
    assert value["fields"] == {"unowned": {}, "owned": {"guid": "original"}}
    handles = semantics.field_handles(
        dataset(), {"calculations": {"Amount": {}, "Missing": {}}}, {}
    )
    assert set(handles) == {"Amount"}


def test_cache_formula_validation_and_snapshot_keep_the_authored_sql_asset(bi_project):
    root = bi_project.paths.project_root
    path = root / "assets/cache.sql"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("SELECT 1")
    files = recipe.resource_files(
        "dataset", {"cache_invalidation": {"sql_file": "assets/cache.sql"}}, root
    )
    assert files["assets/cache.sql"] == "SELECT 1"
    recipe.validate_cache(
        "dataset:sales",
        {
            "cache_invalidation": {
                "mode": "formula",
                "field": {"formula": {"formula": "MAX([region])", "guid_formula": "MAX([guid])"}},
                "filters": [
                    {"key": "region", "field": "region", "operation": "EQ", "values": ["north"]}
                ],
            }
        },
    )
    desired = semantics.cache_source({"cache_invalidation": {"mode": "off"}}, {})
    malformed = replace(dataset(), raw={"dataset": {"cache_invalidation_source": "malformed"}})
    assert not semantics.cache_matches(malformed, desired)


def test_enterprise_sdk_default_authentication_does_not_request_a_yc_token(monkeypatch):
    state = SimpleNamespace(
        runtime={"installation": "enterprise", "request_interval_seconds": 0},
        deployment=SimpleNamespace(base_url="https://enterprise.example.test", token_env=None),
        client_factory=None,
    )
    monkeypatch.setattr(auth, "session", lambda: state)
    factory = Mock(return_value=nullcontext("offline-client"))
    monkeypatch.setattr(auth, "DataLensClientEnterprise", factory)
    credentials = Mock(side_effect=AssertionError("YC credentials must remain unused"))
    monkeypatch.setattr(auth, "extract_credentials", credentials)
    with auth.datalens_client() as client:
        assert client == "offline-client"
    assert "auth" not in factory.call_args.kwargs
    credentials.assert_not_called()
