# DataLens Utils

Reusable YC dashboard creation, configuration validation, incremental editing,
durable recovery, and metadata verification. The engine
uses the public DataLens SDK. Dashboard recipes and runtime state belong to the
calling project.

Managed selector ignore edges use stable source/target ordering across supported
Python versions and hash seeds.

Install the optional engine dependencies on Python 3.10 or newer:

```sh
pip install 'analytics-toolkit[datalens]'
```

Base imports support Python 3.10 through 3.14 and do not import the SDK, read a
recipe, install tools, obtain credentials, or create files. SDK operations are
compatible with `datalens-sdk` 3.1.0 and 3.2.0. New installations use 3.2.0.
Dashboard projects reuse the existing interpreter and tools.

```python
from analytics_toolkit.datalens_utils import DataLensProject, Deployment

deployment = Deployment(
    organization_id="your-organization",
    target_path="Users/your-account/your-folder",
    dashboard_name="Sales dashboard",
    connection_name="Existing ClickHouse",
    connection_id="your-connection",
    yc_profile="your-profile",
)
project = DataLensProject("/path/to/recipe", "/path/to/external-runtime", deployment)
project.validate()
report = project.reconcile()
```

`validate()` checks local inputs without cloud requests. `reconcile()` performs
the full creation/recovery workflow, verifies published metadata, exports it
externally, and records persistent IDs. `status()` returns resource statuses.
`pull(chart_keys=[...], branch="published")` imports remote changes with a
three-way merge; `branch="saved"` explicitly imports a draft. Wizard pulls replace
color/shape bindings, maps and palettes with the observed remote settings, including
removals, while preserving unrelated settings. When `chart_title` is explicitly
managed, pulls update it independently of the default widget `title`. Removing the
remote internal title pulls as `chart_title: null`, including absent `chartSettings`.
Definitions without `chart_title` retain the legacy title update.
Version-2 pulls retain complete remote definitions and SQL/JS assets in the
checkpoint baseline so subsequent pulls can merge against the same snapshot.
`apply(chart_keys=[...])` applies affected local changes. Both also accept
`dataset_keys=[...]` or `ui=True`; these scopes are mutually exclusive.
`verify(full=True)` checks full published metadata and references.

The CLI also accepts `validate`, which checks local configuration without cloud
requests. With no command it performs full reconciliation; `verify --full`
verifies published metadata; `apply` and `pull` accept `--chart`, `--dataset`,
or `--ui`.

Operation reports are dictionaries with `operation`, `request_count`,
`elapsed_seconds`, and `messages`, plus operation-specific IDs, coverage, or
resource statuses. Library operations are silent unless a `reporter` callback
is supplied. `analytics_toolkit.datalens_utils.cli.run_cli(project, argv)` preserves
commands and console output, returning an exit code. Library failures raise
`DataLensUtilsError` subclasses; public SDK errors retain their types.

For independent numerical checks, adapters can be used within an explicit
`with project.session():` scope. Each scope reads the current runtime JSON and
owns its request counter and configuration. Context-local binding isolates
nested and concurrent projects without changing module globals. A custom
`client_factory(session)` can supply a context manager for offline SDK clients.

Recipe ownership remains unchanged: deployment constants in the launcher;
runtime settings and coverage under `configs/`; one JSON per persistent chart
or Editor selector; UI layout and wiring separate from objects; SQL/JS assets
inside the recipe root. Routine changes should edit these inputs.

Always batch DataLens API queries whenever the public API supports the operation.
The engine collects revision IDs for public bulk/paginated inventory reads.
Collect IDs first instead of performing per-resource revision calls. Compatible
dataset columns/measures may share a query when grain, filters and parameters
are identical; preserve semantics and cache exact repeats. Distinct queries
without a public batch method remain typed individual calls. Consumers using
multiple clients for the same organization must share request pacing. Caching
and concurrency are separate from API batching; private endpoints are excluded.

The engine does not prepare SQL source tables or execute deployed charts by ID.
Metadata verification is distinct from numerical results and browser behavior.
The dashboard skill supplies independent SQL scenarios and an API/code comparison harness.

Dashboard projects assume analytics-toolkit[all] is already installed and reuse
the current interpreter and existing YC CLI/profile. The dashboard skill never
creates an environment or invokes bootstrap. The legacy bootstrap submodule
remains an explicit opt-in utility for callers who need it; imports and facade
operations never invoke it. Runtime defaults to an external sibling
.local/<project-name-without-spaces>, overridable with DATALENS_RUNTIME_DIR.

Public facade exports: DataLensProject, Deployment, ProjectPaths,
DataLensUtilsError, DataLensConfigurationError, DataLensDependencyError.

