[SQL functions index](index.md)

# create_table

Create a SQL table from exactly one schema source: a dataframe, a source SQL
query, or an explicit table schema.

```python
create_table(db_key: 'str', table_name: 'str', df: 'pd.DataFrame | None' = None, *, sql: 'str | None' = None, source_db: 'str | None' = None, insert_data: 'bool' = False, drop_if_exists: 'bool' = False, if_not_exists: 'bool' = False, gp_distributed_by_key: 'str | Sequence[str] | None' = None, gp_partitions: 'Mapping[str, Any] | None' = None, partition_by: 'Sequence[str] | str | None' = None, order_by: 'Sequence[str] | str | None' = None, ch_engine: 'str | None' = None, ch_cluster: 'str | None' = None, ch_sharding_key: 'str | None' = None, ch_distributed_table: 'bool | None' = None, ch_distributed_engine_template: 'str | None' = None, ch_distributed_cluster: 'str | None' = None, ch_shard_on_cluster: 'str | None' = None, ch_distributed_on_cluster: 'str | None' = None, ch_ddl_ready_timeout_seconds: 'float | None' = None, ch_ddl_wait_policy: 'str | None' = None, ch_only_shard: 'bool' = False, ch_replace_table: 'bool' = False, retry_cnt: 'int' = 5, timeout_increment: 'float' = 5, dry_run: 'bool' = False, return_sql: 'bool' = False, only_generate_sql: 'bool' = False, query_label: 'str | None' = None, return_metadata: 'bool' = False, table_schema: 'Mapping[str, str] | None' = None, drop_target_if_exists: 'bool | None' = None, ch_unavailable_shards: 'str | None' = None) -> 'str | SqlPlan | SqlOperationResult | int | None'
```

## Inputs

### General Inputs

- `db_key` - connection key or alias from `.connections`; backend dispatch is selected from that entry
- `table_name` - target or source table name, depending on the helper
- `df` - dataframe whose columns are used to infer table DDL
- `sql` - source query, or setup statements followed by a final `SELECT`, whose metadata defines the target columns
- `table_schema` - explicit backend-native column type mapping for created tables
- `source_db` - source connection key for `sql`; defaults to `db_key`
- `insert_data` - when `sql` is provided, also insert the query result after creating the table
- `drop_if_exists` - drop an existing target before creation from any
  schema source (`df`, `sql`, or `table_schema`)
- `if_not_exists` - skip the whole operation when the target already exists;
  it cannot be combined with `drop_if_exists`
- `retry_cnt` - number of operation retries with fresh connections
- `timeout_increment` - delay increment used between operation retries
- `dry_run` - when `True`, return a plan without mutating the database
- `return_sql` - when `True`, return a `SqlPlan` instead of mutating a database
- `only_generate_sql` - when `True`, return generated SQL as a formatted string instead of a plan or mutation
- `return_metadata` - when `True`, return `SqlOperationResult` instead of the historical bare value
- `query_label` - safe label added to generated SQL comments, plans, metadata, and logs
- `partition_by` - partitioning columns or expression for created tables, interpreted according to the target backend
- `order_by` - ordering or sorting columns or expression for created tables, interpreted according to the target backend

### Backend-Specific Inputs

