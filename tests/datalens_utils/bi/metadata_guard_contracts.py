"""Managed dashboard metadata must expose broken bindings and scope drift."""

from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from analytics_toolkit.datalens_utils import bi_dashboard as dashboard
from analytics_toolkit.datalens_utils.errors import DataLensConfigurationError, DataLensUtilsError


def _ui():
    return {
        "tabs": {"main": {"title": "Main"}, "other": {"title": "Other"}},
        "selectors": {},
        "groups": {},
        "wiring": {},
        "chart_groups": {},
        "wrappers": {},
        "widgets": {},
        "grouped_charts": set(),
        "layout": {"main": {}, "other": {}},
    }


def test_group_shorthand_never_overwrites_an_explicit_widget_endpoint():
    ui = _ui()
    ui["chart_groups"] = {"variants": {"charts": [{"key": "a"}]}}
    items = [
        SimpleNamespace(id="a", data={"tabs": [{"id": "explicit"}]}),
        SimpleNamespace(id="variants", data={"tabs": [{"id": "group-member"}]}),
    ]
    endpoints = dashboard.endpoint_map(ui, items)
    assert endpoints["a"] == ("explicit",)
    assert endpoints["variants/a"] == ("group-member",)


def test_rebuild_retains_unmanaged_items_without_a_removal_write():
    ui = _ui()
    tab = SimpleNamespace(
        id="main",
        items=[SimpleNamespace(id="foreign", data={})],
        global_items=[],
        aliases={},
        connections=[],
    )
    update = Mock()
    entity = SimpleNamespace(tabs=[tab], update=update)
    observed, rebuilding = dashboard.prepare_rebuild(None, object(), entity, ui, {})
    assert observed is entity
    assert rebuilding["routes"] == {"main": []}
    update.remove_item.assert_not_called()


def test_rebuilt_routes_never_create_self_connections(monkeypatch):
    ui = _ui()
    ui["tabs"].pop("other")
    monkeypatch.setattr(dashboard, "optional_ui", lambda _name: {})
    update = Mock()
    resources = {
        "definitions": {},
        "datasets": {},
        "endpoints": {"a": ("same",), "b": ("same",)},
        "original_aliases": {},
        "owned_aliases": {},
    }
    dashboard.wire_dashboard(update, ui, {"routes": {"main": [["a", "b"]]}}, resources)
    update.add_connection.assert_not_called()
    foreign = SimpleNamespace(id="foreign", layout=[])
    assert (
        dashboard.verify_dashboard_draft(SimpleNamespace(tabs=[foreign], validate=list), ui, {})
        is None
    )


def test_dashboard_verification_reports_missing_tabs_and_owned_aliases(monkeypatch):
    ui = _ui()
    monkeypatch.setattr(dashboard, "load_ui", lambda _definitions: ui)
    monkeypatch.setattr(dashboard, "optional_ui", lambda _name: {})
    assert dashboard.dashboard_issues(SimpleNamespace(tabs=[], data={}), {}, {}, {}, {}) == [
        "tabs.order",
        "tabs.main.missing",
        "tabs.other.missing",
    ]
    tab = SimpleNamespace(
        id="main",
        title="Changed",
        hidden=False,
        items=[],
        global_items=[],
        layout=[],
        connections=[],
        aliases={},
    )
    monkeypatch.setattr(
        dashboard,
        "optional_ui",
        lambda name: (
            {"main": [[{"parameter": "a"}, {"parameter": "b"}]]}
            if name == "links/aliases.json"
            else {}
        ),
    )
    issues = dashboard.dashboard_issues(SimpleNamespace(tabs=[tab], data={}), {}, {}, {}, {})
    assert "tabs.main.presentation" in issues
    assert "aliases.main" in issues


def test_rebuilt_routes_expand_member_ids_and_preserve_unowned_aliases(monkeypatch):
    ui = _ui()
    ui["tabs"].pop("other")
    update = Mock()
    monkeypatch.setattr(
        dashboard,
        "optional_ui",
        lambda name: (
            {"main": [[{"parameter": "a"}, {"parameter": "b"}]]}
            if name == "links/aliases.json"
            else {}
        ),
    )
    resources = {
        "definitions": {},
        "datasets": {},
        "endpoints": {"old-left": ("left-1", "left-2"), "old-right": ("right",)},
        "original_aliases": {"main": {frozenset({"foreign-a", "foreign-b"})}},
        "owned_aliases": {},
    }
    aliases, connections = dashboard.wire_dashboard(
        update, ui, {"routes": {"main": [["old-left", "old-right"]]}}, resources
    )
    assert connections == {"main": []}
    assert aliases == {"main": [["a", "b"]]}
    assert [call.kwargs for call in update.add_connection.call_args_list] == [
        {"from_item": "left-1", "to_item": "right", "tab": "main"},
        {"from_item": "left-2", "to_item": "right", "tab": "main"},
    ]
    assert update.add_alias.call_args_list[0].args == ("foreign-a", "foreign-b")


