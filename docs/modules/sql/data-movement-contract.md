[SQL module index](index.md)

# Data movement and memory contract

SQL operations keep database-owned row payloads in the database whenever the
source SQL and destination use the same normalized connection key. Metadata,
counts, and execution acknowledgements may be returned to Python. Matching hosts
or backend types do not prove that distinct connection keys have the same SQL
context, permissions, or source meaning.

## Operation contracts

| Public entrypoints | Required data path |
| --- | --- |
| `create_table`, `create_sql_table`, `execute_create` with SQL source on the target key | Native SQL creation/population and validation; no Python row profiling or replay spool |
| `insert`, `execute_insert` | Native query-to-table insertion, including setup SQL |
| `create_table`, `create_sql_table` with a different source key; `transfer` | Existing cross-key routing, with bounded streaming and necessary exact-value certification/checkpointing |
| Keyed `transfer` planning | Validate duplicate values per dimension and build the existing slice list directly from the Cartesian iterator, without a second product list or product-sized validation set |
| `load_df`; dataframe-based `create_table` and `create_sql_table` | Caller owns the full input; avoid duplicate full-input insert lists and encode only the current insert page/block |
| `read`, `execute_read` returning a dataframe | The full returned result necessarily occupies memory; avoid duplicate full-result row and column containers |
| `read(output_type="scalar")` | Validate exactly one row and one column without retaining an arbitrary result |
| `read(output_type="list")` | Construct the full requested list without an intermediate dataframe |
| `read(output_type="dict")` | Construct the requested column lists without redundant full-result containers; retain unique-column-name validation |
| `read` with file output and `export_only=False` | Retain the historical full-dataframe return |
| `read` with file output and `export_only=True` | Stream into the output file and return the exported row count, optionally wrapped in operation metadata |
| `execute`; discarded setup results in `execute_read` | Consume supported row-producing statements in bounded batches; preserve native unsplit command submission and any explicitly returned command results |
| `show_tables`, `show_queries`, `table_info`, `extract_ddl` | Materialize only the requested metadata/result, not unrelated table row payloads |
| `drop_tables`, `drop_partitions`, `gp_create_partitions`, `gp_analyze_partitioned_table`, `gp_vacuum`, `ch_reconfigure_table`, `cleanup_stale_stage_tables`, `cancel_queries` | Server-side operations, plus scoped metadata/counts required for correctness and ownership |
| `parallel_sql`, `async_sql` | Inherit each dispatched operation's contract; returning a collection of requested results does not imply streaming those results |
| `get_sql_connection`, `validate_connections`, `generate_dummy_connections`, `set_missing_secrets` | Open or validate a connection, or manage local connection configuration. No table-row payload acquisition |
| `airflow_query_label`, `format_plan`, `time_print`, `get_time_print_sink`, `set_time_print_sink` | Format labels and plans or manage logging. No table-row payload acquisition |

## Safety and bounded processing

Native execution preserves exact types, destination validation, ownership,
retry, and cleanup guarantees. A same-key replacement whose query reads its own
target freezes that source in an owned database checkpoint before mutation.
Checkpoint reuse verifies the acknowledged table identity and checks its row
count and content with database-side aggregates. Only the aggregate receipt
crosses into Python.
If a required safe staging location is unavailable, fail before mutation and
identify the missing `transfer_staging_schema`; do not fall back to Python rows.
Existing explicit conversion rules, including permitted timestamp precision
truncation, still apply. Native validation must distinguish those allowed
conversions from precision loss or invalid values rejected by the existing policy.
Conversions to text preserve the toolkit's exact tagged JSON representation where
applicable, including booleans, floats and structured values. Generate that
representation in SQL; a database's plain native cast is not an equivalent substitute.

Arbitrary user-registered Python decoders or transport codecs for types actually
used by a same-key copy cannot be reproduced from database metadata. Reject the
copy before target mutation and require an explicit SQL conversion to supported
types. Never silently bypass the callback or move rows into Python to run it.
Unused registrations do not block a copy. Preserve this check on retries as well
as the initial attempt.
Apply the same fail-before-writing rule when a ClickHouse string codec cannot
be proven equivalent in SQL, including multibyte Python codecs whose decoding,
JSON escaping and re-encoding would otherwise change values. Require explicit
SQL conversion instead of silently changing codecs or reading rows into Python.
Legacy Greenplum `TINTERVAL` (OID 704) text conversions also fail before writing;
require explicit SQL conversion rather than emulating psycopg's historical
interval-parser quirks or fetching values into Python.
For ClickHouse JSON objects, preserve the tagged representation but sort object
keys deterministically. Driver block layout can change Python dictionary order
without changing the SQL object; SQL conversion does not reproduce that
transport-dependent order.
If a JSON leaf's tagged representation itself depends on transport layout, fail
before writing and require explicit SQL conversion. For example, the same JSON
Date can arrive as a Python date or raw bytes; sorting keys does not make those
tags equivalent.
ClickHouse Interval conversion uses the correct logical SQL value. Do not
reproduce the HTTP SDK bug that reads 64-bit interval data as 32-bit words.
Native text conversion binds any named timezone rules it uses. A retry cannot
reuse a checkpoint after those rules change.
On routes that previously decoded rows, supported standard ClickHouse HTTP read
formats retain their exact conversion semantics through SQL, including numeric
string formats, nullable string values,
signed unsigned-integer views and nested string tags. Fresh connections do not
erase globally registered formats; capture and honor the effective format state.
Retain existing raw SQL semantics for metadata-compatible, non-overlapping
ClickHouse copies, including equal-type generic JSON. Self-target replacements
and other routes that previously replayed decoded rows reproduce those
reader/writer transformations in SQL, including configured numeric-string
formats. New checkpoint requirements alone do not change that route distinction.

