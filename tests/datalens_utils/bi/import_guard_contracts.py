"""Offline import must retain location, identity and unrelated security metadata."""

import json
from contextlib import nullcontext
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from analytics_toolkit.datalens_utils import bi_dataset_semantics as semantics
from analytics_toolkit.datalens_utils import bi_datasets as datasets
from analytics_toolkit.datalens_utils import bi_import as importing
from analytics_toolkit.datalens_utils import bi_import_ui as importing_ui
from analytics_toolkit.datalens_utils import bi_pull as pulling
from analytics_toolkit.datalens_utils.deployment import BIProjectDeployment, TargetLocation
from analytics_toolkit.datalens_utils.errors import DataLensConfigurationError, DataLensUtilsError
from datalens_sdk import EntryLocation

from tests.datalens_utils._support.bi import dataset


@pytest.mark.parametrize("reference", ["id", "definition", "checkpoint"])
def test_legacy_location_helper_resolves_the_target_workbook(monkeypatch, tmp_path, reference):
    target = (
        TargetLocation.workbook(by_id="workbook-id")
        if reference == "id"
        else TargetLocation.workbook(key="team")
    )
    deployment = BIProjectDeployment("Dashboard", target, organization_id="org")
    registry = SimpleNamespace(
        resources={
            "workbook:team": SimpleNamespace(
                definition={"id": "workbook-id"} if reference == "definition" else {}
            )
        }
    )
    state = SimpleNamespace(deployment=deployment, paths=SimpleNamespace(runtime_root=tmp_path))
    if reference == "checkpoint":
        (tmp_path / "resources.json").write_text(
            json.dumps({"resources": {"workbook:team": {"id": "workbook-id"}}})
        )
    monkeypatch.setattr(importing, "current_session", lambda: state)
    importing._compatible_location(SimpleNamespace(id="chart", workbook_id="workbook-id"), registry)
    with pytest.raises(DataLensUtilsError, match="outside the target"):
        importing._compatible_location(SimpleNamespace(id="chart", workbook_id="another"), registry)


def test_legacy_location_helper_rejects_objects_outside_the_folder(monkeypatch):
    state = SimpleNamespace(
        deployment=BIProjectDeployment(
            "Dashboard", TargetLocation.path("Users/team/"), organization_id="org"
        )
    )
    monkeypatch.setattr(importing, "current_session", lambda: state)
    registry = SimpleNamespace(resources={})
    importing._compatible_location(
        SimpleNamespace(id="chart", workbook_id=None, key="Users/team/chart"), registry
    )
    for entity in [
        SimpleNamespace(id="chart", workbook_id="workbook-id", key="Users/team/chart"),
        SimpleNamespace(id="chart", workbook_id=None, key="Users/other/chart"),
    ]:
        with pytest.raises(DataLensUtilsError, match="relocation is unavailable"):
            importing._compatible_location(entity, registry)


def test_adopt_import_preserves_each_source_workbook(bi_project, import_source):
    expected = {}
    for entity, workbook in (
        (import_source.dataset, "source-data-book"),
        (import_source.chart, "source-chart-book"),
    ):
        raw = {**entity.raw, "workbookId": workbook, "key": None}
        import_source.entities[entity.id] = replace(
            entity, raw=raw, location=EntryLocation.workbook(workbook)
        )
        expected[entity.id] = {"kind": "workbook", "value": workbook, "reference": "id"}
    bi_project.client_factory = lambda _: nullcontext(import_source.client)
    before = list(import_source.api.writes)
    report = bi_project.import_dashboard(dashboard_id=import_source.dashboard.id)
    assert not report["blockers"]
    files = report["proposed_files"]
    definitions = [
        *files["configs/DL objects/datasets.json"].values(),
        *(definition for path, definition in files.items() if "/charts/" in path),
    ]
    assert {
        definition["id"]: definition["location"]
        for definition in definitions
        if definition.get("id") in expected
    } == expected
    assert import_source.api.writes == before


@pytest.mark.parametrize(
    ("dashboard_id", "tab_id", "mode"),
    [
        ("dashboard", None, "unknown"),
        (None, None, "adopt"),
        ("", None, "copy"),
        ("dashboard", "", "adopt"),
        ("dashboard", 3, "adopt"),
    ],
)
def test_invalid_import_selection_is_rejected_without_a_client(
    bi_project, dashboard_id, tab_id, mode
):
    client = Mock(side_effect=AssertionError("Invalid selection must not open a client."))
    bi_project.client_factory = client
    entrypoint, selection = (
        (bi_project.import_dashboard, {})
        if tab_id is None
        else (bi_project.import_tab, {"tab_id": tab_id})
    )
    with pytest.raises(DataLensConfigurationError, match=r"Import mode|Import requires"):
        entrypoint(dashboard_id=dashboard_id, mode=mode, **selection)
    client.assert_not_called()