def test_retained_routes_use_stable_chart_member_references():
    ui = _ui()
    ui["chart_groups"] = {"variants": {"charts": [{"key": "a"}, {"key": "b"}]}}
    item = SimpleNamespace(id="variants", data={"tabs": [{"id": "first"}, {"id": "second"}]})
    tab = SimpleNamespace(
        id="main",
        items=[item],
        global_items=[],
        connections=[{"from": "first", "to": "second"}, {"from": "second", "to": "external"}],
    )
    result = dashboard.retained_routes(
        SimpleNamespace(tabs=[tab]), ui, {"managed_connections": {"main": [["first", "second"]]}}
    )
    assert result == {"main": [["variants/b", "external"]]}


def test_draft_verification_rejects_geometry_routes_and_missing_occurrences():
    ui = _ui()
    issue = SimpleNamespace(kind="invalid", message="invalid geometry", tab_id="main", item_id="a")
    entity = SimpleNamespace(tabs=[], validate=lambda: [issue])
    with pytest.raises(DataLensUtilsError, match="geometry/metadata validation"):
        dashboard.verify_dashboard_draft(entity, ui, {})
    ui["widgets"] = {"a": {"chart": "a"}, "b": {"chart": "b"}}
    ui["layout"]["main"] = {"a": [0, 0, 1, 1], "b": [1, 0, 1, 1]}
    ui["wiring"] = {"a": []}
    items = [SimpleNamespace(id=key, data={"tabs": [{"id": key + "-id"}]}) for key in ("a", "b")]
    tab = SimpleNamespace(id="main", items=items, global_items=[], layout=[], connections=[])
    entity = SimpleNamespace(tabs=[tab], validate=list)
    with pytest.raises(DataLensUtilsError, match="directed recipient metadata"):
        dashboard.verify_dashboard_draft(entity, ui, {})
    tab.connections = [{"from": "b-id", "to": "a-id"}]
    ui["layout"]["main"]["missing"] = [0, 1, 1, 1]
    with pytest.raises(DataLensUtilsError, match="selector occurrence is missing"):
        dashboard.verify_dashboard_draft(entity, ui, {})


@pytest.mark.parametrize(
    ("definition", "recipients", "message"),
    [
        ({"tab": "missing"}, [], "unknown origin"),
        ({"tab": "main"}, None, "unique recipient"),
        ({"tab": "main"}, ["chart", "chart"], "unique recipient"),
        ({"tab": "main", "group": "missing"}, [], "group membership"),
        ({"tab": "main", "affects": "all_tabs"}, [], "Standalone"),
        ({"tab": "main", "source": {"kind": "editor"}, "show_on_tabs": "all"}, [], "local display"),
    ],
)
def test_selector_scope_or_wiring_errors_block_dashboard_preparation(
    definition, recipients, message
):
    ui = _ui()
    ui["selectors"] = {"region": definition}
    ui["wiring"] = {"region": recipients}
    with pytest.raises(DataLensConfigurationError, match=message):
        dashboard.selector_wrappers(ui)


@pytest.mark.parametrize(
    "group",
    [
        {"tab": "missing", "members": ["region"]},
        {"tab": "main", "members": []},
        {"tab": "main", "members": ["region", "region"]},
        {"tab": "main", "members": ["unknown"]},
        {"tab": "main", "members": ["region"]},
    ],
)
def test_group_membership_must_be_unique_known_and_reciprocal(group):
    ui = _ui()
    ui["groups"] = {"filters": group}
    ui["selectors"] = {"region": {"tab": "main"}}
    with pytest.raises(DataLensConfigurationError, match=r"group needs|group member"):
        dashboard.group_wrappers(ui, {})


def test_changed_chart_group_cardinality_cannot_rebind_member_routes():
    ui = _ui()
    ui["chart_groups"] = {"variants": {"charts": [{"key": "a"}, {"key": "b"}]}}
    item = SimpleNamespace(id="variants", data={"tabs": [{"id": "a-id"}]})
    with pytest.raises(DataLensUtilsError, match="member count changed"):
        dashboard.endpoint_map(ui, [item])
    ui["selectors"] = {"single": {}}
    assert dashboard.endpoint_map(ui, [SimpleNamespace(id="single", data={})]) == {
        "single": ("single",)
    }


def test_cascading_selectors_cannot_disable_dependency_handling():
    ui = _ui()
    ui["selectors"] = {"a": {}, "b": {}}
    ui["wiring"] = {"a": ["b"]}
    with pytest.raises(DataLensConfigurationError, match="dependent_selectors=True"):
        dashboard.configure_dashboard_settings(
            object(), {"settings": {"dependent_selectors": False}}, ui
        )
    assert dashboard.dashboard_settings_issues(SimpleNamespace(data={}), {}, ui) == [
        "settings.dependent_selectors"
    ]


