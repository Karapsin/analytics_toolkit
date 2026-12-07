[SQL functions index](index.md)

# read

Run one SQL query through a configured connection and return the selected output shape.
Trailing `--` or `/* ... */` comments do not count as additional statements,
including when they follow a semicolon.

```python
read(db_key: 'str', query: 'str', print_queries: 'bool' = False, retry_cnt: 'int' = 5, timeout_increment: 'int | float' = 5, query_label: 'str | None' = None, return_metadata: 'bool' = False, output_type: 'ReadOutputType' = 'df', to_excel: 'str | None' = None, to_csv: 'str | None' = None, row_limit: 'int | None' = None, *, export_only: 'bool' = False, ch_unavailable_shards: 'str | None' = None) -> 'Any | SqlOperationResult'
```

## Inputs

### General Inputs

- `db_key` - connection key or alias from `.connections`; backend dispatch is selected from that entry
- `row_limit` - optional positive integer cap on supported outer result queries; defaults to `None`; unsupported statements run unchanged
- `query` - text of SQL to execute or read
- `output_type` - output shape: `df`, `scalar`, `list`, or `dict`; defaults to `df`
- `to_excel` - optional `.xlsx` output filename; writes the dataframe without its index and requires `output_type="df"`
- `export_only` - when `True`, stream to exactly one local CSV or Excel destination and return the exported row count instead of a dataframe; requires `output_type='df'`
- `to_csv` - optional `.csv` output filename; writes the dataframe without its index and requires `output_type="df"`
- `retry_cnt` - number of operation retries with fresh connections
- `timeout_increment` - delay increment used between operation retries
- `return_metadata` - when `True`, return `SqlOperationResult` instead of the historical bare value
- `print_queries` - whether to print SQL text before execution
- `query_label` - safe label added to generated SQL comments, plans, metadata, and logs

### Backend-Specific Inputs

- `ch_unavailable_shards` - ClickHouse outage policy: `None` uses the connection default (`stop` when omitted); `healthy_shards` enables ad hoc partial work with prominent warnings; see [outage policies](../clickhouse-distributed-tables.md#unavailable-shards)

## Usage

```python
from analytics_toolkit import sql

orders = sql.read(
    db_key="gp",
    query="select order_id, user_id, amount from sandbox.orders limit 100",
)
```

Write the dataframe to CSV without its index while keeping it as the return value:

```python
orders = sql.read(
    db_key="gp",
    query="select order_id, user_id, amount from sandbox.orders limit 100",
    to_csv="orders.csv",
)
```

Write the dataframe to Excel while keeping it as the return value:

```python
orders = sql.read(
    db_key="gp",
    query="select order_id, user_id, amount from sandbox.orders limit 100",
    to_excel="orders.xlsx",
)
```

Output example:

```python
orders.head()
#    order_id  user_id  amount
# 0      1001       42   19.90
# 1      1002       51   35.00
```

Export without keeping the complete result in RAM:

```python
rows = sql.read(
    "gp",
    "select order_id, user_id, amount from sandbox.orders",
    to_csv="orders.csv",
    export_only=True,
)
# rows == 1000000
```

`export_only=True` writes bounded batches to a temporary local file and replaces
the destination only after the query and writer complete successfully. A failed
attempt preserves the previous file; retries restart the query and file together.
`return_metadata=True` returns a `SqlOperationResult` with the exported count in
`rows`, `metadata.read_rows`, and `metadata.source_rows`, and no dataframe in
`data`. Empty results still include column headers. `row_limit` applies before
export. CSV compression follows the destination extension; Excel uses `.xlsx`
or `.xlsm` and rejects worksheet size overflow. Remote URLs are not supported by
this atomic export-only mode. Calls without `export_only=True` retain their
historical full dataframe return and export behavior.
The destination parent must already exist and be a directory; invalid local
destinations are rejected before opening a database connection. ZIP members use
ZIP64 from the start so unknown-size streamed results can exceed 2 GiB.

Return a single value only when the query has exactly one row and one column:

```python
order_count = sql.read(
    db_key="gp",
    query="select count(*) from sandbox.orders",
    output_type="scalar",
)

order_count
# 2
```

Use `list` for a one-column result, or `dict` for column-oriented lists:

```python
order_ids = sql.read(
    db_key="gp",
    query="select order_id from sandbox.orders order by order_id",
    output_type="list",
)
# [1001, 1002]

orders_by_column = sql.read(
    db_key="gp",
    query="select order_id, amount from sandbox.orders order by order_id",
    output_type="dict",
)
# {"order_id": [1001, 1002], "amount": [19.90, 35.00]}
```


### Limit returned rows

```python
from analytics_toolkit import sql

preview = sql.read("gp", "select order_id from sandbox.orders", row_limit=200)
len(preview)  # at most 200 rows for this SELECT
```

`row_limit` adds an outer SQL limit or reduces an existing larger literal limit.
Smaller limits, offsets, ordering, and inner limits are preserved. For
`execute_read`, only the final statement of each script is limited, including
when the input is a list of independent scripts. The returned data, exports,
and row-count metadata describe the limited result.

This option does not limit cursor fetching. Commands such as `SHOW`, `EXPLAIN`,
and mutations with `RETURNING` run unchanged without a warning. SQL that cannot
be safely parsed or rewritten also runs unchanged, including nonliteral limits,
`WITH TIES`, ClickHouse `LIMIT BY`, ClickHouse unions that require a wrapper
for a global limit, and explicit `FORMAT` queries. Omit
`row_limit` to retain the original SQL behavior. Booleans, zero, negative values,
and non-integers are rejected.

## Notes

- Prefer this short entrypoint in user-facing examples.
- Recognized permanent errors stop immediately; unrecognized errors retain the
  existing retry fallback. See the [retry policy](../retry-policy.md).
- Dataframe output infers pandas nullable extension dtypes directly from raw
  backend values. Common results use `Int64`, `UInt64`, `boolean`, `Float64`,
  and `string`; empty, all-null, mixed, or unsupported columns remain `object`.
- Nullable integers are never routed through `float64`, so large integer values
  remain exact. Dtypes are inferred from values rather than declared database
  schema metadata.
- Nested values such as Trino rows and arrays of rows remain Python objects in
  `object` columns, preserving their values and named row field access.
- Trino timestamps retain their raw fractional precision before driver rounding,
  including nested values and map keys. Native cells at precision 0–6 use
  `datetime`; precision 7–9 uses `pandas.Timestamp` when representable, otherwise
  `ExactTemporal`; precision 10–12 uses `ExactTemporal`. Exact values expose
  integer `ticks`, `scale`, source `timezone` and `isoformat()`; `wall_time`
  distinguishes a plain timestamp from an instant. Outer result shapes stay the
  same.
- Trino clocks aligned to microseconds use `datetime.time`, even with a wider
  declared precision. Other clocks use date-free `ExactClock` values with
  `ticks`, `scale`, `offset_minutes`, `timezone_name` and `isoformat()`.
  An absent offset remains distinct from UTC; no date is invented.
- Ambiguous named-zone wire values fail with guidance to project an explicit UTC
  value rather than inventing a DST fold. Calendar values outside supported
  Python representations require an explicit ISO/VARCHAR projection.
- `scalar` requires exactly one row and one column; `list` requires exactly one column.
- `dict` reads backend columns directly without creating an intermediate dataframe and requires unique column names.
- `to_excel` and `to_csv` cannot be used together in the same call.
- With `return_metadata=True`, `SqlOperationResult.data` contains the selected output shape while row metadata retains the query row count.

[SQL functions index](index.md)
