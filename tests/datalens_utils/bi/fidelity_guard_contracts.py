"""Import and editing cannot silently normalize unsupported authored metadata."""

from types import SimpleNamespace

import pytest
from analytics_toolkit.datalens_utils import bi_import_resources as resources
from analytics_toolkit.datalens_utils import bi_import_ui as ui
from analytics_toolkit.datalens_utils import bi_pull as pull
from analytics_toolkit.datalens_utils.dashboard_generation.charts import wizard
from analytics_toolkit.datalens_utils.errors import DataLensUtilsError

from tests.datalens_utils._support.bi import dataset


@pytest.mark.parametrize(
    "definition",
    [
        {"aggregated_measures": {"Total": {"field": "Amount", "aggregation": "sum"}}},
        {
            "local_fields": [
                {
                    "title": "Region",
                    "guid": "region",
                    "kind": "DIMENSION",
                    "formula": "1",
                    "cast": "string",
                    "aggregation": "sum",
                }
            ]
        },
    ],
)
def test_wizard_handles_require_stable_guid_and_dimension_semantics(definition):
    with pytest.raises(DataLensUtilsError, match=r"stable explicit GUID|measure aggregation"):
        wizard.local_fields(definition, dataset())


def test_hierarchy_members_and_aggregated_measure_declarations_cannot_drift(bi_project):
    definition = {
        "dataset": "sales",
        "hierarchies": {"Regions": {"guid": "hierarchy", "fields": ["category"]}},
    }
    chart = SimpleNamespace(
        data={
            "sources": {
                "hierarchies": [{"guid": "hierarchy", "title": "Changed", "fields": ["category"]}]
            }
        }
    )
    with pytest.raises(DataLensUtilsError, match="Hierarchy declaration or topology"):
        wizard.validate_handle_changes(chart, {"sales": dataset()}, definition)
    chart.data["sources"]["hierarchies"][0]["title"] = "Regions"
    wizard.validate_handle_changes(chart, {"sales": dataset()}, definition)
    definition = {
        "dataset": "sales",
        "aggregated_measures": {
            "Total": {"guid": "aggregate", "field": "amount", "aggregation": "sum"}
        },
    }
    chart.data = {
        "sources": {
            "updates": [
                {
                    "action": "add_field",
                    "field": {
                        "local": True,
                        "guid": "aggregate",
                        "title": "Other",
                        "source": "amount",
                    },
                }
            ]
        }
    }
    with pytest.raises(DataLensUtilsError, match="Aggregated measure declaration"):
        wizard.validate_handle_changes(chart, {"sales": dataset()}, definition)
    chart.data = {}
    wizard.validate_handle_changes(chart, {"sales": dataset()}, definition)


def test_reimport_retains_authored_source_field_and_security_rule_keys():
    entity = dataset()
    source = resources.semantic_key("source", "source-id")
    incoming = {
        "sources": {source: {"id": "source-id"}},
        "fields": {"imported": {"guid": "category", "source": source}},
        "relations": {"join": {"left": source, "right": source}},
        "rls": {"rule": {"field": "imported"}},
        "default_filters": [{"field": "imported"}],
        "cache_invalidation": {"filters": [{"field": "imported"}]},
    }
    local = {"sources": {"orders": {"id": "source-id"}}, "fields": {"region": {"guid": "category"}}}
    resources.retain_dataset_keys(entity, incoming, local, {})
    assert list(incoming["sources"]) == ["orders"]
    assert incoming["fields"] == {"region": {"guid": "category", "source": "orders"}}
    assert incoming["relations"]["join"] == {"left": "orders", "right": "orders"}
    assert incoming["rls"]["rule"]["field"] == "region"
    assert incoming["default_filters"] == [{"field": "region"}]
    assert incoming["cache_invalidation"]["filters"] == [{"field": "region"}]


def test_import_rejects_duplicate_formula_titles():
    field = dataset().fields.by_name("Amount")
    with pytest.raises(DataLensUtilsError, match="Duplicate calculated field title"):
        resources.dataset_fields(
            SimpleNamespace(fields=[field, field]),
            {"fields": {}, "calculations": {}, "parameters": {}},
            {},
        )


