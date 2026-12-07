"""Verification reports native location, parent, authored-source and schema drift."""

from types import SimpleNamespace

import pytest
from analytics_toolkit.datalens_utils import (
    BIProjectDeployment,
    DataLensProject,
    TargetLocation,
    bi_dashboard,
    bi_verification,
    recipe,
)
from analytics_toolkit.datalens_utils.errors import DataLensConfigurationError
from analytics_toolkit.datalens_utils.resources.bi_store import BIResourceStore
from analytics_toolkit.datalens_utils.session import current_session

from tests.datalens_utils._support.bi import dataset, write
from tests.datalens_utils._support.sdk import MemoryDataLens


def test_managed_connection_verification_reports_wrong_workbook_and_reference(bi_project):
    definition = {
        "mode": "managed",
        "connector": "clickhouse",
        "location": {"kind": "workbook", "value": "expected", "reference": "id"},
        "target": {"path": "wanted"},
    }
    resource = SimpleNamespace(kind="connection", definition=definition, capture=None)
    entity = SimpleNamespace(
        id="connection",
        name="Connection",
        description="",
        type="postgres",
        workbook_id="wrong",
        dir_path="other",
        raw={},
    )
    assert bi_verification.common_resource_issues(None, resource, entity, {}) == [
        "location.workbook"
    ]
    assert bi_verification.connection_issues(entity, definition) == [
        "connector",
        "reference.location",
    ]


def test_container_and_html_verification_keep_parent_and_authored_content_proofs(bi_project):
    root = bi_project.paths.project_root
    asset = root / "assets/page.html"
    asset.parent.mkdir(parents=True, exist_ok=True)
    asset.write_text("<p>Changed</p>")
    store = SimpleNamespace(
        state={"resources": {"collection:parent": {"id": "expected"}}}, internal_key=lambda key: key
    )
    resource = SimpleNamespace(kind="collection", definition={"parent": "parent"}, capture=None)
    entity = SimpleNamespace(id="child", name="Child", description="", parent_id="wrong")
    registry = SimpleNamespace(resources={"collection:child": resource})
    assert bi_verification.resource_issues(
        None, store, registry, "collection:child", {"collection:child": entity}, captured=False
    ) == ["parent"]
    resource = SimpleNamespace(
        kind="html_page", definition={"content_file": "assets/page.html"}, capture=None
    )
    entity = SimpleNamespace(
        id="page",
        name="Page",
        description="",
        saved_id="revision",
        published_id="revision",
        workbook_id=None,
        key="Offline/Variants/page",
    )
    registry.resources = {"html_page:page": resource}
    assert bi_verification.resource_issues(
        None, store, registry, "html_page:page", {"html_page:page": entity}, captured=False
    ) == ["content_file.authored_fingerprint"]
    store.state["resources"]["html_page:page"] = {
        "source_fingerprint": bi_verification.fingerprint("<p>Changed</p>")
    }
    assert (
        bi_verification.resource_issues(
            None, store, registry, "html_page:page", {"html_page:page": entity}, captured=False
        )
        == []
    )


def test_fresh_dashboard_is_created_then_reuses_its_identity_when_hiding_tabs(bi_project):
    api = MemoryDataLens()
    try:
        root = bi_project.paths.project_root
        write(root, "configs/DL objects/dashboard.json", {})
        registry = recipe.load_registry()
        store = BIResourceStore(registry)
        store.set_location(api.folder)
        sales = dataset()
        chart = (
            api.client.create.wizard_chart.line(name="Trend", location=api.folder)
            .dataset(sales)
            .x([sales.fields.by_name("category")])
            .y([sales.fields.by_name("Amount")])
            .build()
        )
        definitions = {"trend": registry.resources["chart:trend"].definition}
        dashboard = bi_dashboard.reconcile_dashboard(
            api.client,
            store,
            registry.resources["dashboard:main"],
            {"trend": chart},
            {"sales": sales},
            definitions,
        )
        assert not bi_dashboard.dashboard_issues(
            dashboard, {}, {"trend": chart}, {"sales": sales}, definitions
        )
        write(root, "configs/UI/tabs.json", {"main": {"title": "Main", "hidden": True}})
        registry = recipe.load_registry()
        store.registry = registry
        changed = bi_dashboard.reconcile_dashboard(
            api.client,
            store,
            registry.resources["dashboard:main"],
            {"trend": chart},
            {"sales": sales},
            definitions,
        )
        assert changed.id == dashboard.id
        assert changed.tabs[0].hidden
        assert sum(operation == "createDashboard" for operation, _args in api.writes) == 1
    finally:
        api.client.close()


def test_read_only_recipe_needs_captured_identity_and_object_mappings():
    with pytest.raises(DataLensConfigurationError, match="must be an object"):
        recipe.strict([], set(), "resource")
    with pytest.raises(DataLensConfigurationError, match="captured source identity"):
        recipe._validate_v2("dashboard", "dashboard:main", {"read_only": True, "id": "dashboard"})
    recipe._validate_v2(
        "dashboard",
        "dashboard:main",
        {"read_only": True, "id": "dashboard", "source_ref": "resources/dashboard.json"},
    )


def test_schema_one_cannot_silently_use_a_bi_deployment(bi_project, monkeypatch):
    monkeypatch.setitem(current_session().runtime, "schema_version", 1)
    with pytest.raises(DataLensConfigurationError, match="requires schema_version 2"):
        recipe.load_registry()


def test_named_target_workbook_precedes_every_dependent_resource(bi_project, tmp_path):
    root = bi_project.paths.project_root
    write(root, "configs/DL objects/workbooks.json", {"team": {"name": "Team"}})
    (root / "page.html").write_text("<p>Offline page</p>", encoding="utf-8")
    write(
        root,
        "configs/DL objects/html_pages.json",
        {"page": {"name": "Page", "content_file": "page.html"}},
    )
    project = DataLensProject(
        root,
        tmp_path / "workbook-runtime",
        BIProjectDeployment("Dashboard", TargetLocation.workbook(key="team")),
    )
    with project.session():
        registry = recipe.load_registry()
        for key in (
            "connection:ch",
            "dataset:sales",
            "chart:trend",
            "dashboard:main",
            "html_page:page",
        ):
            resource = registry.resources[key]
            assert "workbook:team" in resource.dependencies
            closure, _affected = registry.closure({key})
            assert closure.index("workbook:team") < closure.index(key)
