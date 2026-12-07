[Documentation overview](README.md)

# Changelog

Generated from package version bumps and recent commit history.

## 1.3.12.6 - 2026-12-07

- Make Claude Code and Codex sessions equivalent from one runtime source: `agent_tools/agent_runtimes.py` renders both MCP registrations, launcher arguments, reviewer isolation policy, prompt and the `AGENTS.md` runtime table; bare `claude` launches isolated Plan-mode sessions like bare `codex`; the strict fail-closed local reviewer runs either CLI and records its runtime, version, model and auth; a fast drift test keeps both runtimes synchronized; read-only repository MCP tools (`docs`, `workflow_status`, `workflow_metrics`, `change_impact`) carry `readOnlyHint` so Claude Plan mode prompts only for state-changing tools.
- Support Airflow 3 SQL connections: resolve Airflow Connections and Variables through the Task SDK on Airflow 3 while keeping the Airflow 2.4+ hook/model APIs, and widen the optional `airflow` extra to `apache-airflow>=2.4,<4`.
- Repair lint and formatting in read-only preparation regressions while preserving all assertions, protocol cases and resumable source-review safeguards.
- Restore meaningful merge-readiness regression coverage with isolated private state and a healthy baseline before independently blocking stale reviews, wrong review Apps, failed fast checks and active writers.
- Direct host-owned task-context mismatch notices to coordinator verification with an additive rendering status, preserving provenance holds and owner approval gates; controller activation and paired completion still require verified companion delivery eligibility.
- Preserve a durable correction gate when verified coordinator dependencies return to planning, blocking earlier green heads through unavailable workers and restart; resolve restored controller conflicts without weakening pause retirement.
- Include unstaged new source files in maintenance change inventories and paginated diffs, preserving source boundaries and the Git index; add offline repository regressions.
- Gate coordinator dependency waits in the trusted controller, preserving exact request/evidence bindings through restart and green CI; add fast intake, stale-receipt and merge-refusal regressions.
- Make correction-question recovery atomic and preserve concurrent replacement holds through restart, discovery and merge; add deterministic service-free regressions.
- Retire only the exact inspected publication pause during verified recovery; preserve replacement evidence, cancellation and newer same-reason holds with fast restart regressions.
- Preserve provenance and owner pauses when recording feature answers; retain overlapping amendments separately and keep the exact renewed-planning hold through failed publication, retiring it only after verifying the signed successor.
- Preserve plans, images and clarification context; recover Pi tooling, default recommended choices, filter alerts and support ten workers.
- Validate approved PNG evidence in staged and recovered Git trees before publication, repair focused CI fixtures, and pin the corrected staged RPI companion.
- Preserve merged MinIO builds and changelog history, retain publication regressions within strict lint gates, and align RPI rollout with the corrected companion pin.
- Suppress explicitly local request status retries in the Telegram outbox while retaining owner questions, context-blocked correction requests, delivery evidence and request history.
- Add the worker-compatible scoped merge entrypoint so unrelated live jobs do not starve ready PRs; preserve every merge gate and protect unpublished branches during cleanup.
- Apply Ruff's canonical layout to the OAuth browser regression expectation while preserving all assertions and service-free coverage.
- Wrap the OAuth browser regression expectation to satisfy lint and formatting gates while preserving existing assertions and service-free coverage.
- Avoid false missing-image and plan holds from the recovered plan's exact reference-validation example while preserving signed history and genuine evidence requirements.
- Repair orchestrator correction enrollment and routine-question routing while preserving verified publication recovery and genuine owner/security holds.
- Extract SQL integration cleanup regression setup to satisfy strict lint limits while preserving both transports, leak outcomes, cleanup ordering, and report assertions.
- Fix the Greenplum first-batch restart integration checkpoint and retry budget; add a service-free regression that checks exact rows, rollback, and fresh-connection recovery.
- Preserve DataLens copy imports, encoding and parameter fidelity, managed Editor relocation, inferred dataset recovery and component diagnostics; restore Wizard configuration and change guards, explicit internal-title ownership, unsupported-encoding zero-write regressions and complete changelog history.
- Fix Greenplum restart fault timing and batch retry coverage; correct regression imports for fast CI.
- Reserve version increments for reviewed PyPI release preparation and resume publication safely with the same verified candidate artifacts.
- Prepare versions only for reviewed PyPI releases and preserve candidates across dispatch retries and preparation PR corrections.
- Recover reviewed releases after deleted preparation branches or newer dev changes, preserve publication safeguards, and restore current-dev offline helpers and regressions.
- Recover interrupted TestPyPI pushes from journaled commits and verified legacy refs before reviewed release replacement, with fast restart and conflict regressions.
- Preserve reviewed release-only version preparation and recovery, restore current-dev repair evidence and fast regressions, and correct strict lint/format findings without weakening quality gates.
- Reserve version bumps and note rollover for explicit reviewed PyPI release preparation; restore this feature's version markers and keep pending notes Unreleased.
- Reserve version bumps for reviewed PyPI releases and recover interrupted preparation PR publication without repushing stale heads or duplicating candidates.
- Correct release replacement and preparation publication import ordering while preserving reviewed release preparation and recovery behavior.
- Retry the original OAuth initiation URL after browser navigation timeouts in the disposable authentication harness, with fast service-free regression coverage for recovery and exhausted retries.
- Preserve OAuth timeout recovery and its service-free regressions while restoring current-dev version markers and retaining pending release notes under Unreleased.
- Reconcile user-approval labels automatically without clearing genuine holds or stale-head safeguards
- Route malformed changelog fragments to fresh correction plans instead of repeating metadata failures
- Require follow-up task publication to retain the exact authenticated parent objective and signed-source provenance.
- Preserve the OAuth integration timeout repair and service-free regressions while restoring dev version metadata and keeping pending notes under Unreleased.
- Fixed disposable authentication fault cleanup restarting Keycloak again after explicit recovery and readiness checks. Retained scenario fault history and full redacted OAuth browser failure diagnostics with guaranteed browser cleanup and fast service-free regression coverage.
- Refactor service-free OAuth browser regressions and correct lint/format findings while preserving all failure phases, cleanup, redaction, and scenario history.
- Add request-aligned plan resolution, singleton Pi maintenance and lossless signed task evidence
- Preserve OAuth diagnostics, fault recovery and fast service-free regressions; extract the browser fake step factory to remove new complexity debt, reconcile Unreleased notes and retain current-dev automation files.
- Preserve chronological maintenance eligibility answers in generated orchestrator context and document verified companion publication recovery separately from pending cross-repository trigger discovery.
- Escape Unicode apostrophes in orchestrator correction expectations to satisfy lint while preserving authenticated context text.
- Remove misleading label and cancellation question requirements from coordinator-notice regressions; document the complete companion delivery and activation gate while preserving private holds and approval boundaries.
- Add controller notification category and request-binding lookup metadata with fast producer regressions; retain coordinator notices, private holds and the complete companion delivery/routing activation gate.
- Apply Ruff's canonical layout to the scoped-merge regression parameters, preserving all assertions and merge-authority coverage.
- Apply Ruff's canonical multiline layout to the scoped-merge regression lambda while preserving all assertions and merge-authority coverage.
- Apply Ruff's canonical layout to the scoped-merge regression lambda while preserving all assertions and merge-authority coverage.
- Preserve oversized signed agent task histories in immutable chunk archives with retry-safe publication
- Route nontrivial protected conflict publications to fresh correction planning while retaining sensitive-path denial and exact-head approval gates.
- Preserve actionable context-blocked owner correction notices alongside waiting questions while suppressing local status retries and retaining delivery evidence.
- Preserve replacement authority holds and late vetoes through shared atomic publication and correction-question recovery.
- Preserve durable coordinator dependency and feature amendment holds through replanning and publication; bind separately delivered companion routing, source inventory and notification recovery evidence.
- Display genuine owner attention separately from internal dependency and renewed-planning holds without weakening merge gates.
- Preserve newer owner decisions during policy approval comment recovery in both pause and merge authorization checks.
- Share exact-snapshot policy-comment recovery across pause and authorization checks, preserving newer owner decisions and active holds without private-approval fallback.
- Bind reliable PR attention labels to exact companion source, paired regressions and CI evidence; retain policy-recovery documentation and authority gates.
- Preserve coordinator dependency and amendment gates through recovery.
- Converge controller and worker lifecycle labels at every producer while preserving private authority and current-head readiness.
- Make exact coordinator renewal replays and Unreleased fragment folding idempotent.
- Bind successor companion sources, review and exact-commit CI to retained orchestrator evidence.
- Split paired-evidence digest assertions to satisfy Ruff PT018 while preserving both validation checks.
- Reconcile coordinator mismatch notices and notification lookup metadata with current controller authority, preserve hold regressions and require refreshed final-source companion delivery validation before merge or activation.
- Apply canonical formatting to the provenance-hold regression while preserving all cases and assertions within the 700-line test-module limit.
- Preserve available failed visual capture artifacts through the trusted workflow without changing candidate harnesses or treating unknown stream coverage as complete.
- Mark session-only failed visual diagnostics incomplete while preserving finalized session bytes and hashes for durable partial retention.
- Record refreshed PR #38 producer-consumer regression proof and exact source/CI bindings while preserving historical evidence and remaining activation gates.
- Resume incomplete independent source reviews with immutable assessment checkpoints, durable merge exclusion and replay-safe terminal publication.
- Restore merge-readiness regressions with valid PR identity, isolated private state and independent stale-review, wrong-App, failed-fast-check and active-writer cases.
- Prevent precommit stage reuse and certification across observed source or toolchain changes
- Keep factual coordinator holds through exact read-only prerequisite reassessment and inventory replacement
- Add a source-pinned purpose-separated capture receiver with truthful bounded transport and immutable retry evidence
- Add receipt-bound transactional coordinator authority renewal with strict replay checks
- Isolate candidate visual installation and capture from the GitHub runner and retain bounded host-owned diagnostics.
- Preserve native capture failure diagnostics, produced renderer artifacts and safe post-cleanup evidence without weakening glyph or isolation checks.
- Protect and promote the exact shared visual-rendering infrastructure helper without admitting adjacent tools or application code.
- Add isolated nonproduction native-capture source validation; exclude Python 3.8 runtime checks while preserving Python 3.9 minimum-dependency coverage.
- Reconcile resumable source review and isolated readiness regressions with current dev safeguards, preserving checked-renewal receipts and later control barriers through review completion.
- Add a source-pinned contained lifecycle diagnostic for the published PR39 baseline with separate uninstrumented and observed results.
- Preserve coordinator-held read-only preparation and reject stale closed-PR discovery denials.
- Reconcile resumable source review with current dev safeguards, preserve default and read-only preparation, and establish the concrete correction fixture before verifying retained control barriers.
- Repair read-only preparation regression lint and formatting without changing assertions, protocol cases or resumable source-review behavior.
- Made isolated Codex startup resilient to download timeouts, reuse validated dependency wheels, and resume interrupted preparation
- Move initial feature review locally, retain one-way orchestration and separate Pi repair, split fast checks from compatibility validation, and preserve reviewed successor and release-preparation publication.
- Align local-review task scope and Telegram operations with owner amendments, preserving deferred PR #9, stopped automations and existing repair controls without a new retry limit.
- Corrected local-review prompt wrapping and regression-test formatting while preserving the workflow redesign and existing validation gates.
- Bound PR #53 companion evidence to the accepted pause-preserving successor, retaining historical provenance and all administrative holds.
- Reconcile the capture receiver with current dev and route protected conflicts to guarded correction planning before worker launch.
- Preserve SQL Explorer multicursor editing, clipboard spreading and readable thin carets; repair confirmed UI and scene blockers, create-table selector clipping and strict capture readiness, with focused service-free compositor, containment, keyboard and failure regressions.
- Fixed SQL Explorer completion readiness and hidden-popup recovery, preserved thin caret text colors and inherited backgrounds, corrected modal button hover/disabled compatibility, and documented isolated full-scene review before correction publication while retaining multicursor selection, clipboard and undo behavior.
- SQL Explorer supports continuous vertical selection, VS Code-style multicursor clipboard distribution, and thin vertical carets.
- Preserve SQL Explorer multicursor selection, clipboard spreading and readable thin carets; stabilize armed-directory scene setup and semantic readiness, correct quality and scrollbar typing failures, retain CODE6 fixes and changelog history, and add focused service-free regressions.
- Improve SQL Explorer multicursors, clipboard spreading and readable carets; add bounded four-way picker rasterization evidence.
- Correct SQL Explorer disabled-color regression CSS resolution and SVG evidence lint without changing diagnostic output or multicursor behavior.
- Preserve SQL Explorer multicursors, clipboard spreading and readable carets; reconcile dev changelog history, retain bounded checkbox and picker diagnostics, correct diagnostic lint/formatting, and extend service-free regressions.
- Correct SQL Explorer diagnostic fixture context, preserve bounded region collection during lint cleanup, and normalize diagnostic regression formatting.
- Preserve SQL Explorer multicursor changes while retaining bounded type-menu observations, serialization/scaling comparison controls, and canonical GitHub coverage JSON for evidence-led repairs.
- Preserve SQL Explorer multicursor editing while supersampling visual captures, stabilizing the type-menu viewport regression, and covering editor lifecycle and clipped highlights.
- Declare Pillow in GitHub and tox test environments and format supersampling regressions without changing their assertions.
- Bound SQL Explorer cursor snapshots to live undo/redo history across editing, indentation, history eviction, and document resets, with focused lifecycle regressions.
- Fix SQL Explorer document resets to clear obsolete multicursors, preferred columns and history; cover reset rendering and editing and complete history/idle test fixtures.
- Fix detached SQL Explorer reset regressions to use an active Textual app while asserting editors remain unmounted and retaining cursor/history cleanup checks.
- Preserve SQL spaces and expanded tabs beneath primary and secondary thin carets, including completion separators, wrapping, and scrolling.
- Preserve SQL Explorer cell colors beneath focused thin carets after CSS resolution, strengthen real-renderer regressions, and reconcile dev documentation and changelog history.
- Normalize SQL Explorer caret regression signatures and assertions without changing rendering coverage.
- Reconcile SQL Explorer with current dev capture safeguards, preserving exporter regressions, operations guidance and complete feature changelog history.
- Preserve SQL Explorer ruler presentation and add bounded multicursor state, caret-layer and lossless export diagnostics with focused regressions for independent visual reassessment.
- Preserve SQL Explorer caret diagnostic text and styles with focused Unicode regressions, retain bounded dialog/ruler evidence, and distinguish journal read failures from empty results.
- Preserve SQL Explorer multicursors and dev safeguards; add bounded callback-order and original-strip evidence for ruler diagnosis with focused regressions and diagnostic lint/format corrections.
- Order SQL Explorer tab/database scene focus initialization and compare native styled rows with compositor output while preserving raw diagnostics and production behavior.
- Fix SQL Explorer diagnostic regression import ordering and formatting while preserving multicursor, clipboard, caret, and capture coverage.
- Fix SQL Explorer diagnostic regression import ordering and formatting while preserving all assertions.
- Preserve mount-ordered SQL Explorer scenes and strict regressions, correct diagnostic test formatting/imports, and retain bounded caret raster stages, explicit malformed-stage failures, and native dialog/results border evidence for GitHub diagnosis.
- Center SQL filename dialogs with mounted resize regressions, preserve current-dev validation safeguards and Python profiles, and correct diagnostic lint/format findings without weakening assertions.
- Preserve SQL Explorer caret underlines in PNG exports with span-derived strokes, causal raster coverage, lossless captured-SVG fixtures and current-dev safeguards.
- Preserve SQL Explorer editing while retaining bounded causal raster evidence, a disposable Python 3.9 renderer probe, current-versus-historical provenance regressions and behavior-preserving quality corrections for GitHub validation.
- Replace managed PR status labels atomically while preserving unrelated labels and recovering uncertain responses
- Reconcile signed task plans, questions, images and provenance with archived transport; retain RPI coordination, full visual routing and complete quality diagnostics without weakening approval or validation gates.
- Fix diagnostic tool-version lookup lint and visual/publication regression regex formatting, preserving missing-tool metadata, error propagation and all validation gates.
- Retain complete failed GitHub visual capture diagnostics and both child output streams without granting visual approval
- Reconcile resumable source review with signed local-review admission, preserving active assignments and current dev safeguards without incomplete-review correction loops.
- Repaired dev CI after force merges: lint/format findings, MinIO guard environment, Python 3.9 renderer gating, time-independent monitor fixture, raster test fixtures, font-dependent raster quarantine, and restored branch coverage for stale search-match end carets.
- Drive the post-merge compatibility Python matrix from a rolling seven-minor support policy (extended to eight while an extra lags the newest CPython), add a post-merge drift check against CPython releases and extra support (full installs in disposable environments on the newest CPython). While an extra lags, the newest-minor compatibility environment skips that extra's test modules. Everyday fast checks stay on Python 3.14.
- Replace Pi source, plan and visual reviews with signed local review admission, a narrow Pi-fix fraud check and green fast CI; protect Claude/Codex runtime configuration and accept Claude Code review receipts.
- Draw SQL Explorer editor carets as VS Code-style thick bars (left half block) between characters for main and secondary cursors in every state, keeping all characters visible, reserving soft-wrap room and scrolling so every bar stays on screen, and mapping mouse clicks past drawn bars
- Local review advances the feature dev base to merged origin/dev with a revalidation receipt and attaches the verified, completed SQL Explorer visual receipt
- Keep Pi repair preparation running when integration evidence exceeds limits: retain the redacted tail of oversized startup/build/compose diagnostics and record artifacts that exceed archive limits or are unreadable as unavailable evidence instead of aborting the repair.
- Draw SQL Explorer editor carets as full-cell blocks in the command pane input cursor style, replacing the inserted thick bar; carets before a soft wrap cover only their character.
- Treat validation-workflow repair incidents as CI-log evidence without missing integration artifacts, and report a newer CPython minor whose core dependencies cannot install yet as WAITING FOR UPSTREAM SUPPORT instead of a stale window.
- Remove SQL retry_policy arguments and restore always-retry behavior within configured attempt limits.
- Fix ClickHouse SQL Explorer metadata discovery by using literal prefix comparisons instead of unsupported LIKE ESCAPE syntax.
- Added a SQL Explorer settings menu for saved execution, keyboard, results layout, and connections preferences.
- Import published DataLens dashboards through shared revision-aware capture into new or existing projects, preserving source, locations and caches with durable local recovery. Restore deployment defaults for mixed locations; enforce dataset-plus-GUID fidelity, guard authored UI metadata and defaults, preserve all-tabs scope, selector filenames and new supported properties during pull without adopting unmanaged placements, merge remote dataset settings, and verify complete authored source independently of draft write protection. Provide a self-contained skill and audited fresh-agent evidence. Isolate SQL Explorer color tests from host NO_COLOR while verifying monochrome rendering.
- Add offline DataLens fidelity regressions for Wizard title settings and serializer metadata, omitted widget title flags, and safe rejection of empty chart bindings while preserving exact source.
- Fix ClickHouse safe replacement routing to the configured storage cluster with local staging, preserve validation and rollback, and retain ambiguous recovery artifacts across attempts.
- Add ClickHouse transfer-finalization regressions for replacement count failures, rollback recovery, and retained-artifact protection without changing coverage floors.
- Fix the ClickHouse replacement recovery test's overlong diagnostic without changing its message or assertions.
- Reconcile ClickHouse shard outage handling with storage-cluster replacement routing, stepwise rollback and recovery-artifact retention.
- Add ClickHouse shard-outage handling with ch_unavailable_shards='stop' by default, per-call overrides and alias defaults in .connections. Explicit healthy_shards mode warns prominently, reports incomplete coverage, creates new tables only on healthy shards without queued cluster DDL, and permits acknowledged rand()-only writes; recovered shards receive empty matching schema on a later write without historical redistribution. Export ClickHouseClusterUnavailableError and ClickHouseDegradedClusterWarning, validate topology and table readiness, block unsafe destructive operations, disable automatic replay after uncertain live mutations and retain recovery artifacts. Enforce synchronous cluster DDL completion and acknowledged inserts, reject conflicting server settings, and remove TypeError-based duplicate submissions. Preserve native local SQL, local-table metadata and appends, owned local-stage cleanup and actual Distributed destination checks; list selected and excluded shard destinations in degraded warnings. Preserve already-routed replacement INSERT SQL and settings without reparsing unsupported table-function column lists, distinguish cleanup-marker renames from cutovers in test fixtures, and extract physical replacement-target resolution without changing behavior to satisfy the existing complexity check. Retain the local replacement backup when any cleanup marker fails, including when the entry host belongs to the destination cluster, with regression checks that preserve its original rows and columns. Stabilize visual regression setup by waiting for complete checkbox text in both widget and compositor frames, retaining all assertions and bounded failure checks.
- Reconcile DataLens dashboard import with merged ClickHouse outage and replacement recovery safeguards while retaining stricter coverage targets
- Fix SQL DataFrame conversion for Trino rows and nested arrays while preserving backend objects and nullable scalar dtypes.
- Respect ClickHouse profile restrictions on internal probe timeouts and all required read, write, and DDL safety settings.
- Stop permanent SQL and DNS retries with native backend precedence, preserve cleanup outcomes and legacy aliases, defer reconnects, and protect safe logs.
- Add an authenticated, exact-candidate owner waiver for named source-review findings and unfinished scopes
- Keep same-key SQL writes on the server, verify checkpoint ownership and contents, and reduce memory use for SQL reads, inserts, dataframe preparation and exports. Preserve bounded Greenplum cursor reads and exact values, typed replacements, destination schema for empty truncate-inserts, Trino temporal precision and Parquet round trips, and ClickHouse replica-aware validation, exact native decoder settings, wide HTTP integers, fixed-width string bytes, CREATE UUID ordering, exact partition operands and routed Keeper identities. Keep database drivers lazy at SQL import. Avoid redundant native ClickHouse dataframe traversal and relay copies. Add demand-driven Explorer metadata, frequency-ranked completion and streaming file export. Preserve keyboard navigation and access to Settings actions. Set the Python floor to 3.10 and raise the SQLGlot, ClickHouse HTTP, pandas and Trino SDK minimums, including the dependencies required by Trino.
- Ignore physical ClickHouse column codecs when verifying logical facade/shard ownership, preserving column names, order, types and defaults.
- Repair SQL and SQL Explorer correctness across exact native values and binary buffers, certified adaptive inputs and temporal snapshots with verified timezone identities and exact clock transport, Greenplum JSON, network and temporal transport with server-certified native assignments, Trino exact reads, JSON and address casts, and temporal validation, native type identities, temporal map keys and exact decimal scale alignment, ClickHouse network and structural values, selected-client codec validation and preserved SQL type aliases, routing, logical statistics, verified source and destination ownership, complete physical-source coverage, endpoint-local rebuilds that preserve independent replica data, and protected cutovers, complete partition-scoped upserts, resource ownership, column-aware append planning, SQL rendering, retries, concurrency, counts, metadata identity and completion, and connection validation. Retain certified payloads and publication batches through accepted at-least-once data-write retries; validate authoritative schemas and outgoing transport values before target mutation while keeping empty SQL-only paths free of client encoders. Require fresh independent discovery of the current candidate, request high reasoning effort for Codex, and defer visual validation until source approval. Preserve significant whitespace in quoted SQL Explorer column prefixes through parsing, cached filtering and automatic acceptance. Preserve quoted reserved column names, literal quote characters and dots through SQL Explorer context selection and matching; keep metadata identities distinct from rendered CTE names through completion insertion. Prevent keyword completion from rewriting quoted identifiers at punctuation and paired closing-quote boundaries. Keep raw Trino catalog names distinct from legacy rendered SQL identifiers in public metadata queries. Verify staged ClickHouse replacement storage and facade endpoint ownership before replacement DDL; reject mismatched or unverifiable placement while accepting aliases proven to reference the same native endpoints. Revalidate acknowledged conversion destinations and preserve validated final target counts through finalization and metadata collection, including zero and retry isolation. Render engine-appropriate ClickHouse storage clauses, keeping MergeTree defaults and rejecting unsupported Memory keys before destination mutation. Parse native ClickHouse INSERT FUNCTION column lists across supported parser versions and preserve explicit remote targets during internal replacement writes. Require staged replacement to retain every verified original facade endpoint and grouping, with explicit reconfiguration for placement changes. Compose Trino destination map-key and effective-key equality across every declared component, including IP aliases, CHAR padding and existing numeric and temporal casts, and reject native collisions before target clearing or stage creation. ClickHouse drops certify every requested resource before mutation, retain each verified facade/storage scope, guard endpoint and table UUID identity, and constrain absence checks and bounded native-port recovery to owned resources; offline drops report pending ownership rather than guessed companion DDL. Align wrapped ownership checks with column metadata and release coordinator capacity before bounded recovery. Deduplicate equivalent drop identifiers only after full resource certification. Keep required cluster names distinct from optional coordinator scopes. Preserve native ClickHouse integer timestamp units and bounds; execute overlapping drops once per acknowledged endpoint UUID, bound cancellation-aware waits, and retain recovery diagnostics. Route query replacement through verified resource ownership and mark unresolved destructive plans. Reject adaptive input generations whose source scope changes during keyed native snapshot materialization. Validate native DateTime64 integer ticks against supported calendar bounds at their scale, compose scalar and nested timestamp-key identity without collapsing distinct DST instants, retain tuple-backed authoritative Arrays, and bind staged append/upsert DDL to verified incoming target types. Preserve coordinator and remote skip/default contracts and ordinary healthy creation without relaxing destructive scope certificates. Apply DateTime integer-second validation to supported ClickHouse DateTime32 and TIMESTAMP aliases while preserving SQL spelling. Require both operands to have date domains before metadata can certify a same-backend GP or Trino DATE conversion. Validate every frozen canonical ISO value for explicit text stages feeding existing DATE targets before publication, preserving staged payloads and directing backend-specific date syntax to source SQL casts. Preserve supported authoritative Trino and Greenplum DATE assignments through backend-owned conversion before mutation, keep adaptive raw input unchanged, validate native DATE keys and reject malformed Trino DATE declarations. Preserve supported signed BIGINT, DOUBLE, exact bounded DECIMAL and canonical ASCII text casts into authoritative Trino BOOLEAN columns before mutation, while retaining integer 0/1 inference and rejecting invalid or padded tokens without Python string truthiness. Preserve Greenplum Boolean text input, including case, ASCII whitespace and unique prefixes, through backend-owned validation and native Boolean conversion before mutation without Python string truthiness. Preserve native numeric ClickHouse Bool assignments using exact zero/nonzero conversion, including tiny Decimal values without floating point or fabricated numeric storage bounds. Validate supported explicit text stages feeding existing Greenplum and Trino Boolean targets without changing staged payloads. Apply backend-owned numeric conversion before authoritative profiles, preserving Trino BIGINT Python conversion, native SQL text-stage grammars, exact integer widths through 256 bits and finite decimal/floating text. Preserve unrelated temporal context in mixed containers, Greenplum signed zero at the final driver boundary, and native effective-key uniqueness before keyed append and differing-schema publication. Collect exhaustive discovery findings on a frozen candidate across fresh reviews until a complete round finds no additional issues; only then batch all fixes and tests, repeat discovery on the changed candidate, and retain unresolved issues without granting approval. Keep repaired findings only in private audit history; pass reviewers only open findings from the current frozen discovery batch. After batch fixes and tests, start fresh discovery without historical finding lists or repair summaries. Extend the fresh source-review budget to 7,200 seconds, including older trusted runtime adapters, without changing isolation or source-review requirements. Run implementor-assigned bounded component and integration reviews in parallel, retain exact-scope checkpoints, require exhaustive aggregate discovery before batch repairs, and bind completed clean scope reviews to compact signed approval without disclosing repaired findings. Reject malformed scoped reviewer responses with retained actionable diagnostics, and refresh only certified automatic small review plans after a merged-base change while preserving explicit author assignments. Isolate concurrent trusted reviewer imports so one worker cannot remove another worker's module during startup. Retire each completed zero-new-findings component or integration scope on unchanged source, retry only pending scopes, preserve signed discovery clearances across an explicit non-approving procedural migration, and reset all scopes when code changes. Invalidate approval when assignments change, archive authentic superseded approval receipts, and review the replacement plan without discarding signed history. Bind cleanup and replay to acknowledged native resource generations and actual execution scopes, preserve certified local sources during routed rebuilds, and retain Parquet files still referenced after failed table cleanup. Preserve exact Greenplum float wire values independently of session formatting, distinguish native NaN from SQL NULL, and verify actual connector timestamp bounds independently for each stage and destination. Preserve declared fractional scale in nested timestamp text and stop deterministic source-query failures before replacing connections. Honor the full validation deadline, including zero-valued driver timeouts and Greenplum connect/query/fetch polling. Preserve timestamp wall fields, fold and nanoseconds through exact dataframe codecs, and retain typed Trino clocks in nested bindings. Reject proven NOT NULL violations before private key staging, preserve primary cutover failures and retire only acknowledged matching native cleanup generations. Apply canonical DATE-text validation before native checkpoints. Restrict facade cutover authorization to freshly verified generations and execution scopes, advance certificates only after acknowledgements, and classify permission failures as deterministic while retaining transient write replay. Require the configured ClickHouse physical/shard cluster by default while warning about unavailable optional facade deployments; create facades only on verified reachable hosts without queuing DDL for excluded hosts, retain legacy all-cluster requirements when shard placement is unspecified, and preserve explicit wait policies, selected-data coverage and destructive-operation safeguards. Add disposable HTTP/native facade-outage scenarios with fast regression companions. Preserve cached configuration-file paths in sanitized validation diagnostics, and isolate integration manifest collection from parent test selectors with unique scenario identifiers. Treat deliberately skipped optional-facade creation as unowned, without fabricating creation acknowledgements; verify fresh loads, query creation and staged/keyed transfer across both transports while retaining recovery after ambiguous CREATE submission. Record the task-scoped owner publication exception separately from source-review approval. Integrate backend-owned retry decisions and primary-error-aware cursor cleanup while retaining transient data-write replay.