For native-transport JSON decoded replay, reject non-finite Infinity values
before writing and require explicit SQL conversion. Apply the same rule to
uncertified typed leaves: Tuple, nested typed JSON, maps with non-string keys,
nested maps, and maps inside arrays. Do not fetch rows into Python to recover
the old binary writer's behavior. These restrictions apply to decoded replay;
they do not change eligible raw SQL copies.

Different-key operations retain their existing routing and conversion rules.
`transfer` continues to require distinct source and destination keys. Necessary
full-input validation may scan bounded batches and retain a disk-backed exact
checkpoint; that checkpoint is not a full-input RAM allocation.

Driver buffering counts as memory use. Greenplum source streams use named
server-side cursors: `fetchmany()` on an ordinary client-side cursor alone does
not establish bounded memory. Schema/codec discovery must not execute and buffer
the data query before the streaming cursor. Close cursors and their transaction
resources on success, failure and cancellation.
Streaming a final result on an existing setup connection must preserve its pending
writes and caller-owned transaction. Release only transaction resources owned by
the stream, including when the caller explicitly began a transaction with
autocommit enabled.
For an idle connection with autocommit enabled, commit the owned transaction
after the complete result is drained, preserving SELECT function and session
effects. Roll back failed, cancelled or abandoned streams and restore autocommit.

Insertion retains caller-data immutability and required pre-publication
validation. Extra row-list, scalar normalization and wire encoding buffers are
bounded by the active insert page/transport block. Memory can still include the
caller's full dataframe, the explicitly requested output, a single large value,
or a driver transport block.
Direct typed ClickHouse inserts from one-shot iterators or custom Python values
retain their validated normalized values before submission. That retention
preserves pre-write validation and ensures stateful conversions run once.
Native unsplit Greenplum command batches and result-producing commands
unsupported by server cursors retain their submission
semantics even where the driver buffers their result. Ordinary reads still accept
those commands; export-only reads reject unsupported statements before execution.

Dataframe loading keeps the owned snapshot needed for caller immutability and
stable retries. Avoid no-op dataframe projections, repeated full schema
conversions for profiling and loading, extra copies of owned snapshot buffers,
and an inferred dataframe immediately cloned into another owned dataframe.
When combining privately converted known columns with opaque native columns,
reuse the owned converted buffers in the final dataframe; retain
injected-converter isolation semantics.
Scan Trino time values incrementally when only an all-values check is needed.
Key validation retains its existing exact duplicate-check state, but does not
build redundant encoded-key lists or dataframes. Reuse certified preparations
for special values only through internal ownership/provenance guarantees;
caller-provided dataframe attributes are not proof of preparation.

ClickHouse native `insert_df` traverses ordinary NumPy-backed dataframes once.
Custom iterators and extension arrays retain pre-submit traversal because their
iteration can fail after yielding rows. Typed insert paths still validate
converted values before submission.
The healthy-shard insert relay shares the current frame's value buffers when
renaming columns for the target. It keeps the source labels and values intact
and sends each frame before advancing the stream.

Transfer finalization uses the resolved column types when creating a target
from a metadata-only sample. Truncate-insert retains the existing target types.
When the source is confirmed empty, truncate-insert clears an existing target
through the backend's usual truncate operation, preserving the full target
definition.
Trino Parquet stages encode timezone-aware and high-precision timestamp text
in the format accepted by the final Trino cast, retaining fractional precision.

## Column discovery exception

Column-name discovery first tries a `SELECT * ... LIMIT 1` probe. This explicitly
permits one row to reach the client solely to obtain its description. If the
probe fails or exceeds five seconds, request cancellation and closure and try
metadata-only discovery on a fresh connection. An unresponsive driver cannot
block the fallback; any late-opened probe connection is closed when it arrives.
Never escalate to a full table read.

## Export-only reads

`export_only=True` is opt-in and requires exactly one CSV or Excel destination
and `output_type="df"`. It returns an integer row count, or a
`SqlOperationResult` containing that count without a dataframe when metadata is
requested. Existing calls retain their return contract.