Offline tests use temporary recipes and public SDK clients with MockTransport.
They do not authenticate or access cloud dashboards or databases.

Charts support explicit business `tab` keys, defaulting to their family.
`configs/UI/chart_groups.json` places ordered chart tabs within one widget,
including per-chart defaults and parameters. Wizard `show_title` preserves
hidden title settings through configuration and import. Dataset `parameters`
use `type` and `default`; `default_filters` configure selector value queries.
Manual Wizard selectors can drive these parameters and explicit parameter/field
aliases. Selector recipients may include other selectors; the engine enables
dependent selectors when needed. Managed alias checkpoints preserve user aliases.
Only previously managed obsolete tabs are retired; existing `preserve_layout`
tabs tolerate their current warnings. Source updates preserve owned dataset and
field identities and require configured IDs to match checkpoint ownership.

## Version-2 BI projects

Version-2 pulls preserve chart-group member routes and action flags. A changed
direct placement becomes an explicit widget with the same item ID, retaining
its remote title, parameters and cross-filter recipients; unchanged placements
keep their existing representation.

SDK operations accept exactly 3.1.0 and 3.2.0; new installations use 3.2.0.
Use `schema_version: 2` in `configs/runtime.json` for named BI resources.
The existing recipe format remains supported without implicit file conversion.

```python
from analytics_toolkit.datalens_utils import (
    BIProjectDeployment, DataLensProject, TargetLocation, get_capabilities,
)

identity = BIProjectDeployment(
    "Sales", TargetLocation.workbook(key="team"),
    organization_id="your-organization", token_env="DATALENS_TOKEN",
)
project = DataLensProject("/project/recipe", "/project/runtime", identity)
capabilities = get_capabilities(installation="yc")
preview = project.plan(resource_keys=["chart:trend"])
# {"actions": [...], "write_scope": [...], "read_dependencies": [...],
#  "conflicts": [...], "capability_blockers": [...], ...}
project.apply(resource_keys=["chart:trend"])
```

`TargetLocation.path(path)` targets a folder; `workbook(by_id=...)` uses an
existing workbook, while `workbook(key=...)` references its recipe declaration.
Changing between these storage models is a migration blocker. Enterprise uses
`installation="enterprise"` and `base_url`; `token_env` optionally names an
OAuth token. YC retains existing CLI/profile authentication or uses `token_env`.
Injected client factories remain supported. Injected clients must provide the public
SDK client contract, including `INSTALLATION` for source installation validation.

Named connections, collections, workbooks and HTML pages live in their respective
JSON mappings beneath `configs/DL objects/`. Existing connections are read-only
references. Managed connections declare a connector, nonsecret parameters,
environment secret references and a nonsecret `credentials_revision` marker.
Container parents reference collection keys. Root container name adoption is
unavailable without a retained ID; nested adoption requires an exact unique name.

Dataset sources declare connection keys, public source factories and parameters;
SQL sources reference contained assets. Direct fields name their source and
column. Join creation uses explicit sources; ambiguous duplicate-column updates
and unavailable avatar topology changes fail before persistence. Stable RLS keys
own field/subject pairs and preserve unrelated rules. RLS verification checks
persisted metadata; QL queries bypass dataset RLS. Cache modes are SQL, formula
(with both formula representations), and off; verification executes no queries.

Shared selectors distinguish display (`show_on_tabs`) from influence (`affects`).
Every displayed tab supplies layout geometry. Wiring retains individual chart
variants: `group/member` identifies one chart-group member; a group reference
addresses all its members. Members may declare `chart` separately from their
stable `key`, allowing repeated parameterized placements of the same chart.
Optional `configs/UI/widgets.json` provides named direct placements. Direct
widgets and group members expose `enable_action_params`, defaulting to false.
Cascading selectors require dependent selectors. Settings preserve omitted
values; explicit `null` resets supported settings or removes a global parameter.

Wizard local formulas, aggregated measures and hierarchies require stable GUIDs.
Wizard chart-level `params` are unsupported; use dashboard placement overrides.
HTML uploads use contained UTF-8 assets and preserve revisions and source
fingerprints. Getters expose metadata, so remote HTML source pull/import is
unavailable and remote changes block automatic overwrite.

## Import a dashboard into a new project

Use the package CLI with an existing environment and authentication configuration:

```sh
python -m analytics_toolkit.cli datalens import-dashboard 'DASHBOARD_URL_OR_ID' \
  --destination /path/to/project --runtime-dir /path/to/runtime \
  --organization-id EXISTING_ORG --yc-profile EXISTING_PROFILE --json
```