## 1.3.12.5 - 2026-10-14

- Hand off signed PRs to native-planning Pi correction agents and safely clean merged feature branches
- Reuse offline test factories, scripted SQL drivers and strict domain comparisons while preserving regression scenarios.
- Add release-activated GitHub wiki synchronization from main user documentation.
- Use explicit UTF-8 reads in GitHub wiki synchronization regressions to satisfy the strict lint gate.
- Stabilize suite-wide test boundaries and held-worker cap detection with paired real/bypassed limiter regressions, restore Parquet adapter forwarding contracts, fix evidenced lint/format findings with original-exception and interrupt cleanup regressions, and preserve startup-diagnostics guards and changelog entries.
- Fix the SQL integration startup-diagnostics guard to allow separate policy jobs while preserving required suite and diagnostic checks, with service-free regression coverage.
- Recover inactive Pi reviews and corrections, supply bounded integration diagnostics, suppress unchanged no-patch repair retries, and isolate transient evidence inventory failures.
- Keep Pi recovery discovery regressions within strict lint gates while preserving transient-failure and retry coverage.
- Build disposable integration MinIO services from the existing pinned upstream release commits to avoid denied container pulls; retain S3 setup and cleanup and add fast service-free configuration regression guards.
- Fix SQL integration fault actions to include the enabled Greenplum Compose profile while retaining the project-service guard, and reactivate loopback connection settings before auth cleanup to invalidate cached Airflow aliases. Add service-free Python regressions for both failures.