@pytest.mark.parametrize(
    ("public", "wire", "value", "issue"),
    [
        ("description", "description", "Details", "description"),
        ("hint", "hint", "Help", "hint"),
        ("auto_height", "autoHeight", True, "auto_height"),
    ],
)
def test_managed_chart_tab_presentation_drift_is_reported(public, wire, value, issue):
    resources = {
        "charts": {"trend": SimpleNamespace(id="chart-id")},
        "datasets": {},
        "definitions": {"trend": {"title": "Trend"}},
    }
    wanted = {"title": "Trend", public: value}
    actual = {"chartId": "chart-id", "title": "Trend", "isDefault": True, wire: None}
    item = SimpleNamespace(data={"tabs": [actual]})
    assert dashboard.widget_issues("trend", item, [("trend", wanted)], _ui(), resources) == [
        "widgets.trend." + issue
    ]
    actual[wire] = value
    assert dashboard.widget_issues("trend", item, [("trend", wanted)], _ui(), resources) == []
    item.data["tabs"] = []
    assert dashboard.widget_issues("trend", item, [("trend", wanted)], _ui(), resources) == [
        "widgets.trend.members"
    ]


@pytest.mark.parametrize(
    ("public", "wire", "value"),
    [
        ("background", "background", "blue"),
        ("border_radius", "borderRadius", 3),
        ("pinned", "pinned", True),
        ("show_title", "hideTitle", False),
    ],
)
def test_managed_widget_presentation_drift_is_reported(public, wire, value):
    ui = _ui()
    ui["widgets"] = {"placement": {"presentation": {public: value}}}
    item = SimpleNamespace(data={"tabs": []})
    resources = {"charts": {}, "datasets": {}, "definitions": {}}
    assert dashboard.widget_issues("placement", item, [], ui, resources) == [
        "widgets.placement." + public
    ]
    item.data[wire] = not value if public == "show_title" else value
    assert dashboard.widget_issues("placement", item, [], ui, resources) == []


def test_managed_dashboard_settings_report_every_changed_field():
    ui = _ui()
    wanted = {
        "settings": {"dependent_selectors": True},
        "global_parameters": {"period": "month", "obsolete": None},
        "hide_tabs": True,
        "support_description": "Support",
        "access_description": "Access",
    }
    entity = SimpleNamespace(
        data={"settings": {"globalParams": {"period": "year", "obsolete": "old"}}}
    )
    assert dashboard.dashboard_settings_issues(entity, wanted, ui) == [
        "settings.dependent_selectors",
        "global_parameters.period",
        "global_parameters.obsolete",
        "settings.hide_tabs",
        "support_description",
        "access_description",
    ]


def test_selector_occurrence_and_member_identity_drift_are_reported():
    ui = _ui()
    ui["wrappers"] = {"filter": {"display": ("main",), "members": ["region"]}}
    ui["selectors"] = {"region": {"source": {"kind": "editor", "chart": "selector"}}}
    resources = {
        "charts": {"selector": SimpleNamespace(id="expected")},
        "datasets": {},
        "definitions": {},
    }
    tab = SimpleNamespace(id="main", items=[], global_items=[], controls=[])
    assert dashboard.tab_selector_issues(tab, ui, resources) == ["selectors.filter.occurrence"]
    tab.items = [SimpleNamespace(id="filter")]
    member = SimpleNamespace(id="region", source=SimpleNamespace(chart_id="wrong"))
    tab.controls = [
        SimpleNamespace(id="unmanaged", members=[]),
        SimpleNamespace(id="filter", members=[member]),
    ]
    assert dashboard.tab_selector_issues(tab, ui, resources) == ["selectors.region.chart"]
    ui["wrappers"]["filter"]["members"] = ["another"]
    assert dashboard.tab_selector_issues(tab, ui, resources) == [
        "selectors.filter.members",
        "selectors.region.chart",
    ]
    tab.id = "other"
    assert dashboard.tab_selector_issues(tab, ui, resources) == ["selectors.filter.display_scope"]


def test_unmanaged_widget_is_ignored_but_managed_text_drift_is_reported(monkeypatch):
    ui = _ui()
    resources = {"charts": {}, "datasets": {}, "definitions": {}}
    tab = SimpleNamespace(
        id="main",
        items=[
            SimpleNamespace(id="foreign", data={}),
            SimpleNamespace(id="note", data={"text": "old"}),
        ],
        global_items=[],
    )
    monkeypatch.setattr(
        dashboard,
        "optional_ui",
        lambda name: {"main": {"note": {"text": "new"}}} if name == "texts.json" else {},
    )
    assert dashboard.tab_widget_issues(tab, ui, resources) == ["texts.note"]