def test_pull_cannot_switch_cache_to_sql_without_an_authored_asset():
    entity = SimpleNamespace(
        id="sales",
        raw={"dataset": {"cache_invalidation_source": {"mode": "sql", "sql": "SELECT 1"}}},
    )
    with pytest.raises(DataLensUtilsError, match="specify a contained SQL asset"):
        pull.pull_cache(entity, {"cache_invalidation": {"mode": "off"}}, {})


@pytest.mark.parametrize(("external", "shared"), [(False, ["main"]), (True, ["main", "other"])])
def test_external_selector_import_refuses_group_or_shared_display(external, shared):
    context = SimpleNamespace(
        files={}, chart_keys={}, dataset_keys={}, selected={"main"}, senders=set()
    )
    control = SimpleNamespace(
        wrapper="wrapper", tab=SimpleNamespace(id="main"), shared=shared, external=external
    )
    member = SimpleNamespace(
        id="filter", title="Filter", source=SimpleNamespace(), source_type="external"
    )
    with pytest.raises(DataLensUtilsError, match="group/display cannot be represented"):
        ui.import_control_member(member, control, {}, context)


def test_unknown_selector_source_type_cannot_be_silently_imported():
    context = SimpleNamespace(
        files={}, chart_keys={}, dataset_keys={}, selected={"main"}, senders=set()
    )
    control = SimpleNamespace(
        wrapper="wrapper", tab=SimpleNamespace(id="main"), shared=["main"], external=False
    )
    member = SimpleNamespace(
        id="filter", title="Filter", source=SimpleNamespace(), source_type="future-source"
    )
    with pytest.raises(DataLensUtilsError, match="Unsupported selector source"):
        ui.import_control_member(member, control, {}, context)


def test_shared_selector_routes_must_have_consistent_per_tab_recipients():
    routes = {}
    ui.check_tab_routes({"a": "a-id", "b": "b-id"}, {"a-id"}, set(), routes)
    with pytest.raises(DataLensUtilsError, match="Per-tab recipient routes differ"):
        ui.check_tab_routes({"a": "a-id", "b": "b-id"}, {"a-id"}, {("b-id", "a-id")}, routes)


def test_selector_defaults_and_influence_cannot_reach_outside_the_import_scope():
    source = SimpleNamespace(
        element_type="text",
        default_value="north",
        multiselect=False,
        is_range=False,
        required=False,
        operation=None,
        raw={},
        dataset_field_id="region",
        param_name=None,
    )
    member = SimpleNamespace(
        id="filter",
        source=source,
        source_type="manual",
        defaults={"region": "south"},
        impact_type="selectedTabs",
        impact_tabs_ids=["outside"],
    )
    with pytest.raises(DataLensUtilsError, match="Selector defaults"):
        ui.check_selector_defaults(member)
    with pytest.raises(DataLensUtilsError, match="reaches unselected tabs"):
        ui.control_options(member, {}, {"main"})


@pytest.mark.parametrize("managed", [None, set()])
def test_unresolved_wiring_is_rejected_only_inside_the_imported_scope(managed):
    tab = SimpleNamespace(
        id="main",
        title="Main",
        hidden=False,
        items=[],
        global_items=[],
        layout=[],
        controls=[],
        aliases={},
        connections=[{"from": "unknown", "to": "other"}],
    )
    dashboard = SimpleNamespace(tabs=[tab], data={}, description="")
    if managed is None:
        with pytest.raises(DataLensUtilsError, match="Unresolved directed wiring endpoint"):
            ui.ui_definition(dashboard, {"main"}, {}, {}, {}, managed_items=managed)
    else:
        files = ui.ui_definition(dashboard, {"main"}, {}, {}, {}, managed_items=managed)
        assert files["configs/UI/links/connections.json"] == {}


def test_alias_guids_shared_by_two_datasets_require_explicit_identity():
    field = SimpleNamespace(guid="shared", title="Region")
    datasets = {key: SimpleNamespace(id=key, fields=[field]) for key in ("a", "b")}
    tab = SimpleNamespace(
        id="main",
        title="Main",
        hidden=False,
        items=[],
        global_items=[],
        layout=[],
        controls=[],
        connections=[],
        aliases={"default": [["shared", "parameter"]]},
    )
    with pytest.raises(DataLensUtilsError, match="GUID belongs to multiple datasets"):
        ui.ui_definition(SimpleNamespace(tabs=[tab]), {"main"}, {}, {}, datasets)