## 1.3.12.4 - 2026-10-12

- Wait for fresh-clone trust input readiness before selecting native Plan mode.
- Queue advisory integration on final PR candidates and avoid duplicate feature push matrices.
- Compare conflict fixes against current dev when enforcing protected paths.
- Verify integration repairs on PR candidates instead of launching extra dev matrices.
- Preserved ClickHouse integer rand during cluster routing without SQLGlot function-name metadata
- Run both SQL integration transports after a failure while preserving the first error, and expose captured startup diagnostics in GitHub job logs with fast service-free regression coverage.
- Make the fast SQL batch source-diagnostics regression deterministic by synchronizing both fake connection failures; cover unstarted-item cancellation separately while preserving fail-fast execution and original error/source metadata.
- Normalize SQL integration cleanup exit statuses during transport aggregation so teardown or leak-check failures neither suppress the native attempt nor replace an earlier failure; add service-free regression coverage for both cleanup phases.
- Strengthen service-free integration-runner regression coverage for failed-profile boundaries and fault-group forwarding, and document the startup evidence needed to diagnose infrastructure failures.
- Fix strict lint and formatting defects in the service-free SQL integration cleanup regression tests by grouping related case parameters, while retaining every failure combination and explicit UTF-8 log reads.

## 1.3.12.3 - 2026-10-09