Preview is the default. Add `--resume --write` to create the project locally;
neither command changes cloud resources. All tabs, including hidden tabs, are
included unless `--tab` selects a subset. A URL's tab query does not limit capture.
The destination must be empty or absent. The matching public API is
[`import_dashboard`](../../docs/modules/datalens_utils/functions/import-dashboard.md)
with `DataLensAuthConfig`.

Published reads, batched inventories and exact-revision caches capture one
verified source snapshot. A newer saved draft does not prevent capture or
published-source verification; write protection remains in effect. Original IDs and each resource's folder/workbook
are retained. The generated launcher and object/UI configuration use the ordinary
project engine. Original authored JSON, SQL and complete Editor tabs remain
available even when a faithful writer is unsupported. `configs/import.json`
separates capture completeness, editing capability, restrictions and binding
analysis. Dataset identity and GUID are checked together before enabling a Wizard
writer; ambiguous or foreign-dataset bindings remain captured-only even when
their GUIDs coincide. Inaccessible source is reported explicitly. Connections are safe
existing references, without exported credentials. Malformed or dynamic Editor
Meta retains its authored tabs and reports an unresolved dependency closure;
other readable resources remain importable.

Wizard title text and visibility remain editable when faithfully representable;
serializer `settingsId` metadata stays in preserved source without requiring a
recipe setting. Unknown authored settings still block affected writes. Individual
and grouped chart placements may omit `hideTitle`; import retains that omission
in source and uses the SDK's default title behavior. A widget with no chart
bindings remains captured-only, with the missing bindings reported explicitly.

Pinned selectors are preserved in source but make the dashboard captured-only
because the public SDK cannot faithfully recreate their pinning. This applies
to local, shared and Editor selectors; supported chart-widget pinning remains
editable. Pull rejects newly pinned selectors before replacing a writable baseline.
Editor selector wrapper settings beyond the supported title and chart reference
also block dashboard writes, including height, borders and authored defaults.
Chart placements with authored defaults or unsupported widget/member metadata
remain captured-only as well. Disabled descriptions and hints cannot silently
become enabled during reconstruction. Supported descriptions and hints retain
their text and enabled state for individual placements and chart groups.
Captured-dashboard pulls also retain newly added supported UI properties and
settings, so a remote hint or description survives a later local dashboard rebuild.
Selector configuration filenames are retained through their stable selector keys.
Pull refreshes owned placements; remotely added placements remain unmanaged and
retain their authored metadata through later scoped updates.
Conflicting local and remote additions leave files and checkpoints intact.
Unrepresented text/title styles and selector member/source metadata also block
dashboard writes while retaining exact readable source. Native SDK defaults stay
writable; selector defaults must retain their parameter keys and operation encoding.
Shared selectors configured for all tabs keep that scope when new tabs are added.
Captured dataset pulls merge current remote settings, including additions and
removals, through the same three-way conflict checks as other managed content.

Pull rechecks imported Wizard fidelity before replacing its baseline, including
per-occurrence formats and unmodeled settings. Newly authored Editor tabs also
require a fresh import. An unsafe refresh preserves local source, configuration
and baselines; import into another empty destination to inspect the new source
and its current writer restrictions before merging.

Run the generated `dashboard.py validate --json`, `status --json`, and
`verify --full --json` to check offline integrity, metadata and authored content.
Full verification compares complete authored source for editable imports too,
including settings outside the managed recipe. `source_verification` reports
each resource's result and whether its baseline is the capture or the private
verified checkpoint. Supported writes and pulls retain their complete verified
source in that checkpoint; preserved import files still receive integrity checks.
No business SQL or Editor scripts are executed. Captured-only resources cannot
be written. Private snapshots, failure reports and resumable caches stay outside
the project. See the [import workflow](../../docs/modules/datalens_utils/import-dashboard.md).

## Merge a dashboard or tab into an existing recipe

```python
preview = project.import_dashboard(dashboard_id="source-dashboard")
# {"dry_run": True, "written": False, "proposed_files": {...},
#  "fidelity": [...], "blockers": [...], ...}
preview = project.import_tab(dashboard_id="source-dashboard", tab_id="business-tab")
result = project.import_dashboard(dashboard_id="source-dashboard", dry_run=False)
```

