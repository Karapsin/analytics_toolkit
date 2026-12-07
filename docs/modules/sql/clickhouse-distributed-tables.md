[SQL module index](index.md)

# ClickHouse Distributed Tables

ClickHouse write helpers default to a distributed table backed by a managed
local shard table. This keeps user-facing reads pointed at the distributed table
while writes and DDL preserve the shard/distributed pair. The main workflows
are [sql.load_df](functions/load_df.md), [sql.transfer](functions/transfer.md),
and [sql.create_table](functions/create_table.md).

## Shard and Distributed Pair

The local shard table stores data. The distributed table routes reads and writes
through the configured cluster. The standard managed shard name is derived from
the requested target table.

Use shard-only mode only when the requested target should be a local table and
cluster-wide distributed behavior is not wanted.

## Cluster DDL

Cluster DDL is queued without making Python wait for the full asynchronous
ClickHouse DDL operation. The helper still checks local and cluster visibility
before inserting so lagging metadata does not silently break writes.
If that readiness check times out, staged load and transfer operations preserve
the partial table pair for policy-aware cleanup and retry the complete public
operation; they do not misclassify the partial create as a stage-name collision.
After the shard DDL scope is ready, the helper also verifies that the shard
table and expected schema exist on every host used by the effective
`Distributed(...)` routing cluster. A routing/scope mismatch fails immediately
with host-count diagnostics and guidance to correct `distributed.cluster`.

Every ClickHouse table-creation API accepts `ch_ddl_wait_policy`. When a
physical/shard cluster is specified, the default is `wait_shard`: require the
physical deployment and warn about unavailable hosts in other facade deployment
clusters. Facades are created only on verified reachable hosts; an entirely
unavailable optional facade cluster is skipped, without queuing DDL for its
excluded hosts. When no shard cluster is specified, the default remains
`wait_all` and all participating deployment clusters are required.

An explicit argument overrides `.connections`. Use `wait_all` to require both
physical and Distributed relations, `wait_shard` for physical relations only,
`wait_distr` for Distributed facades only, or `wait_none` to skip post-create
readiness polling. Explicit `wait_all` and `wait_distr` retain their facade
availability requirement. These choices do not relax cutover, rollback, cleanup,
or actual source-data coverage checks.

The helper preserves configured `Distributed` sharding expressions exactly.
In particular, `rand()` remains the integer-valued ClickHouse function rather
than being normalized to the floating-point `randCanonical()` function. Local
fallback creation for a replicated shard includes an explicit UUID when needed
by a `{uuid}`-based default replica path; the corresponding `ON CLUSTER`
statement remains unchanged.

## Connection-Wide Cluster Routing

For an alias whose reads, writes, and generated SQL should always fan out over
a cluster, configure the optional `cluster_routing` object in `.connections`.
It rewrites named read sources through the ClickHouse `cluster(...)` table
function, sends inserts to the corresponding cluster function, and adds
`ON CLUSTER` to supported DDL. Managed-pair inserts use the verified facade
sharding key; direct physical-table inserts use the configured key. Explicit
insertion functions retain their specified key.

```json
{
  "ch": {
    "type": "ch",
    "host": "one-host-from-core",
    "cluster_routing": {
      "cluster": "core",
      "sharding_key": "rand()"
    }
  }
}
```

Before rewriting a live table, routing compares every expected
shard/replica position from `system.clusters` with `system.tables`. Engine and
normalized DDL must agree on every host; replicated tables must also have one
Keeper path per shard, distinct replica names, and healthy replica metadata.
Probe errors, missing expected metadata, or inconsistent engines raise
`ClickHouseClusterTopologyError` before user SQL is submitted.

For a toolkit-standard managed pair, routing verifies that the local
Distributed facade points to the same-database `<table>_shard` relation. If
that shard exists at every expected routing-cluster position, named reads and
all insert paths route the physical shard directly. The availability policy
below runs before submission: `stop` rejects incomplete effective coverage, while
`healthy_shards` explicitly selects the usable subset. Inserts use foreground
Distributed delivery so success means acknowledged delivery. Metadata errors
remain errors under either policy.