- Integrate DataLens dashboard utilities as a separate module, add the preinstalled-environment dashboard skill, and provide an all optional-dependencies extra.
- Support DataLens business tabs, chart groups, dataset parameters and owned financial dashboard migration.
- Include DataLens recipe manifests in clean checkouts and downloaded skills.
- Expand public-SDK DataLens BI recipes, capability reporting, scoped reconciliation, semantic verification, and tab/dashboard import.
- Accept the measured overall coverage baseline for the expanded DataLens SDK support while preserving module-specific coverage floors.
- Added isolated Codex feature sessions and GitHub review, merge, and post-merge integration repair automation.
- Stabilize DataLens selector wiring exports across Python versions and hash seeds.
- Require owner PRs signed by enrolled machines and exact-head owner approval for policy changes.
- Record explicit per-commit user validation waivers without marking checks successful.
- Accept the launcher-owned fresh clone trust prompt before entering native Plan mode.

## 1.3.12.2 - 2026-10-08

- SQL Explorer completes namespaces with a trailing dot, adds iceberg to Trino SELECT shortcuts, and suppresses automatic closers before non-whitespace text.
- Stabilize SQL Explorer journal UI tests when exclusive background workers replace earlier selections.
- Hide generated hex-ID schemas from SQL Explorer autocomplete while preserving metadata and explicitly typed references.
- Fix SQL Explorer SELECT shortcuts and add WHERE, alias-dot, and scoped CTE autocomplete.
- Ignore delayed SQL Explorer editor events after a tab closes or the app shuts down.
- Stabilize concurrent journal and bootstrap executor tests under CI contention.
- Added an agent skill that prefers public analytics-toolkit helpers and from atk import * in consumer code.
- Cache SQL .connections entries until Python restart or explicit path reset, and include the source path in SQL failure diagnostics.
- Updated the analytics consumer skill to prefer simple scripts, toolkit Excel/path helpers, and unchanged analysis defaults and native validation.
- Add DAG Writer skill and refine analytics consumer filtering, cleanup, and connection-discovery defaults.

## 1.3.12.1 - 2026-10-05

- Add query-list concurrency and ordered batch results to insert, execute_insert, execute_create, and execute_read.
- Fix SQL Explorer set-operation column completion with newer SQLGlot scope APIs while preserving older releases.
- Run SQL Explorer visual review headlessly on the current Linux, macOS, or Windows host without VM downloads.
- Speed up SQL Explorer column completion with SELECT-only probes across all backends, preserving empty and computed ClickHouse columns.
- Reject dirty or unfinished Git checkouts before agent startup synchronization; authorize clean planning startup and restrict job polling to required workflows.
- Persist SQL Explorer table names and UI preferences beside .connections, refreshing names in an independent background worker.
- Remove the SQL Explorer table autocomplete prefix minimum and query the complete typed prefix.
- Added per-connection SQLite query journals with structured execution metadata, SQL/JSON exports, and searchable Ctrl/Cmd/Fn+H history.
- Add optional row limits to SQL reads and replace SQL Explorer subquery wrapping with outer limits.
- Persist SQL Explorer scan state and query history across updates, with successful-query-driven daily refresh and immediate targeted discovery.

