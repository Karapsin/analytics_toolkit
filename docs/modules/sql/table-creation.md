[SQL module index](index.md)

# Table Creation

Table creation can start from an in-memory dataframe or from a source SQL query.
Choose dataframe-based creation when Python owns the rows. Choose query-based
creation when database metadata should define the target columns. The main
entrypoint is [sql.create_table](functions/create_table.md).

## DataFrame-Based Creation

Dataframe-based creation infers backend-native column types from pandas data.
This works well for straightforward numeric, string, date, and timestamp data.
Use `table_schema` when precision, scale, nullability, or binary/text handling
must be explicit. Use `only_generate_sql=True` to render DDL without executing
it. Use `table_schema` without a dataframe when the column types are already
known.

Replacing an existing ClickHouse target requires runtime ownership and scope
verification. `dry_run` and `return_sql` leave that verification pending;
`only_generate_sql=True` with `drop_if_exists=True` rejects the unresolved
destructive step instead of returning guessed DROP SQL.

## Query-Based Creation

Query-based creation reads the source query's native column metadata and maps it
to the target backend. When source and target have the same configured
`db_key`, row payloads stay inside the database: type conversion and validation
use native SQL rather than Python profiling. Self-reading replacements and
value-dependent explicit schema conversions first populate an owned typed
checkpoint in `transfer_staging_schema`. If this setting is missing, the
operation fails before changing the target; there is no Python-row fallback.
Metadata, row counts and acknowledgements may still be returned to Python.
 It can create an empty target table or create and insert
the query result. Cross-backend inserts use the staging and conversion machinery
of [sql.transfer](functions/transfer.md). If Python
already owns the rows, [sql.load_df](functions/load_df.md) is usually the
simpler workflow.

Replacement-source checks resolve physical table identifiers independently of
their SQL aliases. Aliased joins, quoted names and CTE aliases keep their original
bindings and the same conservative pre-mutation snapshot safeguards.

Greenplum native types, including domains, are validated by assignment into an
owned typed checkpoint when their rules cannot be proved locally. This completes
before target creation or replacement. A same-backend native SQL copy freezes
the query in the target connection's context and certifies the original SQL
projection and casts. A Python transfer certifies the actual parameter assignment.
The completed payload survives publication retries, and dry-run plans leave this
validation pending without materializing data.

The `sql` input also accepts setup statements followed by a final `SELECT`,
including CTE queries. Setup runs on the source connection before the final
query's schema is inspected. The default `insert_data=False` creates an empty
target. With `insert_data=True`, a script materializes its final query into an
owned table in the source connection's `transfer_staging_schema`.
Schema inspection and insertion both read that stage, including cross-database
inserts, and the operation removes the stage afterward. The staging setting is
required for script insertion; single-query inputs retain their existing paths.

After source certification, a publication retry can reuse the same checkpoint.
Earlier retries can rerun setup and create a fresh stage, so setup statements
should tolerate replay. User-created setup tables remain user-owned. A source-stage
cleanup failure stops retries. `dry_run` and `return_sql` show the ordered steps
without running setup; `only_generate_sql` rejects multi-statement scripts.

When both source and target are Trino, query-based creation preserves the full
native type signatures reported by Trino, including arrays, maps, rows, type
parameters, and nested combinations. Cross-backend creation continues to map
types to the target backend's portable representations.

SQL-source retries open fresh connections as needed. A retry without a certified
checkpoint repeats metadata inspection. A cross-backend insert delegates with one inner transfer
attempt so retries remain bounded by `retry_cnt`. Partial targets owned by a
failed attempt are removed before another attempt; a cleanup failure stops the
workflow rather than risking duplicate rows. Deterministic Trino type-mismatch
errors fail immediately after cleanup instead of recreating the same invalid
target on later attempts.

Qualified table names are parsed structurally. Quoted dots remain part of one
identifier, for example `"schema.with.dot"."table.with.dot"`. Unqualified
Greenplum names retain the `public` default; Trino names retain the configured
catalog and schema defaults.

## Backend Shape

Greenplum created tables default to append-only column-oriented storage and
random distribution unless a distribution key is provided.

Trino created tables use Parquet-oriented table options and can include Iceberg
partitioning and sorting options when provided.

ClickHouse distributed targets create a local shard table plus a distributed
table. Local-only targets should opt into shard-only behavior explicitly.

Storage-clause defaults follow the selected ClickHouse engine: MergeTree-family
tables retain `ORDER BY tuple()` when no sorting key is supplied, while `Memory`
and other engines receive no synthetic sorting clause. Unsupported Memory keys
are rejected before DDL; explicit clauses for other engines remain for native
engine validation. These
rules also apply to [configured staging policies](configuration.md#per-connection-ddl-defaults).

[SQL module index](index.md)