def test_ql_dependencies_retain_the_referenced_connection():
    connections = {}
    importing.chart_dependencies(
        SimpleNamespace(id="chart", category="ql", connection={"entryId": "connection-id"}),
        set(),
        connections,
        {"blockers": []},
    )
    assert connections == {"connection-id": None}
    importing.chart_dependencies(
        SimpleNamespace(id="unbound", category="ql", connection=None),
        set(),
        connections,
        {"blockers": []},
    )
    assert connections == {"connection-id": None}


def test_import_dependency_walk_ignores_unselected_tabs_and_keeps_selector_sources():
    member = SimpleNamespace(source=SimpleNamespace(chart_id="editor-id", dataset_id="dataset-id"))
    tabs = [
        SimpleNamespace(id="ignored"),
        SimpleNamespace(
            id="main", items=[], global_items=[], controls=[SimpleNamespace(members=[member])]
        ),
    ]
    assert importing.tab_dependencies(SimpleNamespace(tabs=tabs), {"main"}) == (
        {"editor-id"},
        {"dataset-id"},
    )


def test_file_collision_reports_blocker_and_preserves_existing_content(tmp_path):
    path = tmp_path / "asset.sql"
    path.write_text("SELECT 1")
    proposed, report = {}, {"blockers": []}
    importing.merge_file("sql/source.sql", "SELECT 2", path, proposed, report, legacy=False)
    assert proposed == {}
    assert report["blockers"][0]["file"] == "sql/source.sql"
    assert path.read_text() == "SELECT 1"


def test_explicit_legacy_upgrade_requires_every_existing_dataset(monkeypatch):
    monkeypatch.setattr(
        importing, "current_session", lambda: SimpleNamespace(runtime={"installation": "yc"})
    )
    context = SimpleNamespace(
        proposed={},
        registry=SimpleNamespace(
            resources={
                "dataset:sales": SimpleNamespace(kind="dataset", definition={"id": "missing"})
            }
        ),
        datasets={},
        report={"blockers": []},
    )
    importing.prepare_upgrade(context, legacy=True)
    assert context.proposed["configs/runtime.json"]["schema_version"] == 2
    assert context.report["blockers"][0]["resource"] == "dataset:sales"


def test_join_adoption_rejects_duplicate_disappeared_or_retargeted_identity():
    sources = {
        "left": SimpleNamespace(id="left-source", title="Left"),
        "right": SimpleNamespace(id="right-source", title="Right"),
    }
    avatars = [
        {"id": "left-avatar", "source_id": "left-source"},
        {"id": "right-avatar", "source_id": "right-source"},
    ]
    relation = {"left": "left", "right": "right", "type": "left", "conditions": []}
    saved = {"id": "join-id", "left_avatar_id": "left-avatar", "right_avatar_id": "right-avatar"}
    for rows, definition, message in [
        ([saved, saved], relation, "Ambiguous join"),
        ([], {**relation, "id": "join-id"}, "disappeared"),
        (
            [{**saved, "right_avatar_id": "foreign"}],
            {**relation, "id": "join-id"},
            "topology changed",
        ),
    ]:
        entity = SimpleNamespace(source_avatars=avatars, relations=rows)
        with pytest.raises(DataLensUtilsError, match=message):
            datasets.configure_relations(
                object(), entity, {"relations": {"joined": definition}}, sources, {}
            )


def test_removing_owned_rls_preserves_the_other_subject_on_the_same_field():
    update = Mock()
    foreign = {
        "subject": {"subject_type": "user", "subject_id": "foreign"},
        "allowed_value": "west",
    }
    owned = {"subject": {"subject_type": "user", "subject_id": "owned"}, "allowed_value": "east"}
    entity = SimpleNamespace(rls2={"field-guid": [owned, foreign]})
    result = datasets.configure_rls(
        update, entity, {"rls": {}}, {}, {"rls_owned": {"field-guid": [["user", "owned"]]}}
    )
    assert result == {}
    update.delete_rls.assert_called_once_with(field="field-guid")
    update.add_rls.assert_called_once_with(
        field="field-guid",
        subject_type="user",
        subject_id="foreign",
        allowed_value="west",
        pattern_type="value",
    )
    update.update_rls.assert_not_called()


def test_updating_multiple_rls_values_preserves_one_subject_identity():
    update = Mock()
    rules = {
        name: {"field": "region", "subject_id": "user", "allowed_value": name}
        for name in ("east", "west")
    }
    result = datasets.configure_rls(
        update,
        SimpleNamespace(rls2={}),
        {"rls": rules},
        {"region": SimpleNamespace(guid="field-guid")},
        {},
    )
    assert result == {"field-guid": [["user", "user"]]}
    assert update.update_rls.call_count == update.add_rls.call_count == 1
    assert update.update_rls.call_args.kwargs["allowed_value"] == "east"
    assert update.add_rls.call_args.kwargs["allowed_value"] == "west"