## 1.3.12.0 - 2026-09-21

- Preserve nullable numeric metrics during AB validation.
- Fix large nullable-string CUPED group selection and distinguish unavailable-statistic diagnostics.
- Support setup scripts in create_table SQL sources with one-time staged insertion and owned-stage cleanup.
- Drain queued SQL Explorer scene events before visual unit-test teardown.
- Improve SQL Explorer keyboard editing, navigation, command history and resizable results; optimize metadata completion and preserve trailing comments and CTE formatting.
- Add SQL Explorer delete command, persistent editor caret, and an aligned active-column ruler.
- Allow absolute mv commands to create missing rows with a 100-line limit per invocation.
- Show a compact content-sized column ruler and let mv add at most 10 missing columns per command.
- Share column ruler numbering across all rows using the longest line without padding shorter rows.
- Keep SQL statement tokenization compatible with both typed and untyped sqlparse releases.

## 1.3.11.19 - 2026-09-07

- Fix SQL Explorer tab titles, unify hover and control selection colors, add SQL formatting, and show STOP with a full-height snake loop and smooth running timer.
- Compact the SQL Explorer search panel, add arrow navigation between replace actions, and copy result values without display formatting.
- Reduce the SQL Explorer search panel to seven rows with single-row fields and actions.
- Add SQL Explorer column and command completion, cancel stale metadata, separate result controls and notices, and add an arrow/Enter create-table form plus save/exit aliases.
- Avoid SQL Explorer status timer errors while summary widgets are being removed.
- Add SQL Explorer RUN and Find close controls, command-pane click focus, clean search notices, and browser-style tab shortcuts.
- Keep SQL Explorer macOS visual captures within the framebuffer and reject oversized terminal geometry.
- Focus the SQL editor from clicks on its pane border and status strip while preserving the selection.
- Added atk tui with virtualenv-based connection-file discovery, remembered selection, and safe workspace switching.
- Add segmented slices to compute_test_metrics.

## 1.3.11.18 - 2026-09-04

- Update SQL Explorer pane navigation.
- Add SQL Explorer result exports.
- Keep SQL Explorer command focus and cursors visible.
- Fix SQL Explorer multi-cursor navigation and modernize repository MCP tooling.
- Add tabbed SQL Explorer workspaces with queued execution and shortcut parity.
- Enforce one active SQL Explorer query per database.
- Refreshed SQL Explorer layout, query summaries, and text editing.
- Polished SQL Explorer layout and query status, added the macOS visual-review gate, and fixed SQL integration regressions.
- Stabilized SQL Explorer visual evidence timing and restored the auth integration timeout dependency.
- Preserved quoted Trino table names and hardened SQL Explorer visual teardown.

## 1.3.11.17 - 2026-09-03

- Added an optional exploratory SQL terminal interface with connection selection, query cancellation, and configurable controls.
- Install optional SQL TUI dependencies in CI.
- Support terminal-delivered Fn+Enter and Cmd+Enter in the SQL explorer.
- Preserve modern nullable pandas dtypes in SQL dataframe reads and compact explorer decimals.
- Added SSH-friendly SQL Explorer navigation, completion, cancellation, and rectangular result copying.
- Refined SQL Explorer completion and numeric result formatting.
- Added path-completing SQL file navigation and steady TUI carets.
- Fix Trino cleanup of numeric transfer-stage names.
- Enable SQL Explorer overlay arrow-key navigation.
- Added SQL Explorer multi-cursor editing, clipboard commands, and SQL file save/create flows.

## 1.3.11.16 - 2026-09-02

- Route managed ClickHouse pairs through fully deployed physical shards with safe Distributed fallback.
- Harden SQL retries, routed topology checks, empty-source handling, and staged replacement cutovers.
- Support typed and untyped SQL parser metadata across environments.
- Added the import atk convenience facade for common analytics imports.
- Added query-result insert and create helpers with canonical sql.create_table.
- Made SQL query validation portable across typed and untyped sqlparse releases.
- Fixed ClickHouse 26 cluster routing, native routed inserts, and restart cleanup.
- Fixed Greenplum safe-replace artifact names for long table identifiers.
- Released pooled source read transactions before concurrent Greenplum stage cleanup.
- Added CSV file export support to sql.read dataframe results.

## 1.3.11.15 - 2026-08-27

- Recover connections files that disappear between discovery and reading.
- Added runtime environment and Airflow Variable references for SQL connection fields.
- Added persistent zsh-compatible secret files for SQL connection references.
- Fixed ClickHouse stage readiness timeouts being misclassified as name collisions.
- Added optional ClickHouse connection-wide cluster routing.
- Reorganized tests into module-first function and area directories.
- Made cluster-routed ClickHouse transfers preserve non-replicated stage rows across replicas.
- Made Greenplum transfer replace rebuild targets from the staged schema.
- Made cluster-routed ClickHouse source staging race-free and duplicate-safe.
- Preserved integer rand() semantics in ClickHouse cluster-routed SQL.

## 1.3.11.14 - 2026-08-26

- Aligned finished-query integration coverage with idempotent Trino cancellation.

## 1.3.11.13 - 2026-08-26

- Handled Trino queries that finish during concurrent cancellation.

## 1.3.11.12 - 2026-08-26

- Kept the Greenplum bytea integration sort key non-nullable in ClickHouse.

## 1.3.11.11 - 2026-08-26

- Made SQL integration advisory for dev commits and exhaustive for releases.
- Recovered rotated SQL connections paths from remembered, caller, and working directories.
- Omit toolkit timestamps from Python logging records.
- Preserved Greenplum bytea values in ClickHouse transfers across HTTP and native drivers.
- Count fresh ClickHouse targets through their shard routing cluster.

## 1.3.11.10 - 2026-08-20

- Use native ClickHouse row encoding for nullable timezone-aware inserts.
- Cast Trino VALUES parameters to validated stage types.
- Serialize structured Greenplum JSON as canonical text for Trino VARCHAR stages.
- Normalize native ClickHouse rows using validated target types.
- Make AB parallel-load concurrency regression deterministic.
- Preserved explicit ClickHouse schemas through direct dataframe inserts for HTTP and native transports.
- Made staged-transfer coordinator fault injection one-shot across retries.
- Injected a closed staged-transfer coordinator before consolidation replacement checks.
- Wait for fresh ClickHouse target row counts to converge before retry cleanup.
- Keep Trino transfer and authentication tests compatible with stricter HTTP authentication validation.

## 1.3.11.9 - 2026-08-13

- Corrected fail-fast integration retry counts to one attempt.
- Kept the cross-backend transport round-trip independent of ClickHouse layout semantics.
- Accepted NumPy integer query IDs in SQL cancellation.
- Kept integration query cleanup artifacts JSON-safe for NumPy IDs.
- Made Greenplum partition normalization idempotent for typed specs.
- Reserved Greenplum stage identifier space for internal row types.
- Adapted structured JSON values for Greenplum batch inserts.
- Prevent Greenplum concurrent staging index collisions.
- Preserve JSON array values in Greenplum transfer inserts.
- Finalize every Greenplum worker stage during concurrent upserts.

## 1.3.11.8 - 2026-08-13

- Use authentication-neutral TCP readiness probes for auth-configured Trino services.
- Resolve integration Airflow connections through its explicit environment secrets backend.
- Stabilized real Airflow connection routing in SQL integration coverage.
- Initialized all Airflow ORM models before integration connection resolution.
- Kept Airflow SQL integration dependencies compatible with current MCP tooling.
- Split HTTP and native core SQL integration into independent CI jobs.
- Allowed split core SQL transport checks to finish on hosted CI runners.
- Normalized Trino timestamp values to target column precision before inserts.
- Aligned Hive Parquet staging timestamps with Trino microsecond precision.
- Made representative cross-backend SQL integration failures fail fast.

## 1.3.11.7 - 2026-08-12

- Validated every ClickHouse integration profile across HTTP and native transports.
- Fixed Greenplum integration health detection on clean CI runners.
- Waited for stable Greenplum readiness before integration tests.
- Connected Greenplum readiness probes over authenticated TCP.
- Copy integration auth certificates from their root-owned generator container.
- Stream SQL integration certificates through a root container read for portable Docker behavior.
- Gate SQL auth tests on consecutive end-to-end Greenplum mTLS readiness checks.
- Terminate Greenplum mTLS natively and proxy its PostgreSQL negotiation with TCP passthrough.
- Allow the Greenplum init user to install the ephemeral TLS server key securely.
- Persist SQL integration startup and Greenplum mTLS readiness diagnostics.

## 1.3.11.6 - 2026-08-12