Imports merge into the current project and change no cloud resources. Both import
paths share published getters, bulk starting/ending inventories, returned-revision
checks and the external exact-revision cache. Existing-project imports resume
automatically. Their reports expose capture completeness separately from strict
merge fidelity. `configs/imports/<capture-id>/manifest.json` records immutable
source provenance and exact source/SQL/Editor assets; it does not rebind the
destination dashboard to the source dashboard.
`mode="adopt"` (default) retains IDs and individual resource locations. Resources
without their own location always use the deployment target and its inventory,
including when reconciled immediately after imported resources. Explicit `mode="copy"`
accepts dependencies across folders, omits copied persistent IDs, reuses existing
connections and uses a separate unused runtime. `copy_from` records provenance
and prevents accidental exact-name adoption in the destination. CLI imports accept
`--mode copy`. See the [copy walkthrough](../../docs/modules/datalens_utils/copy-tab.md)
and [version-2 recipe contract](../../docs/modules/datalens_utils/recipe-contract.md). Preview is
the default. Import discovers dependencies, extracts available SQL/JS assets,
retains IDs and placement parameters, and reports collisions and unsupported
features. Fidelity entries identify individual features, statuses and reasons.
Wizard colors/shapes, including Measure Names, are reconstructed; unrepresented
source settings block writing. Settings must be callable on the selected public
SDK builder: line charts support Measure Names color/shape mappings, while scatter
charts do not. Unsupported operations raise `DataLensUtilsError` naming the chart
type and setting; import reports a fidelity blocker and pull preserves local files
and checkpoints. A field's format must agree across every occurrence,
including placements with absent or empty formatting; differing formats block local
writing because the recipe format applies to the whole field.
Chart defaults become defaults on every placement;
explicit placement values win. `chart_title: null` retains an absent internal title.
Copied Editor definitions use `meta_links_mode: "managed"` to rewrite declared
aliases only; authored Meta is the default for existing definitions. Local writing requires a blocker-free staged recipe; failed
replacements roll back. An external `local-transactions/` journal durably records
both versions before replacing any file. The next project operation recovers an
interrupted merge before loading recipe configuration. Destination fingerprints
reject edits made during capture; recovery preserves conflicting edits and its
journal for resolution instead of overwriting them. Keep the same runtime for
recovery and never delete an unresolved journal. Version-1 projects need explicit `upgrade_recipe=True`.
Unresolved dynamic Editor dependencies, unknown item
forms and unavailable authored source retrieval block writes.

CLI equivalents include `capabilities`, `plan`, `reconcile`, repeatable
`--resource KIND:KEY` for plan/apply/pull, and `--json` for one structured result.
Use `import-dashboard --dashboard-id ID` or
`import-tab --dashboard-id ID --tab-id TAB`; add `--write` for the local merge.

Capability reports separate SDK and adapter support, with reasons, restrictions
and prerequisites. Reports need typed lifecycle/revision/verification methods;
PDF needs an export job/result and retrieval contract; mailings need schedules,
recipients and status; private embedding needs key/embed lifecycle and token
contracts. General multi-dataset Wizard charts need registration, links and exact
field resolution. Join topology edits need explicit avatar handling. HTML pull
needs authored-source retrieval. These features are not implemented through
HTTP fallbacks or private SDK imports.

See the [advanced BI workflow](../../docs/modules/datalens_utils/bi-projects.md)
and its portable example for full recipe details.

Dataset creation adopts source-qualified inferred fields before adding missing
fields. Actual GUIDs are checkpointed. Version-2 pulls keep declared recipe GUIDs
stable, including cache GUID formulas, Wizard aggregate sources and dataset-backed
hierarchy members. Dataset-only and chart-only pulls update only selected resources
and their baselines; runtime checkpoints retain inferred cloud identities.
After an interrupted source-only create,
read-only preflight resolves provisional field GUIDs against the retained dataset
on a temporary checkpoint; reconciliation saves the recovered identities and
publishes only after complete draft verification. Preflight leaves recipe files,
runtime checkpoints and remote resources unchanged. Backend component errors raise
`DataLensComponentError` after checkpointing any created ID and stop dependent
writes and publication. Its diagnostics are exposed in JSON CLI failure reports.
Local validation does not validate backend inference. `verify()` compares a
published deployment with its recipe; import fidelity separately assesses source
parity. Both leave numerical results and rendering unchecked.

Reconciliation preflight and read-only `plan()`/`status()` read the saved branch for
owned datasets with a pending checkpoint inside the planned write scope, including
source-only drafts with missing or stale published revisions. Plan and status report
recovery without changing recipes, checkpoints or remote resources.
Dependencies outside the planned write scope, verification and pull keep published
defaults. Identity, recipe fingerprint and remote revision checks still apply; recovery never
recreates a retained dataset.

Before publication, the final fetched draft must match managed source parameters,
field identities and kinds, formulas, parameter defaults, joins, default filters,
settings, description, RLS and cache configuration. The engine retains ownership
of requested join, filter and RLS removals until metadata confirms completion,
including across restarts, while preserving unmanaged entries. Nonconvergence
stops publication and dependent writes with the dataset ID and checkpoint intact.