- `ch_unavailable_shards` - ClickHouse outage policy: `None` uses the connection default (`stop` when omitted); `healthy_shards` enables ad hoc partial work with prominent warnings; see [outage policies](../clickhouse-distributed-tables.md#unavailable-shards)

- `gp_distributed_by_key` - distribution key column or columns for created Greenplum target tables
- `gp_partitions` - initial Greenplum range or list child definitions used with the single `partition_by` column
- `ch_engine` - engine to use for created ClickHouse local shard tables
- `ch_cluster` - deprecated compatibility shortcut for both execution clusters and the routing cluster
- `ch_sharding_key` - sharding expression used for generated ClickHouse distributed table DDL
- `ch_distributed_table` - whether the rendered ClickHouse DDL should include a `Distributed` table
- `ch_distributed_engine_template` - override for the configured `Distributed(...)` engine template
- `ch_distributed_cluster` - routing cluster inside the Distributed engine
- `ch_shard_on_cluster` - execution cluster for shard or physical-table DDL
- `ch_distributed_on_cluster` - execution cluster for Distributed facade DDL
- `ch_ddl_ready_timeout_seconds` - overall ClickHouse post-create readiness deadline; explicit values override the connection default
- `ch_ddl_wait_policy` - `wait_all`, `wait_shard`, `wait_distr`, or `wait_none`; explicit values override the ClickHouse connection policy
- `ch_only_shard` - for ClickHouse, create or mutate only the local table instead of a distributed/shard pair
- `ch_replace_table` - whether rendered ClickHouse DDL should use replace-style table creation

## Usage

```python
import pandas as pd
from analytics_toolkit import sql

df = pd.DataFrame({"user_id": [1], "score": [10.5]})
sql.create_table(
    db_key="gp",
    table_name="sandbox.scores",
    df=df,
)
```

```python
from analytics_toolkit import sql

sql.create_table(
    db_key="gp",
    table_name="sandbox.scores",
    table_schema={"user_id": "BIGINT", "score": "DOUBLE PRECISION"},
)
```

```python
from analytics_toolkit import sql

ddl = sql.create_table(
    db_key="gp",
    table_name="sandbox.scores",
    table_schema={"user_id": "BIGINT", "score": "DOUBLE PRECISION"},
    only_generate_sql=True,
)
```

```python
from analytics_toolkit import sql

sql.create_table(
    db_key="gp",
    table_name="sandbox.scores",
    sql="select user_id, score from sandbox.source_scores",
    source_db="trino",
)
```

Output example:

```python
ddl
# 'CREATE TABLE sandbox.scores (...);'
```

Setup statements can prepare the source before schema inspection:

```python
from analytics_toolkit import sql

sql.create_table(
    "gp",
    "sandbox.scores",
    sql="""
        CREATE TEMP TABLE prepared_scores AS
        SELECT user_id, score FROM sandbox.source_scores;
        SELECT user_id, score FROM prepared_scores;
    """,
)
# None: creates an empty target with the final query's columns
```

Set `insert_data=True` to populate the target. For scripts, the source alias
must configure `transfer_staging_schema`:

```python
rows = sql.create_table(
    "trino",
    "sandbox.scores",
    source_db="gp",
    sql="""
        CREATE TEMP TABLE prepared_scores AS
        SELECT user_id, score FROM sandbox.source_scores;
        SELECT user_id, score FROM prepared_scores;
    """,
    insert_data=True,
)
# rows is the inserted-row count, for example 42
```

## Notes

- SQL-source writes on the same `db_key` keep row payloads inside the database.
  Self-reading replacements use an owned server checkpoint and require
  `transfer_staging_schema`; missing configuration fails before target mutation,
  without falling back to Python profiling. Metadata and row counts may still
  be read by Python. See the [data movement contract](../data-movement-contract.md).

- The default is a plain `CREATE TABLE`. An existing target is rejected before
  population, including SQL sources. Choose `drop_if_exists=True` to replace it
  or `if_not_exists=True` to skip both creation and population.
- Query inputs whose declared types cannot prove an exact fit are scanned completely
  before target creation or replacement. The certified rows are replayed from a local
  exact-value checkpoint; target retries do not rerun the mutable source query.
  Greenplum types whose assignment rules require the server use an owned, typed
  checkpoint before live DDL. Native SQL copies first freeze the query in the
  target connection's SQL context, then certify its actual projection and casts;
  Python inputs use the parameter writer's assignment rules. The native checkpoint
  retains values across publication retries. Creating these private tables requires
  CREATE permission in the target staging schema and USAGE on the selected types.
  Replacements also freeze queries bound to the existing target before destructive
  DDL; ClickHouse includes its verified physical storage. Uncertain source namespace
  bindings are frozen conservatively. Metadata-proven, disjoint
  native copies retain their server-side streaming path. Dry-run plans mark pending
  validation and source-overlap checks without scanning data or creating snapshots.
- ClickHouse query, dataframe and schema creation use the same resolved creation
  policy, including independent physical, facade and Distributed routing scopes.
  Existing local tables own only their named storage; companion ownership requires
  a verified Distributed reference and compatible physical table.
- `sql.create_sql_table` remains as a compatibility alias and emits a
  `DeprecationWarning`; new code should call `sql.create_table`.
- The legacy `drop_target_if_exists` keyword is accepted with a
  `DeprecationWarning`; use `drop_if_exists`.

- The public helper opens and closes its own connections and retries the whole
  create operation. With `drop_if_exists=True`, every attempt safely
  drops the target before creating it, including dataframe and explicit-schema
  creation. SQL schema sources retain certified adaptive input across retries;
  metadata-proven direct copies repeat source inspection and the optional insert.
- Cross-backend SQL inserts use a single inner transfer attempt so
  `retry_cnt` controls the total number of whole-operation attempts rather than
  multiplying nested retry counts.
- Same-Trino SQL sources preserve native type signatures such as
  `array(varchar)`, `array(varbinary)`, `map(...)`, and `row(...)`; cross-backend
  sources continue to use portable target-type mapping.
- A failed attempt removes a target created by that attempt before retrying. If
  cleanup cannot be confirmed, the operation stops instead of retrying against
  a partial target; pre-existing targets are never removed unless
  `drop_if_exists=True`.
- With `drop_if_exists=True`, ClickHouse dry-run plans leave existing-resource
  ownership and drop scopes pending. SQL-only generation cannot express that
  unresolved verification and raises an actionable validation error; execute
  the operation or use a plan. Other backends retain their generated target
  drops before creation.
- Deterministic Trino `TYPE_MISMATCH` failures are not retried.
- Source queries that return duplicate column names fail immediately without
  retrying.
- Pass exactly one of `df`, `sql`, or `table_schema`.
- Greenplum `partition_by` and `gp_partitions` must be supplied together.
  `gp_partitions` applies only when this operation creates the target; use
  `gp_create_partitions` to add later children.
- `only_generate_sql=True` with `sql` inspects source query metadata but does not create, drop, or insert data.
- Scripts run setup on the source connection, then use the final `SELECT`
  (including CTE queries). With `insert_data=False`, only its schema is needed.
  With `insert_data=True`, the final query is materialized once per attempt in
  the source's `transfer_staging_schema`; both schema inspection and insertion
  read that stage. Single-query inputs keep their existing execution paths.
- Script retries rerun setup on a fresh connection and create a fresh stage.
  Setup statements should tolerate replay. The operation removes its own source
  stage on success or failure; it does not remove user-created setup tables.
  Failure to clean up the stage stops retries and reports an error.
- `dry_run=True` and `return_sql=True` show ordered script plans without executing
  setup or inspecting the database. Stage names in these plans are placeholders.
  `only_generate_sql=True` rejects scripts because schema discovery could require
  executing setup statements.
- `retry_cnt` must be a built-in positive integer. `timeout_increment` must be
  a finite non-negative real number; the same validation applies to dry runs
  and generated-SQL paths.

[SQL functions index](index.md)