Replicated and shared engines use `cluster(...)`, which selects one replica per
shard. Consistent non-replicated tables on a multi-replica cluster use
`clusterAllReplicas(...)` because each host is assumed to own distinct data.
Single-replica non-replicated tables use `cluster(...)`. Views retain their native
SQL and remain responsible for their sources. Automatic reads through a
non-standard Distributed facade include every independent replica host after
the physical destination and ordered column/default projection are verified.
DDL ownership stays bound to the separately verified layout. Native facade
routing is preserved where it provides the required read coverage. Toolkit-owned
stages and the lowercase `system` database use all replicas. Exact explicit
`cluster(...)`/`clusterAllReplicas(...)` wrappers around a named table are
normalized to the same engine-dependent choice when automatic routing is enabled.
Without automatic routing, an explicit `clusterAllReplicas(...)` request retains
physical-host coverage, even for replicated tables. Both three-argument
`cluster('core', 'db', 'events')` and static two-argument
`cluster('core', 'db.events')` forms are supported; quote individual identifier
components inside the latter when names contain dots. Dynamic identities fail
before submission. Extra supported function arguments are retained. Bound
qualified columns, qualified stars, aliases, CTEs and correlated references keep
their source identity when a named table becomes a cluster function. Unrelated
table functions are left unchanged.

An unqualified table in a native two-argument function uses the selected
session's current database at execution, including an acknowledged `USE`
statement. Fully qualified forms retain their explicit database. SQL-only
planning continues to require an explicit or configured namespace. The
two-argument identity must contain only identifier components: aliases,
modifiers, comments outside quoted names and extra statements are rejected.

Sources retain their complete database/table identity within each query scope.
A join between `a.events` and `b.events` keeps both sources distinct, so their
database-qualified columns and stars still resolve after routing. Implicit
sources receive distinct generated aliases; explicit aliases remain
authoritative. Bare qualifiers that do not identify one source remain
ambiguous rather than being assigned to another database's table.