def test_default_filter_reconciliation_updates_owned_and_preserves_unowned():
    update = Mock()
    field = SimpleNamespace(guid="region-guid")
    entity = SimpleNamespace(
        default_filters=[
            {"id": "current", "field_guid": field.guid, "default_filters": []},
            {"id": "obsolete", "field_guid": "old"},
            {"id": "foreign", "field_guid": "unmanaged"},
        ]
    )
    result = datasets.configure_default_filters(
        update,
        entity,
        {
            "default_filters": [
                {"field": "region", "operator": "EQ", "values": ["east"]},
                {"field": "missing", "operator": "EQ", "values": []},
            ]
        },
        {"region": field},
        {"default_filters_owned": {"old": "obsolete"}},
    )
    assert result == {"region-guid": "current"}
    update.update_default_filter.assert_called_once_with(
        filter_id="current", operator="EQ", values=["east"]
    )
    update.delete_default_filter.assert_called_once_with(filter_id="obsolete")
    entity.default_filters.append(entity.default_filters[0])
    with pytest.raises(DataLensUtilsError, match="Ambiguous default-filter"):
        datasets.configure_default_filters(
            update,
            entity,
            {"default_filters": [{"field": "region", "operator": "EQ", "values": []}]},
            {"region": field},
            {},
        )


def test_pull_rejects_duplicate_rls_and_default_filter_identities():
    fields = {"region": SimpleNamespace(guid="region-guid")}
    rule = {"subject": {"subject_id": "user", "subject_type": "user"}, "allowed_value": "east"}
    with pytest.raises(DataLensUtilsError, match="RLS rule count changed"):
        pulling.pull_rls(
            SimpleNamespace(rls2={"region-guid": [rule, rule]}),
            {"rls": {"owned": {"field": "region", "subject_id": "user"}}},
            fields,
        )
    filters = [{"field_guid": "region-guid", "default_filters": []}]
    with pytest.raises(DataLensUtilsError, match="default filter form"):
        pulling.pull_default_filters(
            SimpleNamespace(default_filters=filters),
            {"default_filters": [{"field": "region"}]},
            fields,
            {},
        )
    with pytest.raises(DataLensUtilsError, match="cache invalidation metadata"):
        pulling.pull_cache(SimpleNamespace(raw={}), {"cache_invalidation": {}}, fields)


def test_import_refuses_missing_member_identity_or_unrepresentable_defaults():
    with pytest.raises(DataLensUtilsError, match="member identity"):
        importing_ui.check_selector_member(SimpleNamespace(id=""))
    source = SimpleNamespace(
        default_value=[1], operation="EQ", dataset_field_id="region", param_name=None
    )
    with pytest.raises(DataLensUtilsError, match="Selector defaults"):
        importing_ui.check_selector_defaults(
            SimpleNamespace(id="filter", source=source, defaults={})
        )


def test_source_aliases_and_field_handles_cannot_collapse_distinct_recipe_keys():
    entity = dataset()
    with pytest.raises(DataLensUtilsError, match="same source ID"):
        semantics.source_identities(
            entity, {"sources": {"a": {"id": "source-id"}, "b": {"id": "source-id"}}}, {}
        )
    definition = {
        "sources": {"main": {"id": "source-id"}},
        "fields": {"missing": {"source": "main", "column": "not-present"}},
    }
    with pytest.raises(DataLensUtilsError, match="exactly one source-qualified identity"):
        semantics.field_handles(entity, definition, {"main": entity.sources[0]})
    with pytest.raises(DataLensUtilsError, match="unknown exact field"):
        semantics.desired_rls({"rls": {"rule": {"field": "missing"}}}, {})


@pytest.mark.parametrize("source_type", ["foreign", "CH_SQL"])
def test_changed_source_type_cannot_become_a_factory_parameter_update(monkeypatch, source_type):
    client = SimpleNamespace(
        capabilities={
            "dataset_sources": {"CH_TABLE": {"method": "table"}, "CH_SQL": {"method": "sql"}}
        }
    )
    connection = SimpleNamespace(id="connection")
    source = SimpleNamespace(connection_id="connection", source_type=source_type)
    factory = Mock()
    monkeypatch.setattr(datasets, "source_spec", lambda *_args: (factory, {}))
    update = Mock()
    with pytest.raises(
        DataLensUtilsError, match=r"Source connection/type identity|Source factory identity"
    ):
        datasets.configure_sources(
            update,
            {"sources": {"main": {"connection": "ch", "factory": "table"}}},
            {"main": source},
            {"ch": connection},
            client,
        )
    update.update_source.assert_not_called()