- Fixed source-staged Trino transfers to honor Parquet mode precedence.
- Made Trino Parquet staging DDL defaults independent from SQL staging defaults.
- Stopped sql.transfer from sending internal metadata in every row.
- Validated SQL API documentation signatures and preserved wrapped changelog entries.
- Preserved UUID and timezone-aware timestamp values in Trino Parquet staging.

## 1.3.11.5 - 2026-08-10

- Batch Greenplum AB metric queries within the slice limit.
- Added optional native ClickHouse protocol support.
- Hardened staged transfers and standardized stage names across SQL backends.
- Added pipelined keyed SQL staging with bounded concurrency, validation, and ETA logging.
- Redesigned ClickHouse reconfiguration topology and defaults inputs.
- Validated ClickHouse Distributed routing coverage and configurable DDL readiness deadlines.
- Based transfer throughput and ETA on active batch loading time.
- Retried fresh ClickHouse transfer finalization before source reloads.
- Added strict Trino S3 staging schemas, credential aliases, and custom endpoints.
- Made mandatory pre-commit checks staged, resumable, cached, and parallel.

## 1.3.11.4 - 2026-07-31

- Added segmented SQL AB metrics report helper with optional Excel output.
- Added concurrent list execution to sql.execute with soft and hard concurrency caps.
- Resolved here paths from active Positron editor execution metadata.
- Supported compound queries in Greenplum temp-table rewrites.
- Required explicit Greenplum connection keys for gp_vacuum.
- Made create_sql_table replace existing targets for every schema source.
- Renamed the AB metrics report helper, made segmentation optional, and fixed
  multi-metric SQL composition.
- Replaced ambiguous AB control/test output columns with group-position names.
- Stop retries for duplicate SQL result columns.
- Fixed ClickHouse replicated DDL, sharding expressions, and deterministic retries.

## 1.3.11.3 - 2026-07-30

- Added setup and read phases to execute_read timing logs.
- Allowed repeated SQL transfer key placeholders.
- Stopped retries for deterministic ClickHouse conversion failures.
- Split keyed SQL transfer reader and writer concurrency with a bounded observable pipeline.
- Added two-phase keyed source staging and per-call source-stage bypass.
- Fixed UUID inserts and deterministic SQL retries.
- Improved SQL transfer concurrency, logging, stage reliability, and portable metadata filters.

## 1.3.11.2 - 2026-07-28

- Preserved native UUID types across SQL backends and lowered default concurrency caps to five.

## 1.3.11.1 - 2026-07-28

- Avoided ClickHouse transfer stream failures for empty validated sources.
- Added per-connection DDL creation policies for Greenplum, Trino, and ClickHouse.
- Redesigned SQL transfer staging around immutable ordinal snapshots and shared transfer identities.
- Kept Trino timestamp normalization scoped to transfer source metadata.
- Expanded cross-backend transfer integrity coverage for values, schemas, Parquet staging, and range retries.
- Removed legacy SQL compatibility modules and consolidated backend imports.

## 1.3.11.0 - 2026-07-23

- Stabilized concurrent keyed transfer test ordering.
- Bounded first-poll GitHub status receipts.
- Removed duplicate commit receipt metadata.
- Added Excel file export support to sql.read dataframe results.
- Add concurrent Greenplum leaf-partition analyze helper.
- Avoid duplicate source query execution during validated SQL transfers.
- Default SQL transfers to append unless write_mode is explicit.
- Reduced agent workflow token and retry costs.
- Fixed workflow metrics repeated-failure aggregation.
- Stopped retries for deterministic SQL configuration errors.

## 1.3.10.19 - 2026-07-20

- Expanded deep SQL integration recovery, cancellation, type, atomicity, authentication, orchestration, and DDL coverage.
- Expanded deep SQL integration recovery, cancellation, types, atomicity, authentication, orchestration, DDL, and stress coverage.
- Added inline Greenplum range and list partitions to SQL table-creation workflows.
- Made async_sql Ctrl+C cancel queued and active database work.
- Added configurable sql.read output types with direct dictionary reads.
- Reduced agent workflow output and added implementation preflight diagnostics.
- Avoided duplicate nested command output in git workflow responses.
- Added ClickHouse table reconfiguration helper.
- Preserved Trino complex query types and stopped deterministic type mismatch retries.
- Reduced agent MCP response sizes and added fail-fast validation.

## 1.3.10.18 - 2026-07-15

- Completed deterministic ClickHouse lifecycle, DML, and metadata coverage.
- Completed shared and Greenplum backend contract coverage.
- Completed deterministic SQL load and table lifecycle coverage.
- Expanded deterministic SQL transfer coverage.
- Completed deterministic SQL execution and orchestration coverage.
- Completed the reviewed residual coverage ledger and removed dominated guards.
- Added disposable Greenplum, Trino, and ClickHouse integration environments.
- Expanded SQL integration profiles, coverage matrix, and exact-SHA GitHub verification.
- Made SQL identifier tests independent of local connection files.
- Expanded exhaustive SQL integration, authentication, fault recovery, and exact-SHA verification.

## 1.3.10.17 - 2026-07-14

- Raised SQL backend adapter coverage.
- Completed SQL adapter default policy coverage.
- Raised deterministic Excel and general helper coverage.
- Raised deterministic AB MDE planning coverage.
- Completed deterministic SQL formatting coverage.
- Completed deterministic AB utility branch coverage and simplified unreachable allocation guards.
- Made deterministic coverage target updates atomic and added check-only validation.
- Expanded deterministic transfer runtime and retry coverage.
- Expanded deterministic Trino backend coverage and cursor cleanup.
- Raised deterministic ClickHouse adapter and table-creation coverage.

## 1.3.10.16 - 2026-07-13

- Added exact statement, branch, combined, and prefix coverage enforcement.
- Raised AB utility coverage and fixed NaT MDE validation.
- Raised SQL formatting coverage and added automatic one-way coverage-floor ratcheting.
- Raised SQL connection and DDL coverage with behavioral tests.
- Raised SQL transfer finalization and row-count coverage.
- Completed SQL transfer option boundary coverage and removed an unreachable check.
- Completed Parquet transfer staging coverage.
- Completed SQL transfer source streaming coverage.
- Raised SQL transfer attempt orchestration coverage.
- Expanded SQL dataframe loading coverage.

## 1.3.10.15 - 2026-07-13

- Removed hard-coded Trino parquet load adapter use.
- Added date comparison helpers.
- Added additional date period helpers.
- Added analytics_toolkit.datetime timestamp helpers.
- Added opt-in here path resolution to read_file.
- Added general.set_connections_path for explicit SQL .connections file selection.
- Added from_here and read_file_here general path helpers.
- Calibrated bootstrap inference, hardened SQL workflows, and added quality gates.
- Added explicit force-release support for version workflows.

## 1.3.10.14 - 2026-07-07

- Moved generic SQL analyze support policy behind backend adapters.
- Adapterized SQL transfer early target creation policy.
- Keep SQL upsert planning policy adapter-owned.
- Adapterized generic SQL IO dispatch.
- Adapterized SQL load insert dispatch.
- Adapterized SQL identifier quote and dialect policy.
- Adapterized ClickHouse expected column metadata implementation.
- Adapterized SQL write-mode validation.
- Kept SQL insert chunk defaults backend-owned.
- Adapterized SQL ClickHouse option normalization.

## 1.3.10.13 - 2026-07-07

- Adapterized Greenplum stage table identifier policy.
- Adapterized create_table_from_sql direct insert policy.
- Adapterized ClickHouse create-table expected column metadata policy.
- Adapterized Trino load and transfer connection defaults.
- Adapterized SQL query create-table target policy.
- Adapterized ClickHouse create-table option policy.
- Adapterized Greenplum transfer insert-page sizing policy.
- Adapterized Trino insert chunk-size option validation.
- Adapterized SQL upsert capability policy hooks.
- Adapterized SQL show_tables catalog filter policy.

## 1.3.10.12 - 2026-07-07

- Move SQL backend policy into adapters.
- Move ClickHouse lifecycle SQL into backend adapters.
- Move remaining SQL backend behavior into adapters.
- Move SQL backend helper ownership into adapters.
- Move remaining SQL backend helper ownership into adapters.
- Move SQL type and insert helper ownership into adapters.
- Move ClickHouse truncate and Trino config SQL ownership into adapters.
- Fixed Trino transfer replace to recreate target tables before staged inserts.
- Adapterized SQL transfer/load backend policy hooks.
- Adapterized SQL backend option policy hooks.

## 1.3.10.11 - 2026-06-24

- Quote discovered Greenplum stale stage cleanup names.
- Create GP and Trino SQL transfer targets before staging rows.
- Log transfer key values in keyed batch transfers.
- Fix Greenplum extract_ddl fallback.
- Added mandatory sql.transfer row-count validation.
- Added ClickHouse transfer stream-read retries with smaller retry batches.
- Handled empty missing-target SQL transfers.
- Added SQL show_queries helper.
- Redesign SQL upsert finalization for Trino and ClickHouse as partition-scoped replacement.

## 1.3.10.10 - 2026-06-23