Consequently, `wait_shard` is compatible with routing when the physical shard
has full routing-cluster coverage and consistent metadata. A verified route
that uses a local facade requires that facade to be ready. Failed topology
probes and missing required coverage stop the operation; `wait_shard` does not
turn them into a local fallback. An explicit
`ON CLUSTER` value from SQL, `ddl_defaults`, or a helper policy has precedence
over the connection default, so a macro such as `'{cluster}'` is preserved and
used by that statement. See
[Automatic ClickHouse Cluster Routing](configuration.md#automatic-clickhouse-cluster-routing)
for the configuration shape and validation rules.

Private `sql.transfer` stages are the deliberate exception to one-replica
reads: their non-replicated `MergeTree` parts are read with
`clusterAllReplicas(...)` so concurrent inserts can land on different replicas
without losing rows during consolidation or validation. Cluster-routed source
snapshots first create empty tables on every replica, wait for shard readiness,
and populate only one replica per shard, so the same all-replica read remains
reconnect-safe without multiplying rows. Final replicated targets continue to
use normal one-replica-per-shard routing.

Use [sql.ch_reconfigure_table](functions/ch_reconfigure_table.md) to replace a
stored Distributed cluster, sharding key, MergeTree engine, partition key,
sorting key, or table settings. The helper resolves cluster macros before
deciding whether a change stays on the current cluster or requires a
cross-cluster data migration.

Reconfiguration uses the same dedicated topology inputs as table creation:
`ch_shard_on_cluster` controls physical DDL, `ch_distributed_on_cluster`
controls facade DDL, and `ch_distributed_cluster` controls routing. This allows
a facade deployed on one cluster scope to route to shards on another. When a
shard is remote from the connected host, its DDL is inspected through the live
Distributed routing cluster. Use `to_defaults=True` to converge the managed
topology to the connection's regular `ddl_defaults` policy.

Converting a coordinator-local table to a managed pair keeps source reads,
renames, rollback and backup cleanup local. Desired physical and facade
placement do not establish ownership of same-named remote tables. Existing
facade destinations outside the verified source ownership are rejected before DDL.

Before a physical change, reconfiguration verifies that every configured source
endpoint contains the table with matching DDL. No-op and facade-only changes skip
this additional endpoint-wide source scan. Metadata identity preserves literal
backslashes and quoted function names; recognized unquoted zero-argument aliases
for the current database resolve to the operation's captured namespace.

Independent data on multiple replicas of non-replicated engines is copied per
verified endpoint when source and replacement retain the same endpoint/instance
bijection and the replacement remains non-replicated. Engine-family, sorting,
partition and settings changes remain supported within that boundary. Relocation
or pair conversion without that bijection, and conversion of such data to
replicated storage, reject before DDL with guidance to migrate each host
explicitly. This restriction does not exclude otherwise supported replicated or
single-endpoint relocations and conversions.

Validation counts replicated/shared data once per shard and independent data
once per host. For physical rebuilds, `validate_row_count=False` skips data counts,
while metadata, ownership and copy-safety checks remain mandatory. Dry plans
inspect metadata only and mark endpoint-scoped copy SQL in their options; those statements belong
to their recorded endpoints and are not a bulk script for the coordinator.

Rebuilt Distributed facades retain permitted column defaults and comments.
They exclude MergeTree storage clauses, including TTL clauses on the table and
its columns. Physical replacement storage retains those TTL declarations.
When verifying a facade/storage pair, column TTL differences alone are permitted;
column types, defaults, comments and other identity checks remain active.

Structural changes create and validate a replacement before cutover. Writers
must be paused during that window. Atomic and Shared databases use an atomic
name exchange; other database engines use a reversible rename sequence.

## Unavailable Shards

`ch_unavailable_shards="stop"` is the default for production processes.
`ch_unavailable_shards="healthy_shards"` is an explicit ad hoc mode: work with
what is currently available. The keyword applies to [sql.read](functions/read.md),
[sql.execute](functions/execute.md), [sql.load_df](functions/load_df.md),
[sql.transfer](functions/transfer.md), table helpers, and parallel execution.
An explicit argument overrides the alias default in `.connections`; `None`
uses that default, which is `stop` when the field is absent. See
[connection configuration](configuration.md#clickhouse-outage-default).

For `core` with two independent shards and one unavailable shard:

| Operation | `stop` | `healthy_shards` |
| --- | --- | --- |
| Read existing data | raise before the user query | read usable shards; result may be incomplete |
| Create a new table | raise before DDL | create only on selected healthy hosts |
| Append rows | raise before insertion | deliver every supplied row to selected healthy shards; exact `rand()` required |
| Insert from a query | raise | stream the partial source through acknowledged destination batches |
| Replace, upsert, truncate, drop, reconfigure an existing target | raise | raise while any participating scope is incomplete |
| Check target key overlap globally | raise | raise when the target is incomplete |
| No usable shard, conflicting schema, permission or SQL errors | raise | raise |

A missing replica is different from a missing shard. For replicated tables,
one usable replica per shard can preserve logical coverage. For independent
non-replicated replicas, every host owns separate data and losing one means
incomplete coverage. A reachable replica with expired coordination metadata
blocks reads and writes under both policies; a read-only replica blocks writes.
Cluster routing cannot safely exclude those reachable replicas. Reads of replicated
tables also stop if a reachable replica lacks the physical table while another
replica in the same shard has it, because the
original cluster route could select it or skip its entire shard. An unreachable
replica can still fail over to a table-ready replica in the same shard. If an
entire shard lacks the table, ad hoc reads can skip that shard and report partial
coverage without provisioning it.
Partial-source INSERT SELECT uses separate streaming and delivery connections, including for
native transport. Destructive cluster DDL still requires all participating
hosts. Preflight is a snapshot: a later failure can still interrupt an operation.
The configured entry server must be reachable; this policy does not select an
alternate entry server when the initial connection fails.

Existence and schema checks for existing replicated data also use replica
failover. With a specified shard-table cluster, default creation requires its
physical hosts and warns about unavailable hosts in other facade deployment
clusters. Missing optional facades do not make verified physical data incomplete.
Without a shard cluster, or with an explicit policy requiring facade readiness,
all participating creation scopes remain required. Destructive DDL, cutover,
and removal of transfer stages still require their complete execution scope.
A transfer using local staging can
append to an existing replicated target through a surviving replica without
cluster DDL; a transfer configured to create stages `ON CLUSTER` must wait for
all DDL hosts.

After every execution host recovers, `sql.drop_tables(..., if_exists=True)`
and explicit `DROP TABLE IF EXISTS ... ON CLUSTER` can remove a partially
created table pair under either policy. They do not create schema on the
recovered shard first. Every execution host must be reachable, and cleanup is
still refused after an uncertain structural mutation. Plain DROP without `IF EXISTS`
retains its table-readiness checks.

Ad hoc operations emit a prominent stderr banner, bold red on terminals that
support color, a red notebook banner when IPython is active, and
`ClickHouseDegradedClusterWarning`. A completion banner records the observed
coverage and whether recovery artifacts were retained. Partial coverage observed
earlier remains visible even if schema provisioning later completes. `print_queries=False`
does not suppress these warnings. With `return_metadata=True`, supported read,
load, and transfer results expose `metadata.ch_cluster_status` (expected,
selected, and excluded hosts and shards) and `metadata.data_complete`.
Transfers additionally report `source_data_complete` and `target_data_complete`.
`parallel_sql` and `async_sql` pass the policy default to each task, with
per-task overrides taking precedence. Tasks keep separate coverage, retry,
cleanup and metadata state; a degraded task does not restrict its siblings.
Row-count validation in ad hoc mode validates the observed source rows; it does
not establish that an unavailable shard had no additional data.
Partial-source transfers require a materialized source snapshot and row-count
validation. Configure source transfer staging and leave `ignore_source_staging=False`;
unstaged partial sources are refused, including when validation is disabled.
Counts and delivery then use the same snapshot even if live values change while
preserving the row count.
`ClickHouseClusterUnavailableError` identifies a rejected coverage requirement;
`ClickHouseClusterTopologyError` identifies unsafe or inconsistent topology.

Coverage and topology rejections stop the current operation immediately;
the SQL retry parameters do not poll until a shard recovers. Production
schedulers can retry the whole job after recovery. Ordinary transient
connection and data-write failures retain bounded retries, including after
submission or a lost acknowledgement. Replays may repeat already committed
effects. Uncertain toolkit-managed structural cutovers stop structural replay
and retain recovery artifacts.
Toolkit-created resources are disposable only after a plain CREATE is acknowledged
and its submitted generation is verified in the actual execution scope. Candidate
names, absence checks and successful `IF NOT EXISTS` commands do not establish
ownership. Cleanup rechecks the native instance and table identity; an unproved or
replaced generation is retained and reported. A transient failure while populating
a verified owned stage can be cleaned up and retried with fresh connections.
Each acknowledged DROP retires only its matching scope and generation receipt.

Coverage enforcement adds metadata round trips: table definitions, cluster
membership and reachability, and, where applicable, settings and replica health.
These observations are reused within the operation but refreshed on the next
operation, so small queries can incur noticeable latency. Plain local-table
operations without a cluster scope do not fan out to other hosts, but still
inspect local metadata to distinguish local and Distributed tables.

Before counting reachable ReplicatedMergeTree replicas as copies of one shard,
the toolkit verifies their actual server identities and shared live Keeper
leases. Equal path strings alone do not prove shared storage. These read-only
checks require access to each peer's actual namespace through
`system.zookeeper`; auxiliary Keeper names may differ between peers. The gateway
uses `clusterAllReplicas(..., view(...))` to read replica metadata and live leases.
It associates both with each server's UUID and native `tcpPort()`, independently
of query-local `_shard_num` ordering. Duplicate, unknown, or malformed server
identities fail certification. Every selected observer must report the same
ephemeral lease belonging to the independently identified replica owner. An
incomplete or unsupported routed proof requires a complete direct per-host
proof using the alias's configured transport; a gateway-only HTTP alias needs
the routed proof to succeed. Missing permissions or unverifiable active
identities stop certification before data is read or written.
Metadata estimates use the same replication identity check before
declaring their logical totals complete.

### How healthy-only table creation works

`CREATE TABLE new AS existing_table` copies the source definition without
copying rows, including defaults and inherited storage properties. CTAS with
`AS SELECT ...` populates the new table through acknowledged delivery.
In `healthy_shards`, CREATE AS with an explicit column schema is refused before
mutation. Use separate CREATE and population steps when specifying types,
renamed columns, defaults, constraints or indexes. This avoids replacing the
requested schema with the inferred SELECT schema. `stop` retains native CTAS behavior.
A physical `_shard` table without its logical facade is an ambiguous partial
pair, not a new target: reconcile it before loading. Healthy-only `IF NOT EXISTS`
creation checks the complete definition, including engine, keys, indexes and
settings; conflicting definitions are rejected. Appends to verified existing
targets use their established definitions instead of recreating them from defaults.
Existing-target upserts bind target preservation reads, partition mutation, final
inserts and prepared-payload replay to the same verified physical storage scope. A facade referencing storage on cluster
`B` therefore mutates that storage even when caller creation settings name `A`.
A scope verified through a cluster retains that cluster; coordinator-local or
fallback storage keeps every target-storage operation local, without inheriting
DDL defaults or automatic routing. Stage creation and stage-source routing retain
their independent policies. Offline upsert plans set `pending_existing_layout_verification=True`;
their provisional SQL uses the requested policy and does not inspect the existing
layout until execution.
Replace-style loads also prove absence in the resolved per-call creation scopes,
so an orphan physical table on another healthy host cannot contribute stale rows
when the alias has no automatic routing or cluster defaults.

DDL defaults do not enable automatic SQL routing. With `cluster_routing=None`,
plain physical-table reads, existence checks, column metadata, inserts, CREATE
and DROP stay local, even when regular-table DDL defaults name a cluster. An
append to an existing local table therefore does not require that table on
other shards. New-table creation still validates its configured DDL scopes.
Explicit
`ON CLUSTER` and Distributed source tables retain their cluster semantics.
For a local target with a partial cluster source, use separate CREATE and
INSERT SELECT statements; a partial-source local CTAS is refused before creation.

Internal cluster probes apply short timeout overrides only when the server
supports changing those settings. Locked or unavailable timeout settings retain
the server profile and existing client transport timeouts. Required shard-safety
settings must remain available and compatible with the policy; a locked,
conflicting value produces a topology error before the operation proceeds.
The same check applies to the final operation: for example, a complete-cluster
read requires `skip_unavailable_shards=0` and cannot use a profile locking it to `1`.
This applies to HTTP and native connections without changing user query settings.

The toolkit probes configured membership and reachable hosts, then inspects
database engines and existing table definitions. It does not change `core` or
create a temporary cluster definition. For a new managed pair, it creates the
physical `<table>_shard` relation and the Distributed facade separately, honoring
each configured DDL scope. Each selected host receives local `CREATE TABLE`
without `ON CLUSTER`. Offline hosts receive no queued DDL. This matters because
[ClickHouse distributed DDL](https://clickhouse.com/docs/reference/statements/distributed-ddl)
can execute queued statements when a host returns after a timeout.

All selected hosts must confirm the expected schema before loading. Atomic
physical tables share a stable UUID so default replicated-engine identities
remain consistent. Later provisioning copies the authoritative existing
schema and UUID; conflicting definitions are rejected rather than overwritten.
For replicated engines, every selected host's macros, effective Keeper path,
and replica name are validated **before any CREATE**. Independent shards must
have different paths and replicas within a shard must have distinct names.
Healthy-only new replicated tables require UUID-isolated paths; multi-shard
paths must contain `{shard}`. New replicated tables therefore require an Atomic
database; Ordinary remains supported for non-replicated tables. Explicit server
macro overrides follow [ClickHouse replicated-engine rules](https://clickhouse.com/docs/reference/engines/table-engines/mergetree-family/replication).
Nested or escaped identity templates and unverified UUID overrides are refused.
Server-default engine arguments require readable
`system.server_settings`; otherwise specify explicit macro-based arguments.
Unverifiable or colliding identities are refused before mutation.
Replicated or Shared database engines are refused for healthy-only creation:
local DDL there could propagate beyond the selected hosts. Atomic and Ordinary
databases are supported. The client must be able to connect directly to selected
remote hosts; native connections use their configured cluster ports, while HTTP
connections use the alias HTTP port. Credentials and TLS settings come from
the alias.

Reads do not provision schemas. If shard 2 returns without the new table, an
ad hoc read continues using table-ready hosts and warns. A later
`healthy_shards` write creates matching **empty** tables on the recovered healthy
hosts, verifies them, and can use both shards for future random writes.
Historical data stays on its original shard. Native replication can refill a
recovered replica of that same shard; the toolkit does not copy historical rows
or join independent shards to one Keeper group. `stop` does not implicitly repair
missing tables. For example, 100 rows written to shard 1 during the outage stay
on shard 1 after shard 2 returns; recovery does not redistribute those 100 rows.

### Write delivery and recovery

When a retry deliberately drops a disposable snapshot, its retained creation
identity is cleared. Recreating it populates the observed source again before
counting and delivery. Finalization inserts into an empty target created by the
same operation; it does not require a replacement of that newly created target.

Writes with degraded logical destination coverage require the effective sharding
key to be exactly `rand()`. A surviving usable replica in every logical shard
preserves coverage and permits the normal deterministic key. Independent host
data and explicit all-replica requests require physical host coverage.
Deterministic keys under degraded logical coverage, parameterized random
expressions, unknown dependencies, and
nonstandard managed pairs are rejected when safe routing cannot be established.
Cross-cluster facade/data routing remains supported in strict mode; ad hoc
routing requires their routing clusters to agree. Batch selection uses original
shard identities and synchronous delivery with skipping disabled on the insert.
This prevents missing destinations from silently dropping supplied rows. Read
skipping is kept separate: ad hoc `INSERT SELECT` uses a client dataframe stream
and therefore has additional network and memory cost per batch.

A successful acknowledgement cannot make an operation atomic across shards.
Transient data-write failures retry the whole operation with fresh connections,
including native `INSERT FORMAT` and lost acknowledgements. A partial chunk or
an accepted write may therefore be submitted again and duplicate rows. This is
at-least-once delivery; set `retry_cnt=1` when replay is unacceptable. Deterministic
SQL, configuration and topology errors remain non-retryable.

After an upsert has certified its complete partition-rebuild stage, retries
reuse that stage and the same partition mutations. They do not recompute
preserved rows from an already modified target. This permission applies only
to the prepared upsert's exact partition drops and does not permit replaying
unrelated structural changes.

Toolkit-managed structural cutovers follow a separate recovery journal.
Uncertain rename/exchange submission or rollback raises `AmbiguousSqlReplaceError`
and retains stages, replacements and backups for reconciliation. Those structural
steps are never blindly restarted. Inspect the retained state before recovery.
Raw settings that contradict the selected policy are rejected. Neither mode
turns authentication, schema, or query errors into an empty successful result.

## Replace and Drop

Before staged replacement of an existing managed pair, the toolkit verifies
actual storage and facade endpoint ownership. For same-topology pair-to-pair
replacement, desired physical and routing scopes must identify the verified
existing native instances; cluster aliases require the same proof. When the
original facade execution scope is known, the desired facade scope must also
have verified equivalent complete endpoint membership and shard and replica
grouping. Narrowing that scope to the coordinator or a subset is a placement
migration, not a staged replacement. Unsupported placement changes stop before
replacement DDL. Perform a supported storage or facade placement migration first
with [sql.ch_reconfigure_table](functions/ch_reconfigure_table.md).

Replicated offside storage is checked independently of endpoint placement.
Before its CREATE, every prospective path is expanded from actual destination
macros, database, table and submitted UUID and compared with the source paths
reported by `system.replicas`. An overlapping or unresolvable path stops before
CREATE; a different replica name or Keeper alias does not make shared storage
safe. Distinct fixed paths are supported. UUID paths receive a verified explicit
Atomic generation that is also used by the submitted CREATE.

Supported conversions between a managed pair and a plain table still use guarded
automatic reconfiguration before offside replacement. The acknowledged
destination layout is then verified, and replacement writes and row counts use
that actual scope, whether remote or coordinator-local. Appends and upserts
continue to use the verified existing layout.

Replace flows build and populate offside physical and Distributed tables,
validate row counts and a destination fingerprint, then exchange names in an
Atomic/Shared database or use a reversible rename sequence. The old target is
not dropped before the replacement is ready. A failed rollback raises
`AmbiguousSqlReplaceError` and preserves new `__replace_guarded_...` recovery
artifacts across operations. Unresolved guarded artifacts and active replacement
work block another replacement until reconciled. After verified successful cutover,
cleanup tables receive a `__discardable` suffix before best-effort deletion;
inactive completed leftovers and legacy artifacts retain automatic cleanup.
If marking a cleanup table fails after a verified successful cutover, the
replacement still succeeds and logs a warning. The affected artifacts remain
for reconciliation and are not automatically replayed or deleted.
An inactive guarded artifact alone is insufficient evidence for deletion: inspect
all shards and reconcile the current target and recovery tables first.
Failure to inspect recovery metadata also stops a replacement before mutation.

Aliases without `cluster_routing` retain native SQL text, including joins between
Distributed tables and local dimensions. Distributed sources are preflighted
without turning other tables into cluster-function reads. In `stop`, native
commands and syntax outside SQLGlot's dialect pass through after known declared
cluster scopes are checked; unmodeled query scopes are not inferred.

[sql.drop_tables](functions/drop_tables.md) verifies the existing relationship and
the complete selected endpoint scopes before its first DROP. Existing endpoint
resources require verified native UUIDs and complete definitions. Ordinary
databases retain zero table UUIDs and bind ownership to their verified database
engine, exact name, definition and server/endpoint scope. A zero UUID cannot
distinguish recreation with the same definition. Unverifiable metadata stops
before DDL. The facade and physical storage keep
their separate verified placements: a facade on `A` that
references storage on `B` does not authorize dropping an unrelated `A` companion
or a same-named logical table on `B`. Role flags select the facade, physical
storage or both; they do not infer ownership from names or desired DDL defaults.
Absence waits and per-host recovery use those same resources and discovered
native endpoint identities; recovery rechecks their verified table and server
identities. Unavailable selected endpoints stop the drop, even with
`if_exists=True`; that flag permits verified table absence, not incomplete
endpoint coverage. `ch_cluster=None`
restricts the operation to verified coordinator-local resources and rejects a
selected remote or multi-host role.
Offline plans defer resource and layout resolution without opening connections;
their provisional execution requirements are not certified DROP statements.

[SQL module index](index.md)