def test_join_creation_and_adoption_keep_the_native_relation_identifier():
    sources = {
        "left": SimpleNamespace(id="a", title="A"),
        "right": SimpleNamespace(id="b", title="B"),
    }
    relation = {"left": "left", "right": "right", "type": "left", "conditions": []}
    entity = SimpleNamespace(
        fields=[],
        source_avatars=[{"source_id": "a", "id": "a-avatar"}, {"source_id": "b", "id": "b-avatar"}],
        relations=[],
    )
    update = Mock()
    assert (
        datasets.configure_relations(
            update, entity, {"relations": {"joined": relation}}, sources, {}
        )
        == {}
    )
    update.add_relation.assert_called_once_with(type="left", conditions=[], drop_duplicates=False)
    entity.relations = [
        {
            "id": "retained",
            "left_avatar_id": "a-avatar",
            "right_avatar_id": "b-avatar",
            "join_type": "left",
            "conditions": [],
        }
    ]
    assert datasets.configure_relations(
        update, entity, {"relations": {"joined": relation}}, sources, {}
    ) == {"joined": "retained"}
    update.update_relation.assert_not_called()


def test_removal_checkpoint_unions_security_subjects_without_mutating_old_state():
    old = {"rls_owned": {"field": [["user", "old"]]}}
    desired = {"rls_owned": {"field": [["user", "new"], ["user", "old"]]}}
    retained = datasets.retain_removal_ownership(old, desired)
    assert retained["rls_owned"] == {"field": [["user", "old"], ["user", "new"]]}
    assert old == {"rls_owned": {"field": [["user", "old"]]}}


def test_dataset_pull_preserves_sql_assets_join_identity_and_parameter_defaults():
    original = dataset()
    parameter = {
        "guid": "period",
        "title": "period",
        "calc_mode": "parameter",
        "cast": "string",
        "data_type": "string",
        "default_value": "month",
        "type": "DIMENSION",
        "aggregation": "none",
    }
    entity = replace(
        original,
        sources=(replace(original.sources[0], parameters={"subsql": "SELECT 2"}),),
        avatar_relations=({"id": "join-id", "join_type": "left", "conditions": []},),
        result_schema=(*original.result_schema, parameter),
        raw={"dataset": {"cache_invalidation_source": {"mode": "sql", "sql": "SELECT 3"}}},
    )
    definition = {
        "sources": {"main": {"id": "source-id", "sql_file": "sql/source.sql"}},
        "relations": {"joined": {"id": "join-id"}},
        "calculations": {"Amount": {}},
        "parameters": {"period": {}},
        "cache_invalidation": {"mode": "sql", "sql_file": "sql/cache.sql"},
    }
    resource = SimpleNamespace(kind="dataset", definition=definition, capture=False)
    incoming = pulling.extract_resource(
        None, resource, entity, {}, {"definition": definition}, {}, {}
    )
    assert incoming["sql/source.sql"] == "SELECT 2"
    assert incoming["sql/cache.sql"] == "SELECT 3"
    assert incoming["definition"]["parameters"]["period"] == {"type": "string", "default": "month"}
    assert incoming["definition"]["relations"]["joined"]["id"] == "join-id"
    entity = replace(entity, avatar_relations=())
    with pytest.raises(DataLensUtilsError, match="Retained join topology"):
        pulling.extract_dataset(entity, resource, {})


def test_managed_connection_pull_retains_only_declared_nonsecret_parameters():
    entity = SimpleNamespace(
        id="connection",
        name="New name",
        description="Details",
        type="clickhouse",
        raw={
            "host": "new-host",
            "password": "synthetic-secret",
            "url": "https://user:synthetic@example.test/query?api_key=key&format=json#secret",
        },
    )
    resource = SimpleNamespace(
        kind="connection",
        definition={
            "mode": "managed",
            "parameters": {"host": "old-host", "port": 8123, "url": "https://example.test"},
        },
        capture=False,
    )
    result = pulling.extract_resource(
        None, resource, entity, {}, {"definition": resource.definition}, {}, {}
    )
    assert result["definition"]["parameters"] == {
        "host": "new-host",
        "url": "https://example.test/query?format=json",
    }


def test_shared_asset_collision_does_not_replace_the_existing_proposal():
    proposed = {"assets/shared.sql": "SELECT 1"}
    with pytest.raises(DataLensUtilsError, match="disagree on a shared asset"):
        pulling.propose_resource(
            SimpleNamespace(kind="dashboard"),
            "dashboard:main",
            {"definition": {}, "assets/shared.sql": "SELECT 2"},
            proposed,
        )
    assert proposed["assets/shared.sql"] == "SELECT 1"