- Tighten SQL backend registry guardrails.
- Continue SQL backend registry cleanup.
- Moved remaining SQL backend helper ownership into adapters.
- Fixed Greenplum transfer stage insert retries to refresh closed target connections.
- Fix SQL backend adapter autoreload compatibility.
- Use cancel and terminate for Greenplum query cancellation.
- Accept scalar string SQL key columns.
- Use fresh target connections for SQL transfer and load_df target actions.
- Added clean_all option to SQL stale stage cleanup.
- Allow clean_all stale stage cleanup without target_table.

## 1.3.10.9 - 2026-06-19

- Add Trino transfer mode option.
- Add workflow status diff summaries.
- Require inline predicate placeholders for keyed SQL transfer.
- Add from_table source input to SQL transfer.
- Add public SQL facade dry-run smoke tests.
- Harden SQL transfer imports against autoreload drift.
- Use per-worker stage tables for keyed SQL transfer concurrency.
- Add SQL-native AB metric comparison.
- Add three-way AB metric parity coverage.
- Refactor SQL backend registry.

## 1.3.10.8 - 2026-06-18

- Updated startup and version bump workflow.
- Route normal agent work through dev branch.
- Verify dev branch after startup.
- Push dev after agent commits.
- Consolidated AB metric batch APIs.
- Add Parquet object-storage staging for Trino transfers.
- Add Parquet object-storage staging for Trino load_df and make Parquet dependencies mandatory.
- Added configurable CTE spacing for sql_format output.
- Added union spacing and compact star select formatting.
- Add keyed SQL transfer slices.

## 1.3.10.7 - 2026-06-17

- Added three-way MDE parity coverage.

## 1.3.10.6 - 2026-06-17

- Added SQL-native MDE planning.

## 1.3.10.5 - 2026-06-16

- Refactor compute_mde_from_sql concurrency to load SQL windows via parallel_sql before in-memory scenario computation.

## 1.3.10.4 - 2026-06-16

- Added non_zero_truncate AB outlier policy as the default for sparse metrics.

## 1.3.10.3 - 2026-06-16

- Add compute_mde_from_sql concurrency.

## 1.3.10.2 - 2026-06-16

- Add SQL-backed MDE planning and start_dt window selection.

## 1.3.10.1 - 2026-06-16

- Add compute_mde aggregation policies.

## 1.3.10.0 - 2026-06-16

- Fixed agent tool root handling, fingerprint verification, and RAG ranking.

## 1.3.9.19 - 2026-06-16

- Hardened agent tool workflow safety.

## 1.3.9.18 - 2026-06-16

- Tightened agent MCP workflow guardrails.

## 1.3.9.17 - 2026-06-16

- Made agent tool commit staging explicit and improved routing status.

## 1.3.9.16 - 2026-06-16

- Harden agent workflow safety.

## 1.3.9.15 - 2026-06-16

- Hardened agent tool workflow safety.

## 1.3.9.14 - 2026-06-16

- Consolidated the agent MCP surface into intent-based workflow tools for
  startup, docs retrieval, status, version bumps, checks, git, and release
  actions.
- Updated agent instructions and agent-tools documentation to route normal
  agent work through MCP instead of direct docs assistant commands.
- Added regression coverage for the consolidated MCP CLI, status, checks, git,
  release, and version workflows.

## 1.3.9.13 - 2026-06-16

- Added mandatory agent-only MCP startup tooling for coding agents.
- Exposed docs RAG, instruction routing, repo health, version/changelog, and
  focused test recommendation helpers through `agent_tools/mcp_server.py`.
- Added `agent_tools/mcp_tool.sh` for readable terminal access to the same
  agent MCP helper functions.
- Documented the required MCP workflow in `AGENTS.md`.

## 1.3.9.12 - 2026-06-16

- Extended the agent-only docs RAG index to include `agent_docs/` and
  `agent_tools/README.md`.
- Added source metadata, query expansion, source-aware ranking, and stale-index
  warnings to `agent_tools/docs_assistant.py`.
- Added regression coverage for agent RAG retrieval while keeping public docs
  retrieval stable.

## 1.3.9.11 - 2026-06-15

- Added `trino_catalog` to `sql.show_tables()` so Trino table listings can
  use an explicit catalog when the connection alias does not configure one.

## 1.3.9.10 - 2026-06-15

- Added CUPED MDE planning columns to `compute_mde` using adjacent
  pre-experiment and experiment-like historical windows.
- Added `pre_exp_days` to configure the CUPED covariate window length.

## 1.3.9.9 - 2026-06-15

- Added a default `user_id="user_id"` argument to `compute_mde`.

## 1.3.9.8 - 2026-06-15

- Renamed the MDE planner public API to `compute_mde` and removed the old export.
- Changed `compute_mde` to build MDE planning grids across historical date
  windows and total planned experiment user counts.
- Added `compute_mde` validation for user-day grain, date windows, control share
  splits, and explicit-list or min/max/step scenario inputs.
- Changed AB outlier validation to accept `outliers_quantile=1` for keeping the
  maximum observed value unmodified.

## 1.3.9.7 - 2026-06-15

- Changed `compute_mde` to require direct `user_id`, `n0`, and `n1`
  inputs instead of the `MdePlanningOptions` bundle.
- Added `compute_mde` validation for missing, null, and duplicate user ids
  and conflicting mean and ratio metric names.
- Fixed the `compute_mde` documentation examples to show the actual output
  column names.

## 1.3.9.6 - 2026-06-15

- Made upsert finalization use explicit stage-to-target column lists for
  Greenplum and ClickHouse instead of positional `SELECT *`.
- Changed `sql.load_df(..., write_mode="upsert")` to use existing target column
  types when the target table already exists.
- Improved `sql.transfer(..., write_mode="upsert", dry_run=True)` so dry-run
  plans infer simple source query columns or show an explicit source-column
  placeholder when inference is not possible.

## 1.3.9.5 - 2026-06-15

- Added `write_mode="upsert"` for `sql.load_df()` and `sql.transfer()` with
  required `key_columns`, duplicate staged-key validation, Trino `MERGE`,
  Greenplum delete-and-insert finalization, and ClickHouse lightweight
  delete-and-insert finalization.

## 1.3.9.4 - 2026-06-15

- Added `adaptive_batch_size_step` to `sql.transfer` and changed
  rows-per-second adaptation to probe smaller and larger batch sizes before
  accepting or rolling back transfer and Greenplum insert page sizes.

## 1.3.9.3 - 2026-06-15

- Made Greenplum `sql.transfer` stage insert page size adapt from the
  `gp_insert_chunk_size` initial value when adaptive batching is enabled.

## 1.3.9.2 - 2026-06-12

- Changed `analytics_toolkit.sql_format` join conditions so `ON` starts two
  spaces after the `JOIN` indentation and join `AND` lines place `nd` directly
  under `ON`.

## 1.3.9.1 - 2026-06-12

- Changed `analytics_toolkit.sql_format` join rendering so join `ON` and `AND`
  lines align with `JOIN` lines, and removed the extra spacer between generated
  Greenplum temp-table `DROP` and `CREATE` statements.

## 1.3.9.0 - 2026-06-12

- Added `group_by_format` and `order_by_format` controls to
  `analytics_toolkit.sql_format` renderers.
- Changed the SQL formatter defaults to compact SELECT-list ordinals for
  eligible `GROUP BY` and `ORDER BY` clauses while preserving expression-based
  output through explicit `"expressions"` modes.

## 1.3.8.19 - 2026-06-12

- Changed `analytics_toolkit.sql_format` defaults to lowercase SQL keywords
  while keeping uppercase available through `keyword_case="upper"`.
- Added `sql_format.gp_rewrite_to_temp_tables()` for Greenplum temp-table
  materialization scripts from SELECT CTEs and subqueries.

## 1.3.8.18 - 2026-06-12

- Changed `sql_format.format_sql` WHERE anchor formatting so `WHERE 1=1`
  stays on one line and following `AND` conditions align below the anchor.

## 1.3.8.17 - 2026-06-12

- Added `analytics_toolkit.sql_format` with deterministic SQL formatting and
  conservative derived SELECT subquery rewrites into CTEs.
- Added SQL formatting module documentation and focused tests for formatting,
  dialect parsing, WHERE anchors, and CTE rewrite failures.

## 1.3.8.16 - 2026-06-11

- Added `gp_insert_chunk_size` to `sql.transfer` so Greenplum stage inserts can
  tune `execute_values` page sizes.

## 1.3.8.15 - 2026-06-11

- Fixed Greenplum transfer staging names so generated table identifiers stay
  within the backend identifier limit while preserving the random stage suffix.
- Stopped `sql.transfer` from running broad stale-stage discovery cleanup; a
  transfer now drops only the stage table created by its own attempt.
- Tightened explicit `sql.cleanup_stale_stage_tables()` qualification so
  unqualified stage names require `transfer_staging_schema` and Trino preserves
  catalog-qualified staging schemas.

## 1.3.8.14 - 2026-06-10

- Added `sql.cleanup_stale_stage_tables()`, a staged-table cleanup helper that
  discovers or accepts explicit stage tables and drops them with retry semantics.