Export incrementally, preserve headers and row limits, and publish the output
only after complete success. Failed or retried exports must not leave duplicate
rows or overwrite the previous destination with a partial file. CSV may spool
formatted rows to temporary disk to match whole-column formatting across
transport pages. Excel output uses bounded-memory writing and rejects worksheet
size overflow. Export-only mode requires a supported result-query syntax. It
rejects mutating CTEs, DML, `SELECT INTO`, and metadata commands before opening a
connection or executing SQL.

Explorer Save all streams an uncached, syntactically eligible single-result read directly
to an atomic CSV or Excel destination through `sql.read(export_only=True)`.
Export reruns the stored query against the selected database without the display
limit. SQL syntax cannot prove that a function is free of side effects. A rerun
can repeat the effects of a function called by the original query.
Cached results retain their snapshot/copy semantics; setup batches and
unsupported result commands keep the existing dataframe export path.
Eligibility is decided before SQL execution, and streaming failures never cause
fallback reexecution. `ExplorerSession.export_dataframe()` continues to return
a dataframe. Legacy providers retain their existing export path; the atomic
publication guarantee applies to eligible streamed exports.

## Explorer metadata contract

Always discover only the top level when activating a connection: Greenplum
schemas, ClickHouse databases, or Trino catalogs. Discover children only when a
user needs that specific namespace or table. An unqualified completion can use
the current/default namespace, never all namespaces.

Persist every successful metadata extraction, including empty listings and
column names. Retain complete snapshots across partial reads and failures.
Persist column names under their resolved physical table identity. Resolve
unqualified Greenplum relations through the search path before cache access;
`current_schema()` alone is insufficient when a later schema owns the table.
Keep ranking free of metadata reads and keep CTE/derived output identities local.
Saved deeper metadata has no timer expiry: fetch missing scopes on demand and
update existing affected scopes only after successful user SQL. Startup must
not crawl cached descendants or historical queries. Metadata failures belong in
private diagnostics, not TUI notices, dialogs, tracebacks or user result panes.

Autocomplete ranks only eligible, prefix-matching candidates. Persist counts of
accepted suggestions, scoped by connection and canonical namespace/object;
displaying a suggestion and running SQL do not increment its count. Ties are
alphabetical. Frequency must never admit names outside the active SQL scope.
Each popup reads frequency counts only for its eligible candidate identities,
without loading acceptance history from unrelated namespaces.

Automatic completion is enabled by default and can be disabled in Settings.
Offer the menu in eligible contexts even with an empty prefix; do not insert a
sole match automatically. Manual completion remains available when automatic
completion is disabled. Accepting a catalog or schema inserts exactly one
trailing dot and opens the next scoped menu. The Trino SELECT Tab chain inserts
`from ` and opens catalog completion without choosing a catalog in advance.

## Maintenance

Keep a focused regression for each operation path changed under this contract,
using fake drivers/connections and bounded generators. Cover driver buffering,
page consumption, exact values, ownership, retry and cancellation, rather than
testing source spelling. Consult the user about any newly discovered avoidable
materialization category before introducing an exception or changing its policy.

The [SQL coverage manifest](../../../integration/sql_coverage_manifest.json)
maps the public operation families above to their fast regressions and, where
applicable, disposable engine scenarios. Connection opening and Airflow label
formatting also have focused [connection](../../../tests/sql/connection/config/greenplum.py)
and [execution](../../../tests/sql/execution/plans.py) tests. The shared
[logging tests](../../../tests/general/logging.py) exercise the SQL facade's
logging exports.

- [Native query checkpoints](../../../tests/sql/dml/table/create_from_sql/native_memory_contract.py)
  cover same-key population, replacement and missing staging
- [Bounded insert pages](../../../tests/sql/backends/insert_schema/bounded_pages.py)
  cover page consumption and caller-data immutability
- [Keyed planning memory](../../../tests/sql/dml/transfer/row_batches/planning_memory.py)
  covers incremental Cartesian consumption and duplicate validation
- [Greenplum source streams](../../../tests/sql/backends/gp/source_stream.py) and
  [discarded results](../../../tests/sql/backends/gp/discarded_results.py) cover
  driver buffering, command behavior and resource cleanup
- [Read streaming](../../../tests/sql/dml/io/read/streaming.py) and
  [read outputs](../../../tests/sql/dml/io/read/outputs.py) cover requested output
  shapes, bounded acquisition and export behavior
- [Owned read outputs](../../../tests/sql/dml/io/read/owned_outputs.py) cover
  incremental release of raw columns and reuse of the requested list
- [Demand-driven metadata](../../../tests/sql/explorer/demand_metadata.py) and
  [automatic completion](../../../tests/sql/explorer/automatic_completion.py)
  cover scoped reads, persistence and suggestion behavior

[SQL module index](index.md)