- Made transfer staging cleanup always run when `transfer_staging_schema` is
  configured on the target connection.
- Removed `clean_transfer_staging_schema` from `sql.transfer` options so cleanup is
  always enabled by connection configuration.

## 1.3.8.12 - 2026-06-10

- Extracted staging-table cleanup into shared helpers used by DataFrame load and
  transfer staged flows.

## 1.3.8.11 - 2026-06-10

- Removed the `replace_target_table` argument from `sql.transfer`; write behavior now uses `write_mode` exclusively.
- Updated transfer docs and delegation paths to remove legacy compatibility input usage for transfer replacements.

## 1.3.8.10 - 2026-06-10

- Added `transfer_staging_schema` support to connection configuration for all SQL
  backends so transfers can create staging tables in a backend-specific schema.
- Changed transfer staging names to include the target user marker with
  `__analytics_toolkit_<user>__stage__<suffix>` when a transfer staging schema
  is configured.
- Added transfer schema cleanup lifecycle hooks that drop matching staging tables for
  the transfer user before transfer initialization and after finalization, while
  warning once when cleanup is enabled but staging schema is not configured.

## 1.3.8.9 - 2026-06-10

- Added ordered `time_print` context extensibility with a first-class `task_id`
  context field and wired `task_id` propagation through top-level `async_sql` and
  `parallel_sql` task dispatch paths.

## 1.3.8.8 - 2026-06-10

- Fixed throughput smoothing regression so windowed row/sec averaging is now
  compared against the previous smoothed throughput before applying deadband.
- Added per-batch transfer logging for batch duration, rows/second, and cumulative
  rows to the staged transfer progress output.

## 1.3.8.7 - 2026-06-10

- Added smoothed adaptive throughput control for transfer batching:
  `target_rows_per_second_window` and `target_rows_per_second_deadband`.
  Throughput adaptation now uses an average over the most recent batches with
  configurable deadband before growing/shrinking batch size.

## 1.3.8.6 - 2026-06-10

- Added optional transfer constraints `min_batch_seconds`, `max_batch_seconds`,
  `min_batch_memory_mb`, and `max_batch_memory_mb` for adaptive target tuning.
- Constrained adaptive time/memory targets are now propagated into runtime
  transfer batch sizing decisions and dry-run option output.

## 1.3.8.5 - 2026-06-10

- Added single explicit transfer adaptation target validation.
- `target_batch_seconds` and `target_batch_memory_mb` now conflict with
  `target_rows_per_second` so at most one mode can be configured explicitly.

## 1.3.8.4 - 2026-06-10

- Added throughput-first transfer batch adaptation via
  `target_rows_per_second=True` and switched it on by default.
- Kept `target_batch_seconds` as the fallback adaptive control for users that
  explicitly disable throughput optimization.

## 1.3.8.3 - 2026-06-10

- Corrected the public SQL partition removal helper name to
  `sql.drop_partitions()`.
- Removed the misspelled `sql.drop_paritions()` public export.

## 1.3.8.2 - 2026-06-10

- Removed the public ClickHouse per-host drop concurrency SQL input from load,
  transfer, and drop flows.
- Kept ClickHouse per-host drop retry controlled by `ch_retry_per_host_drops`,
  using the internal default worker count.

## 1.3.8.1 - 2026-06-10

- Renamed the public Greenplum partition creation helper from
  `sql.gp_create_many_partitions()` to `sql.gp_create_partitions()`.
- Removed the old `gp_create_many_partitions` facade export and function
  documentation page.

## 1.3.8.0 - 2026-06-10

- Replaced the public Greenplum-only `sql.gp_cancel_all_running_queries()`
  helper with cross-backend `sql.cancel_queries()`.
- Added explicit query id and current-user `cancel_all=True` cancellation for
  Greenplum, Trino, and ClickHouse.
- Rejected `trino_partition_column` on non-Trino partition drops before opening
  a database connection.

## 1.3.7.19 - 2026-06-10

- Replaced the public ClickHouse-only `sql.ch_drop_table()` helper with
  `sql.drop_tables()`.
- Added list input support, ClickHouse shard/distributed drop flags, and an
  `if_exists` switch to `sql.drop_tables()`.
- Renamed the public partition helper to `sql.drop_partitions()`.

## 1.3.7.18 - 2026-06-10

- Removed `sql.format_support_matrix`, `sql.support_matrix_rows`,
  `sql.airflow_connection_config`, `sql.use_airflow_connections`, and
  `sql.with_sql_connection` from the public SQL facade API.
- Kept `get_sql_connection` internal for SQL execution/load/transfer call paths.
- Removed facade-level function documentation pages for those non-public helpers and
  updated SQL support matrix/configuration docs to avoid facade references.

## 1.3.7.17 - 2026-06-09

- Merged SQL table creation into `sql.create_sql_table()` with dataframe,
  source SQL, or manual `table_schema` schema sources and `only_generate_sql`.
- Removed public `sql.build_create_table_sql()`, `sql.create_table_from_sql()`,
  `sql.ch_full_table_move()`, and `sql.build_gp_create_many_partitions_sqls()`.
- Added `only_generate_sql` to `sql.gp_create_many_partitions()`.

## 1.3.7.16 - 2026-06-09

- Removed public RAG package extras and `analytics-toolkit docs` CLI commands.
- Replaced public docs retrieval with stdlib-only, agent-only repository tooling
  under `agent_tools/`.

## 1.3.7.15 - 2026-06-09

- Changed `sql.create_table_from_sql()` to insert data by default, reuse the
  internal ClickHouse CTAS flow for same-alias ClickHouse queries, and keep
  ClickHouse schema-only creation available with `insert_data=False`.
- Removed `sql.ch_create_table_as()` from the public SQL facade and function
  documentation.

## 1.3.7.6 - 2026-06-08

- Expanded the PyPI README with concise SQL transfer, AB metric, and date
  helper examples linked to module and function documentation.

## 1.3.7.5 - 2026-06-06

- Moved release validation Python logic into organized helper modules and kept
  only the pre-commit and full PyPI release scripts at the top level.

## 1.3.7.4 - 2026-06-06

- Added release checks for module function documentation coverage,
  documentation navigation links, and README dependency metadata.

## 1.3.7.3 - 2026-06-06

- Added release checks that keep the README package version synchronized with
  `pyproject.toml`.
- Added retry handling for PyPI and TestPyPI artifact verification installs.

## 1.3.6.18 - 2026-06-05

- Reworked non-SQL module documentation into SQL-style function references and
  workflow guides.
- Removed the legacy analytics toolkit manual in favor of module documentation.
- Updated the package summary wording for the PyPI README.

## 1.3.6.17 - 2026-06-05

- Renamed backend-only SQL inputs to backend-prefixed names and updated SQL
  function documentation grouping rules.

## 1.3.6.16 - 2026-06-05

- Added `sql.generate_dummy_connections()` for writing starter direct or
  Airflow-source `.connections` files without overwriting existing files.

## 1.3.6.15 - 2026-06-05

- Changed Excel `prettify=True` percentage and bounded decimal display formats
  to two decimal places.

## 1.3.6.14 - 2026-06-05

- Reworked the PyPI README into a CRAN-style package summary.
- Added a concise root README installation section.
- Moved detailed documentation into `docs/` and linked it from the package
  summary.
- Added PyPI/TestPyPI documentation rules for docs-only changes and dependency
  table updates.

## 1.3.6.12 - 2026-06-04

- Added MIT license metadata for PyPI packaging.
- Added a TestPyPI trusted-publishing path to the publish workflow.
- Documented the PyPI/TestPyPI release checklist and trusted publisher setup.

## 1.3.6.1 - 2026-06-03

- Added regression coverage that keeps new `time_print` keyword-only options
  optional for SQL timing wrappers and public dry-run paths.

## 1.3.6.0 - 2026-06-03

- Extended `time_print` with level filtering, structured context, stream
  routing, scoped context, and injectable clocks while keeping the timestamp-only
  output format.
- Added public `time_print` configuration helpers through
  `analytics_toolkit.general`.
- Added structured context to central SQL operation/timing logs and warning
  levels for retry failure logs.

## 1.3.5.0 - 2026-06-03

- Added `compute_mde` for pre-test AB planning from historical variance.
- Added public AB option bundles `RatioMetricSpec` and `MdePlanningOptions`.
- Added quarter support to date helpers, including `add_quarters` and quarterly
  `gen_dates_list` sequences.
- Exported public SQL type aliases for common connection, backend, table, and
  task annotations.
- Added cross-module SQL to AB metrics to Excel report example.
- Added regression coverage for date sequence properties, formatter row
  ordering, SQL identifier quoting, SQL dry-run option coverage, and AB planning.

## Recent Pre-Changelog History

- `1.3.4.0`: added a guaranteed `group_size` row to AB metric formatting.
- `1.3.3.0`: added CUPED MDE outputs to AB metrics.
- `1.3.2.x`: treated deterministic ClickHouse and SQL semantic errors as
  non-retryable.
- `1.3.1.x`: added `sanitize_date` and strengthened CUPED tests.

[Documentation overview](README.md)
