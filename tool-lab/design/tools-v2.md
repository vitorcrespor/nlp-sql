# nl2sql tool contracts, v2

Four MCP tools: `db_list_tables`, `db_describe_table`, `sql_validate`, `sql_execute`.

Design principle: **deterministic operations are tools; judgment stays in the agent.** Introspection, validation, and execution are deterministic and must never be done "in the agent's head". Drafting SQL and interpreting rows are judgment and stay out of the tools. No tool contains LLM logic; identical inputs always produce identical outputs (except `duration_ms`).

The tools double as the reranker for a generate-k → validate → rerank loop driven by a small fine-tuned model. That drives two requirements: every error must carry enough information (code + hint + position + structured detail) for a one-shot repair, and every cost signal must be a number an agent can sort on, not prose alone.

A mock server can be built from this spec alone. Everything normative is stated with exact field names, types, ranges, defaults, and fixed message/hint templates.

---

## 0. Conventions shared by all four tools

### 0.1 Server configuration (fixed, not a parameter)

| Key | Type | Default | Notes |
|-----|------|---------|-------|
| `database_id` | string | required | Short stable identifier, e.g. `analytics-replica`. Returned in every response. |
| `dialect` | string | `postgres` | v2 specifies Postgres behavior. The field is still returned so the agent never assumes. |
| `statement_timeout_ms` | integer | `10000` | Applies to `sql_execute` and to the EXPLAIN inside `sql_validate` (halved there, see 0.5 layer 7). |
| `max_rows_default` | integer | `1000` | `sql_execute` default. |
| `max_rows_cap` | integer | `5000` | Hard upper bound on `max_rows`. |
| `cost_scan_rows_warn` | integer | `10000000` | `sql_validate` warning threshold (10M rows scanned). |
| `cost_scan_rows_block` | integer or `null` | `null` | If set, validation fails with `cost_guard` above this. |
| `list_tables_page_size` | integer | `25` | Default and maximum page size for `db_list_tables`. |
| `sample_values_max` | integer | `5` | Max values in `sample_values`. |
| `sample_cardinality_max` | integer | `200` | Columns with more distinct values get `sample_values: null`. |
| `query_budget_per_conversation` | integer or `null` | `null` | Max `sql_execute` calls per conversation if set. |
| `query_max_length` | integer | `20000` | Character limit on any submitted query. |

The agent never sees credentials; the connection string is server configuration.

### 0.2 Identifier rules (database identifier consistency)

- Every table in every response is identified by a **fully qualified name**: `"<schema>.<table>"`, both parts exactly as they exist in the catalog (lowercase unless the table was created quoted). `schema` and `table` are also returned as separate fields wherever a table is described, so an agent never has to split a string.
- Every `database` field in every response equals `database_id`. If a harness ever sees two different values, it is talking to two servers — it must stop and report.
- `db_describe_table` accepts exactly three forms for `table`: `"schema.table"`, unqualified `"table"` (resolved against the configured `search_path`, default `public`), and SQL-quoted `"schema"."table"`. Casing variations do not match: `Orders` does not resolve to `orders`. The returned `table` field is always the canonical qualified name.
- Every column is named exactly as stored. Descriptions may be any language; identifiers never are.
- Column-level diagnostics inside errors use `schema.table.column` (or the shorter form the query itself used), so the agent can grep its own SQL for it.

### 0.3 Response envelope

Every tool returns one JSON object:

```json
{
  "database": "<database_id>",
  "dialect": "postgres",
  "ok": true,
  "...": "tool-specific fields, present only when ok is true"
}
```

or, on failure:

```json
{
  "database": "<database_id>",
  "dialect": "postgres",
  "ok": false,
  "error": { "...": "see 0.4" }
}
```

Rules: `ok: true` responses omit `error` entirely. `ok: false` responses contain **only** `database`, `dialect`, `ok`, `error` — no partial results. "Did it fail" is therefore a single-field check for a small model, and a failure can never be mistaken for an empty result.

### 0.4 Error object (shared shape)

```json
{
  "code": "<fixed enum, see sections 1-4>",
  "message": "<one sentence, stable template, no driver text>",
  "hint": "<one imperative sentence: what to change>",
  "position": { "line": 2, "column": 14, "offset": 31 } | null,
  "detail": { "<code-specific structured fields>" }
}
```

- `code` is from a fixed enum per tool; the full set is listed in each tool's error table.
- `message` is generated from a fixed template; it is never a raw libpq/psycopg string. Driver errors are mapped via 0.6.
- `hint` is deterministic: the same code plus the same `detail` always yields the same hint. It tells the model the one change most likely to fix the statement.
- `position` points at the **start of the offending token**, 1-based `line` and 1-based `column` counted in characters (Unicode code points), plus 0-based `offset` into the original query string. `null` when the error has no location.
- `detail` holds structured data (e.g. candidate names, counts, thresholds) the agent can use programmatically instead of parsing the hint.

### 0.5 Read-only and single-statement enforcement (layered)

Enforcement is server-side on **every** tool that accepts SQL. Layers run in order; the first failure short-circuits:

1. **Transport**: the connection is a read-only role (`default_transaction_read_only = on`, SELECT-only grants) **and** the server wraps each statement in `BEGIN READ ONLY` ... `ROLLBACK`, so a misconfigured role still cannot commit.
2. **Length and content gate**: `query_too_long` if > `query_max_length` characters; `invalid_argument` if it contains a NUL byte.
3. **Lexer/parser gate**: the query is parsed with a real SQL parser (libpg_query or equivalent) before anything reaches the database. Parse failure → `parse_error` with position, `detail.expected_tokens`, `detail.near_token`.
4. **Single statement**: after parsing, the statement list must have length exactly 1. Zero statements (empty or comment-only after normalization, 0.7) → `empty_statement`. Two or more → `multiple_statements` with `detail.statement_count`.
5. **Statement kind**: the single statement's root must be `SELECT`, or `WITH` whose final statement is `SELECT`, or a set operation (`UNION` etc.) whose branches are all `SELECT`/`VALUES`/`TABLE`. Accepted leaf forms: `SELECT`, `VALUES (1)`, `TABLE t`. Rejected with `not_select` (and `detail.statement_type`): `INSERT`/`UPDATE`/`DELETE` (including `... RETURNING`), `SELECT ... INTO`, data-modifying CTEs (`WITH x AS (DELETE ...)`), `DO`, `CALL`, `COPY`, `EXPLAIN`, `VACUUM`, `LOCK`, `SET`, `SHOW`, `GRANT`, `CREATE`/`ALTER`/`DROP`, `TRUNCATE`, `MERGE`.
6. **Function allow-list**: any function call not in the configured allow-list is rejected with `function_not_allowed`. Default allow-list: everything in `pg_catalog` except a deny-list, plus operator-marked safe functions in other schemas. Default deny-list: `pg_read_file`, `pg_read_binary_file`, `pg_ls_dir`, `pg_sleep`, `pg_terminate_backend`, `pg_cancel_backend`, `pg_reload_conf`, `pg_advisory_lock` (and `_*_` variants), `pg_export_snapshot`, `lo_import`, `lo_export`, `current_setting`, `set_config`, `dblink` (and variants), `pg_stat_file`, `pg_start_backup`, `pg_stop_backup`, `pg_switch_wal`. This is a hard block, not a hint — it is the defense against `pg_sleep` DoS and self-termination once a model has learned to "test connectivity". The list is operator configuration; the tool ships the defaults above.
7. **Timeout**: server-side `statement_timeout` on the read-only transaction (`statement_timeout_ms` for `sql_execute`; half that value for `sql_validate`'s EXPLAIN, so a pathological plan cannot monopolize the replica), plus a client-side wall-clock guard at server timeout + 500 ms that issues `pg_cancel_backend` if the server timer somehow does not fire.

A statement that passes `sql_validate` is guaranteed to pass layers 1–6 in `sql_execute` against the same snapshot; only layer 7 (runtime) and result size can still differ.

### 0.6 Driver error mapping table

`sql_validate` and `sql_execute` map SQLSTATE + parser conditions to codes. This table is normative; `detail` keys are listed per code.

| Condition (SQLSTATE / parser) | `code` | `detail` fields |
|---|---|---|
| Parser rejects (libpg_query) | `parse_error` | `expected_tokens: string[]` (≤ 5), `near_token: string` |
| `42601` syntax error | `parse_error` | `expected_tokens`, `near_token` |
| `42703` undefined column | `unknown_column` | `column`, `relation`, `candidates: string[]` |
| `42P01` undefined table | `unknown_table` | `table`, `candidates` |
| `42883` undefined function | `unknown_function` | `function`, `signature`, `candidates` |
| `42P02` undefined parameter | `unknown_parameter` | `parameter` |
| `42704` / `42602` undefined object | `unknown_object` | `object_type`, `object_name`, `candidates` |
| `42701` ambiguous column | `ambiguous_column` | `column`, `relations: string[]`, `positions: int[]` |
| `42804` datatype mismatch | `type_mismatch` | `expression`, `got_type`, `expected_types: string[]` |
| `22P02` / `22007` / `22008` bad literal | `invalid_literal` | `literal`, `expected_type`, `column` |
| `22003` numeric out of range | `numeric_out_of_range` | `expression` |
| `42501` insufficient privilege | `permission_denied` | `relation`, `privilege` |
| `57014` query cancelled (timeout) | `timeout` | `timeout_ms` |
| `53300` / `57P01` / `08xxx` connection | `unavailable` | `sqlstate` |
| `40001` serialization failure | `unavailable` | `sqlstate` |
| anything else | `internal_error` | `sqlstate` |

Every `detail.candidates` array is produced server-side: edit-distance ≤ 2 against the real catalog for that object class, capped at 3 entries, sorted by distance then name. If nothing is within distance 2, the array is empty and the hint says so explicitly — the model then knows to call `db_list_tables` / `db_describe_table` rather than guess another spelling.

### 0.7 Query normalization

Before parsing, the server applies exactly these steps; all `position` values refer to the original string the agent sent:

1. Strip a single trailing semicolon plus trailing whitespace.
2. Nothing else. No re-casing, reflowing, or rewriting — rewriting would break position mapping.

---

## 1. `db_list_tables`

Purpose: find candidate tables without loading the whole schema. Must stay usable at 500+ tables.

### Parameters

| Name | Type | Required | Constraints | Default |
|---|---|---|---|---|
| `keyword` | string | no | 1–100 characters after trimming; empty string treated as absent. Case-insensitive. | absent |
| `schema` | string | no | Exact schema name; must exist. | all schemas |
| `limit` | integer | no | 1–25 (`list_tables_page_size`) | 25 |
| `offset` | integer | no | 0–100000 | 0 |

### Keyword semantics

One match is enough; tokens make it usable for natural phrases:

- Substring match, case-insensitive, against: table name, any column name, table description (if catalog comments exist).
- Multi-word keywords: whitespace splits `keyword` into tokens; **each token must match at least one of the fields of that table** (AND across tokens, OR across fields). `"order status"` matches `orders` because token `order` matches the name and token `status` matches a column.
- No regex, no wildcards: `%`, `_`, `*` are literal characters.

### Ranking (deterministic)

Ties broken by `schema` then `table` ascending. Tiers:

1. Tables whose **name** contains the full keyword string (single-token case only).
2. Tables matched via column names.
3. Tables matched only via description.
4. Within a tier: fewer columns first (narrower tables are likelier the right one), then `row_estimate` descending.

The ranking is a pure function of catalog state; the same keyword always returns the same order. Catalog snapshots are cached 60 s so paging within a minute is consistent.

### Returns (`ok: true`)

```json
{
  "database": "analytics-replica",
  "dialect": "postgres",
  "ok": true,
  "tables": [
    {
      "schema": "public",
      "table": "orders",
      "columns": ["id", "user_id", "status", "total_cents", "created_at"],
      "column_count": 5,
      "row_estimate": 48210000,
      "description": "One row per order, all statuses.",
      "match": "table"
    }
  ],
  "total_matches": 312,
  "offset": 0,
  "limit": 25,
  "next_offset": 25
}
```

- `columns` lists the first 20 column names in `attnum` order; `column_count` is the true count. A 300-column table cannot blow the page budget.
- `match` is `"table"`, `"column"`, or `"description"` — the highest tier hit.
- `row_estimate` is `pg_class.reltuples`; `reltuples = -1` (never analyzed) is reported as `null`. It exists so the agent can reason about LIMIT and cost before executing.
- `total_matches` counts all matching tables, independent of `limit`.
- `next_offset` is `offset + limit` when more results exist, else `null`. Paging stops when `offset >= total_matches`.
- No keyword: returns all tables (within the schema filter) ordered by `row_estimate` descending, nulls last — a deterministic order, not a curated "most documented" list, which would need editorial input and break determinism. Intended to be called once, then narrowed.

### Errors

| Code | When | `message` template | `hint` template | `detail` |
|---|---|---|---|---|
| `invalid_argument` | `limit`/`offset` out of range; keyword > 100 chars | `argument 'limit' must be between 1 and 25` | `set limit to 25 or less` | `argument`, `min`, `max` |
| `unknown_schema` | `schema` does not exist | `schema 'foo' does not exist` | `call db_list_tables without schema to list all schemas` | `schema`, `candidates` |
| `no_match` | keyword given and `total_matches == 0` | `no table matches keyword 'contry'` | `try a shorter keyword, a single word, or a column name from the question; or call db_list_tables without keyword to browse` | `keyword` |
| `catalog_unavailable` | catalog query failed | `catalog lookup failed` | `retry once, then report` | `sqlstate` |

`no_match` is `ok: false` — a small model cannot mistake an empty list for "no tables exist". Conversely a genuinely table-less database with no keyword returns `ok: true, tables: []`, because there was no failed lookup.

---

## 2. `db_describe_table`

Purpose: exact schema for one table. Called for every table the agent references before drafting. This replaces "dump the whole schema into context".

### Parameters

| Name | Type | Required | Constraints | Default |
|---|---|---|---|---|
| `table` | string | yes | 1–256 characters; identifier form per 0.2 | — |
| `include_samples` | boolean | no | — | `true` |
| `format` | string | no | `"full"` or `"compact"` | `"full"` |

`format: "compact"` returns only `name`, `type`, `nullable`, `sample_values`, `distinct_estimate`, `is_enum_like` per column, and omits `indexes`, `foreign_keys`, `description`. `include_samples: false` sets every `sample_values` to `null` but keeps `distinct_estimate` / `is_enum_like` (cheap on huge tables).

### Returns (`ok: true`)

```json
{
  "database": "analytics-replica",
  "dialect": "postgres",
  "ok": true,
  "table": "public.orders",
  "schema": "public",
  "table_name": "orders",
  "row_estimate": 48210000,
  "columns": [
    {
      "name": "status",
      "type": "text",
      "nullable": false,
      "default": null,
      "description": "created|paid|shipped|delivered|cancelled|test",
      "sample_values": ["paid", "shipped", "cancelled"],
      "distinct_estimate": 7,
      "is_enum_like": true
    }
  ],
  "primary_key": ["id"],
  "foreign_keys": [
    { "columns": ["user_id"], "references_schema": "public", "references_table": "users", "references_columns": ["id"] }
  ],
  "indexes": [
    { "name": "orders_created_at_idx", "columns": ["created_at"], "unique": false }
  ]
}
```

- `type` is the exact `format_type()` output, e.g. `character varying(64)`, `numeric(12,2)`, `timestamp without time zone` — never normalized, so what the agent sees is what the planner sees.
- Columns are in `attnum` order and never truncated.
- `distinct_estimate`: from `pg_stats.n_distinct`; a negative ratio (fraction of rows) is converted to an absolute count via `reltuples`, rounded to integer; `null` when statistics are missing. `is_enum_like` is `distinct_estimate <= sample_cardinality_max`. These two fields tell the agent whether a `GROUP BY` on this column is cheap and whether a filter literal must be spelled exactly.
- **`sample_values` policy**:
  - Enum-like columns: up to `sample_values_max` (5) **most frequent** values, from `pg_stats` most-common-values. Fallback when MCV stats are missing: `SELECT col, count(*) GROUP BY 1 ORDER BY 2 DESC LIMIT 5`, but only if `row_estimate <= 5000000`; otherwise `null`.
  - High-cardinality columns (`distinct_estimate > sample_cardinality_max`): always `null`. Never "sample" IDs, emails, free text, or timestamps — the values are meaningless as filters and can leak PII.
  - Values are JSON scalars; dates/timestamps as ISO 8601 strings; bytea as `"<binary>"`. `sample_values` is never `[]` — it is non-empty or `null`.
- Empty result of a real table is impossible: existence is the precondition; failure modes are all in the error table.

### Errors

| Code | When | `message` template | `hint` template | `detail` |
|---|---|---|---|---|
| `invalid_argument` | missing/overlong `table`, bad `format` | `argument 'table' is required` | `pass a table name from db_list_tables` | `argument` |
| `unknown_table` | no such table or view | `table 'public.contry' does not exist` | `call db_list_tables with a keyword to find the right name` | `table`, `candidates` (≤ 3) |
| `ambiguous_table` | unqualified name matches > 1 schema on the search path | `'orders' matches public.orders and staging.orders` | `qualify the table as schema.table` | `table`, `candidates` (all qualified) |
| `unsupported_object` | name exists but is not a table/view (sequence, function…) | `'public.orders_seq' is a sequence, not a table` | `describe a table or view instead` | `object_type` |
| `permission_denied` | role lacks SELECT | `no permission to read 'public.orders'` | `do not use this table; find another` | `relation` |

`unknown_table` gets candidates via the 0.6 rule (edit-distance ≤ 2 in the catalog, ≤ 3 entries) — this is the one-shot repair for the most common schema hallucination: a misspelled table name.

---

## 3. `sql_validate`

Purpose: dry-run a candidate. Parse + catalog check + `EXPLAIN` (no `ANALYZE`). Executes nothing, returns no rows. This is the reranker signal for generate-k.

### Parameters

| Name | Type | Required | Constraints |
|---|---|---|---|
| `query` | string | exactly one of `query`/`queries` | per 0.7 |
| `queries` | array of string | see above | 1–20 items, each per 0.7 |

### Decision: batch validation — yes, bounded to 20

**Justification.** In generate-k, every candidate must be validated; with single-query validation a k=10 turn is 10 round-trips and 10 separate tool-call results in context — exactly what a small model handles worst. One call returning a fixed-length array, aligned to input order, lets the reranker consume one object and keeps the harness loop trivial. The bound of 20 keeps the worst case (20 EXPLAINs at halved timeout each) within replica-safe wall time. Batch mode does **not** change per-item semantics: `results[i]` is exactly what single mode would return for `queries[i]` minus the envelope. Items are validated sequentially; a failing item does not affect the others. No partial-batch failure exists at the top level: the batch call itself only fails for `invalid_argument` (empty list, > 20 items, both `query` and `queries` given, or neither).

### Returns (`ok: true`, single mode)

```json
{
  "database": "analytics-replica",
  "dialect": "postgres",
  "ok": true,
  "tables_referenced": ["public.orders", "public.users"],
  "functions_called": ["count", "sum"],
  "cost": {
    "total_cost": 1284.1,
    "scan_rows_estimate": 1200000,
    "largest_scan_rows": 1200000,
    "largest_scan_table": "public.orders",
    "has_seq_scan": true,
    "level": "warn",
    "warning": "full scan on public.orders (about 1200000 rows) — add a predicate on an indexed column (e.g. a date range) or aggregate"
  }
}
```

- `tables_referenced`: sorted, unique, fully qualified **physical relations only** (tables/views); CTE names are excluded.
- `functions_called`: sorted, unique names of every function call in the statement — lets the harness detect `function_not_allowed` risk early and audit for exotic functions.
- Cost fields: see section 5 for the precise definition. `level` is `"ok"` | `"warn"` | `"block"`.
- Thresholds (normative):
  - `level: "block"` iff `cost_scan_rows_block` is set and `scan_rows_estimate > cost_scan_rows_block` → whole response is `ok: false` with code `cost_guard`.
  - `level: "warn"` iff `scan_rows_estimate > cost_scan_rows_warn` (default 10M) **or** the plan contains a cross-join without a join predicate, or a nested-loop whose inner side is a scan of > 100000 rows.
  - Otherwise `"ok"`.
  - `warning` is `null` for `ok`/`block` levels and, for `warn`, the fixed template from section 5 — it names the largest scan only, never hardware or cost units.
- A missing `LIMIT` is not an error and does not change `level` — `sql_execute` caps rows anyway (section 4).
- The EXPLAIN runs inside the same read-only transaction, with `statement_timeout` halved (default 5000 ms) — a pathological plan cannot monopolize the replica.

### Returns (`ok: true`, batch mode)

```json
{
  "database": "analytics-replica",
  "dialect": "postgres",
  "ok": true,
  "results": [
    { "ok": true, "tables_referenced": [], "cost": {} },
    { "ok": false, "error": { "code": "unknown_column", "message": "...", "hint": "...", "position": {}, "detail": {} } }
  ]
}
```

`results[i]` corresponds to `queries[i]`, always — including when some items fail. The top-level `ok` is `true` whenever the batch arguments were accepted; item failures live inside `results`.

### Errors (single and batch-top-level)

| Code | When | `message` template | `hint` template | `detail` |
|---|---|---|---|---|
| `invalid_argument` | neither/both of `query`/`queries`; batch size 0 or > 20 | `provide either query or queries (1–20 items)` | `send one query or a list of up to 20` | `argument` |
| `empty_statement` | after 0.7, no statement | `query is empty` | `write a SELECT statement` | none |
| `query_too_long` | > `query_max_length` chars | `query exceeds 20000 characters` | `shorten the query` | `max_length` |
| `parse_error` | parser rejects | `syntax error near '<near_token>'` | `fix syntax at the marked position; expected one of: <expected_tokens>` | `expected_tokens`, `near_token` |
| `multiple_statements` | > 1 statement | `only one statement is allowed` | `send only the SELECT` | `statement_count` |
| `not_select` | root is not SELECT-shaped (see 0.5 layer 5) | `only SELECT statements are allowed` | `remove the <statement_type> statement; this connection is read-only` | `statement_type` |
| `function_not_allowed` | deny-listed function | `function <name>() is not allowed` | `remove the call to <name>` | `function` |
| `unknown_table` | 42P01 | `table '<table>' does not exist` | `call db_describe_table on a candidate or pick another table` | `table`, `candidates` |
| `unknown_column` | 42703 | `column '<relation>.<column>' does not exist` | `use one of <candidates> or call db_describe_table on '<relation>'` | `column`, `relation`, `candidates` |
| `unknown_function` | 42883 | `function <signature> does not exist` | `use <candidates> or cast arguments to the expected types` | `function`, `signature`, `candidates` |
| `unknown_parameter` | 42P02 | `parameter '$1' is not allowed` | `replace parameters with literals` | `parameter` |
| `unknown_object` | 42704/42602 | `object '<name>' of type <object_type> does not exist` | `check spelling; candidates: <candidates>` | `object_type`, `object_name`, `candidates` |
| `ambiguous_column` | 42701 | `column '<column>' is ambiguous` | `qualify it as <relation>.<column>` | `column`, `relations`, `positions` |
| `type_mismatch` | 42804 | `types <got_type> and <expected_types> do not match in <expression>` | `add an explicit cast to <expected_types>` | `expression`, `got_type`, `expected_types` |
| `invalid_literal` | 22P02/22007/22008 | `literal '<literal>' is not valid for type <expected_type>` | `write the value as <expected_type>` | `literal`, `expected_type`, `column` |
| `invalid_literal` (static rule) | `= NULL` / `<> NULL` literal comparison | `comparison with NULL using = always returns no rows` | `use IS NULL or IS NOT NULL` | `positions` |
| `numeric_out_of_range` | 22003 | `numeric value out of range in <expression>` | `cast to bigint or numeric` | `expression` |
| `dialect_error` | parse failure matches the dialect table below | `'<feature>' is not valid Postgres syntax` | `use <postgres_equivalent>` | `feature`, `postgres_equivalent` |
| `permission_denied` | 42501 | `no permission to read '<relation>'` | `do not use this relation` | `relation` |
| `cost_guard` | level `block` | `query would scan about <scan_rows_estimate> rows, above the limit of <limit>` | `add a predicate on <largest_scan_table> (e.g. a date range) or aggregate` | `scan_rows_estimate`, `limit`, `largest_scan_table` |
| `timeout` | EXPLAIN exceeded its timeout | `validation exceeded <timeout_ms> ms` | `simplify the query; it will also time out at execution` | `timeout_ms` |
| `unavailable` | 08xxx/53300/57P01/40001 | `database temporarily unavailable` | `retry once` | `sqlstate` |
| `internal_error` | anything else | `validation failed (sqlstate <sqlstate>)` | `retry once; if it persists, show the SQL to the user` | `sqlstate` |

**Dialect mismatch detection.** `dialect_error` is checked only when the query has already failed to parse (so a valid Postgres query can never be misclassified), via a fixed pattern table, each entry with a fixed `postgres_equivalent`:

| Pattern (non-Postgres syntax) | `postgres_equivalent` |
|---|---|
| Backtick-quoted identifiers `` `col` `` | double-quoted identifiers `"col"` |
| `LIMIT x, y` (MySQL offset form) | `LIMIT y OFFSET x` |
| `TOP n` (SQL Server) | `LIMIT n` |
| `IFNULL(a, b)` | `COALESCE(a, b)` |
| `IF(a, b, c)` as function | `CASE WHEN a THEN b ELSE c END` |
| `DATEDIFF(...)` | date subtraction with `INTERVAL` |
| `DATE_SUB(...)` / `DATE_ADD(...)` | `<date> ± INTERVAL '<n> <unit>'` |
| `AUTO_INCREMENT` | `GENERATED ... AS IDENTITY` |
| `===` | `=` |
| Square-bracket identifiers `[col]` | `"col"` |

Known-valid Postgres forms are not matched: `LIMIT x OFFSET y`, `NOW()`, `||` concat, `!=`, `CONCAT`. The table lives in the server, not the prompt — dialect repair is a tool behavior, never prompt advice.

**Positions for catalog errors.** Postgres reports no cursor position for `42703`/`42P01`/`42883`/`42701`. The server therefore locates the offending token via the parse tree (the identifier node matching `detail.column`/`table`/`function`) and reports its position; for repeated names, the first occurrence; for `ambiguous_column`, all occurrences in `detail.positions`.

### Reranking guidance (harness behavior, not a tool behavior)

Rank candidates by: `ok` first; then `cost.level` (`ok` < `warn`); then fewer `tables_referenced`; then lower `cost.total_cost`; then input position (stable). Deterministic, done by the harness.

---

## 4. `sql_execute`

The only tool that touches data.

### Parameters

| Name | Type | Required | Constraints | Default |
|---|---|---|---|---|
| `query` | string | yes | per 0.7 | — |
| `max_rows` | integer | no | clamped to `[1, max_rows_cap]`; `< 1` → `invalid_argument` | `max_rows_default` (1000) |

**Clamping rule.** Values above `max_rows_cap` are clamped to the cap, not rejected — a model writing `10000` is corrected silently instead of being forced into a repair loop. The response echoes the effective value in `max_rows`. The query text is **not** rewritten to add a LIMIT; the server fetches `max_rows + 1` rows and discards the extra, setting `truncated: true` if the extra row existed. This avoids wrapping the query (which would break CTEs and aliases) and avoids trusting the model to write LIMIT.

### Returns (`ok: true`)

```json
{
  "database": "analytics-replica",
  "dialect": "postgres",
  "ok": true,
  "columns": ["status", "n", "total_cents"],
  "column_types": ["text", "bigint", "numeric"],
  "rows": [["paid", 18422, "98120034.00"],
           ["shipped", 1201, "6213900.00"]],
  "row_count": 2,
  "truncated": false,
  "max_rows": 1000,
  "duration_ms": 236,
  "statement_text": "SELECT status, count(*) AS n, sum(total_cents) FROM public.orders GROUP BY 1 ORDER BY 2 DESC"
}
```

- `columns` are result-set column names (aliases respected); `column_types` are `format_type()` of each output column, aligned.
- `rows` are arrays, not objects, to save tokens. **Value encoding** (normative): integers as JSON numbers; `numeric`/`decimal` as **strings** to preserve precision; `bigint` beyond 2^53 as strings; floats as numbers; `timestamp` as ISO 8601; `date` as `YYYY-MM-DD`; `bytea` as `"<binary, N bytes>"`; arrays/JSON/composites as JSON; `null` as `null`; NaN/Infinity as the strings `"NaN"`, `"Infinity"`, `"-Infinity"`.
- Cell cap: any single value longer than 2000 characters is cut at 2000 and suffixed `"...[truncated]"`. Payload cap 2 MB: if exceeded, the server drops trailing rows until it fits and sets `truncated: true` (with `truncation_reason: "size"` added alongside `truncated`). A single row larger than 10 MB → `result_too_large` error.
- `row_count` is rows actually returned, `<= max_rows`. `truncated` is true iff more rows existed (fetch-limit or size cap). The agent must surface `truncated` to the user.
- `statement_text` is the normalized query (0.7) that ran — what the agent shows the user for audit.
- `duration_ms` is server wall-clock, for cost telemetry, never for repair.

### Errors

Same mapping table as `sql_validate` (0.6), plus:

| Code | When | `message` template | `hint` template | `detail` |
|---|---|---|---|---|
| `invalid_argument` | `max_rows` < 1 or non-integer | `argument 'max_rows' must be an integer >= 1` | `omit max_rows or pass 1–5000` | `argument` |
| `timeout` | statement exceeded `statement_timeout_ms` | `statement exceeded <timeout_ms> ms` | `narrow the time window, filter on an indexed column, or aggregate; validation passed but the plan was runtime-heavy` | `timeout_ms`, `tables_referenced` (from a re-parse) |
| `budget_exceeded` | conversation budget exhausted | `query budget of <budget> statements reached` | `stop; show the user the SQL you have` | `budget`, `used` |
| `too_many_columns` | result has > 200 columns | `result has <column_count> columns; maximum is 200` | `select fewer columns; avoid SELECT *` | `column_count` |
| `result_too_large` | a single row exceeds 10 MB | `a single row exceeds 10 MB` | `select fewer or shorter columns` | none |

### Statement timeout semantics

- The timeout is the Postgres `statement_timeout` set inside the read-only transaction. When it fires, the backend returns SQLSTATE `57014`; the tool maps it to `timeout` and the transaction rolls back.
- The connection returns to the pool only after `ROLLBACK` completes; a backend cancelled mid-query is verified with `SELECT 1` before reuse.
- The timeout is not a client-side `wait_for` alone — cancelling a client coroutine does not stop the server query. Server `statement_timeout` is primary; the client guard (timeout + 500 ms) is a backstop that issues `pg_cancel_backend` on the connection's own pid.
- A `timeout` from `sql_execute` implies validation had passed (planning finished) but the plan was runtime-heavy; the hint says so, so the model narrows rather than re-lints.

### Budget

If `query_budget_per_conversation` is set, the server counts every `sql_execute` call (success **and** failure — blind retries are not free) per conversation id supplied by the harness via the MCP session, never by the model. The check runs before the statement is sent. Exhausted → `budget_exceeded` with `detail.used == detail.budget`. `sql_validate` is not budgeted.

---

## 5. Cost model, precisely

Let `P` be the `EXPLAIN (FORMAT JSON)` plan tree (no `ANALYZE`) for the query.

- `scan_nodes` = all nodes of type `Seq Scan`, `Index Scan`, `Index Only Scan`, `Bitmap Heap Scan`, `Tid Scan`, `Function Scan`, `Subquery Scan`, `CTE Scan`, `WorkTable Scan`.
- `scan_rows_estimate = Σ rows(n)` over `scan_nodes`, where `rows(n)` is the planner's `Plan Rows` for node `n`. (Nested-loop rescans are already folded into the inner node's estimate by the planner, so this is a "rows touched" bound, not a loop-multiplied count.)
- `largest_scan_rows = max rows(n)`; `largest_scan_table` = the relation (or CTE) name of that node.
- `total_cost` = `Total Cost` of the root node.

Thresholds compare against `scan_rows_estimate` only, never `total_cost`: cost units are hardware-dependent and unexplainable, while "this will read about 48 million rows" is a sentence a small model can act on.

The `warn` template (fixed):

```
"full scan on {largest_scan_table} (about {largest_scan_rows} rows) — add a predicate on an indexed column (e.g. a date range) or aggregate"
```

The `cost_guard` (block) template (fixed):

```
"query would scan about {scan_rows_estimate} rows, above the limit of {limit}"
```

---

## 6. Mock-server acceptance tests (normative)

A mock server is conformant if, for every case below, the response matches exactly except `duration_ms`. `<catalog>` means the fixture catalog the mock is built from.

**db_list_tables**

1. `{}` → `ok: true`; `tables.length == min(limit, total_matches)`; `next_offset == null` iff `total_matches <= 25`.
2. `{"keyword": "order"}` with 40 matches in the fixture → `total_matches: 40`, `tables.length: 25`, `next_offset: 25`.
3. `{"keyword": "order", "offset": 25}` → first table equals item 26 of the un-paged order; `next_offset: null` (only 15 matches remain after offset 25, so no further page exists — the rule in section 1 wins over any per-test value).
4. `{"keyword": "order", "offset": 25, "limit": 10}` → 10 tables; `next_offset: 35`.
5. `{"keyword": "contry"}` with 0 matches → `ok: false`, `code: "no_match"`, `detail.keyword: "contry"`.
6. `{"keyword": "x" * 101}` → `invalid_argument` with `detail.argument: "keyword"`.
7. `{"limit": 26}` → `invalid_argument` with `detail.argument: "limit"`.
8. `{"schema": "nope"}` → `unknown_schema`.
9. Multi-token: `{"keyword": "order status"}` returns exactly tables where both `order` and `status` each match name/column/description.
10. Ranking: a table whose *name* contains the keyword always precedes one matched only via column.

**db_describe_table**

11. `{"table": "public.orders"}` → `ok: true`; `table == "public.orders"`; columns in fixture `attnum` order; `sample_values` per the policy: low-cardinality column → 5-or-fewer values; an `email` column with high `distinct_estimate` → `sample_values: null`.
12. `{"table": "orders"}` with fixture containing only `public.orders` on the search path → resolves to `public.orders`.
13. `{"table": "orders"}` with fixtures in both `public` and `staging` → `ambiguous_table`, `detail.candidates` lists both qualified names.
14. `{"table": "public.contry"}` (typo, `public.country` exists) → `unknown_table`, `detail.candidates == ["public.country"]`.
15. `{"table": "public.orders_seq"}` (a sequence) → `unsupported_object`, `detail.object_type: "sequence"`.
16. `{"include_samples": false}` → all `sample_values: null`, `distinct_estimate`/`is_enum_like` still present.
17. `{"format": "compact"}` → columns carry only the compact field set; response omits `indexes`, `foreign_keys`, top-level `description`.

**sql_validate**

18. `{"query": "SELECT 1"}` → `ok: true`, `level: "ok"`, `tables_referenced: []`, `warning: null`.
19. `{"query": "SELECT count(*) FROM public.orders"}` on a 48M-row fixture plan with a seq scan of 48,000,000 estimated rows and `cost_scan_rows_warn: 10000000` → `level: "warn"`, warning equals the fixed template with `largest_scan_table: "public.orders"` and `largest_scan_rows: 48000000`.
20. `{"query": "SELECT usrs.contry FROM public.users usrs"}` → `ok: false`, `code: "unknown_column"`, `detail.column: "contry"`, `detail.relation: "public.users"`, `detail.candidates: ["country"]`, `position` points at the `contry` token start.
21. `{"query": "SELECT `id` FROM public.orders"}` (backticks) → `code: "dialect_error"`, `detail.feature` mentions backtick quoting, `detail.postgres_equivalent` mentions double quotes.
22. `{"query": "SELECT 1; SELECT 2"}` → `multiple_statements`, `detail.statement_count: 2`.
23. `{"query": "DELETE FROM public.orders"}` → `not_select`, `detail.statement_type: "DELETE"`.
24. `{"query": "SELECT pg_sleep(10)"}` → `function_not_allowed`, `detail.function: "pg_sleep"`.
25. `{"query": "SELECT * FROM public.orders WHERE col = NULL"}` (with `col` an existing nullable column) → `invalid_literal` NULL-comparison rule, `hint` says `IS NULL`.
26. Batch: `{"queries": ["SELECT 1", "SELECT bad FROM nowhere"]}` → top-level `ok: true`; `results[0].ok == true`; `results[1].ok == false` with `code: "unknown_table"` (or `unknown_column` per fixture); `results.length == 2`.
27. Batch arity: `{"queries": []}` → `invalid_argument`; 21 items → `invalid_argument`; both `query` and `queries` → `invalid_argument`.
28. `{"query": ""}` → `empty_statement`.
29. `{"query": "SELECT " + "x"*20001}` → `query_too_long`.
30. `cost_scan_rows_block: 50000000` fixture: a plan with `scan_rows_estimate: 60000000` → `ok: false`, `cost_guard`, `detail.scan_rows_estimate: 60000000`, `detail.limit: 50000000`.

**sql_execute**

31. `{"query": "SELECT status, count(*) AS n FROM public.orders GROUP BY 1 ORDER BY 2 DESC"}` → `columns` match aliases; `column_types` aligned; `row_count <= max_rows`; `max_rows: 1000` echoed; `truncated: false` when fixture rows < 1000.
32. `{"max_rows": 9999}` → response `max_rows: 5000` (clamped, not rejected).
33. `{"max_rows": 0}` → `invalid_argument`, `detail.argument: "max_rows"`.
34. Truncation: fixture with 1200 result rows, default `max_rows` → `row_count: 1000`, `truncated: true`.
35. `{"query": "SELECT 1; SELECT 2"}` → `multiple_statements` (same gates as validate; safety is server-side on both tools).
36. `{"query": "UPDATE public.orders SET status = 'x'"}` → `not_select`.
37. Timeout fixture (`statement_timeout_ms: 100`, a slow-but-allowed query that runs ≥ 200 ms — e.g. a large aggregation; it must *not* use a deny-listed function such as `pg_sleep`, which layer 6 rejects before the timeout layer can fire) → `code: "timeout"`, `detail.timeout_ms: 100`.
38. Budget: `query_budget_per_conversation: 2`, third call → `budget_exceeded`, `detail: {budget: 2, used: 2}`.
39. Encoding: a `numeric(12,2)` value `98120034.00` appears in `rows` as the string `"98120034.00"`; a `bigint` beyond 2^53 appears as a string; a text cell of 3000 chars appears truncated at 2000 with the `"...[truncated]"` suffix.
40. Every `ok: false` response in every test above contains exactly the four top-level keys `database`, `dialect`, `ok`, `error`, and nothing else.

---

## 7. Changelog vs v1

The four-tool shape is kept. Changes ordered by impact.

**Contract precision**

- Added a shared response envelope (`database`, `dialect`, `ok`, `error`) and a fixed error object (`code`, `message`, `hint`, `position{line,column,offset}`, `detail`) — with the rule that failures return **only** those four top-level keys. "Did it fail" is a one-field check for a small model, and a failure can never look like an empty result.
- Every parameter now has type, required flag, range, default, and clamping behavior. All error codes are fixed enums with normative `message`/`hint`/`detail` templates per tool, plus a normative SQLSTATE → code mapping table (0.6) so a mock server needs no judgment calls.
- Value encoding in `sql_execute` rows is fully specified (decimals and big bigints as strings, ISO dates, 2000-char cell cap, 2 MB payload cap with row-shedding, 10 MB single-row error).
- Added section 6: 40 normative mock-server acceptance tests.

**Edge cases**

- **500+ tables**: `db_list_tables` gains `schema`, `limit`, `offset` with deterministic multi-tier ranking, token-AND keyword semantics, `total_matches`, `next_offset`, 60 s catalog snapshot for stable paging, and a 20-column preview cap. The v1 "25 largest/most-documented" default was replaced by a deterministic `row_estimate`-descending list because "most documented" required editorial ranking and broke determinism.
- **Table-not-found**: `unknown_table` now carries `candidates` (edit-distance ≤ 2, ≤ 3) everywhere — list, describe, validate, execute — and `db_describe_table` adds `ambiguous_table` (multi-schema unqualified name) and `unsupported_object` (sequence/function named as table).
- **sample_values policy for high-cardinality columns**: spelled out — most-frequent values from `pg_stats` MCV for enum-like columns (≤ 200 distinct), `null` above that, with a bounded fallback query only for tables ≤ 5M rows; never sample IDs, emails, free text, timestamps (meaningless + PII). Added `distinct_estimate` and `is_enum_like` so the agent can reason about GROUP BY cost and literal exactness even when samples are suppressed.
- **max_rows clamping**: values > 5000 are clamped, not rejected — a silent correction instead of a repair loop. Row caps enforced by fetch-`max_rows+1`, never by rewriting the query or trusting the model's LIMIT.
- **Batch validation**: added `queries` (1–20) to `sql_validate`, with justification in section 3 — k candidates in one round-trip, per-item results identical to single mode. The one place the 4-tool shape was extended rather than preserved; the alternative (k tool calls) measurably hurts the small model.
- **Dialect mismatch**: `dialect_error` with a fixed pattern table (backticks, `LIMIT x,y`, `TOP`, `IFNULL`, …) checked only after a parse failure, each with a fixed `postgres_equivalent`. Repair advice moves from prompt to tool.
- **Cost-warning threshold defined**: `scan_rows_estimate` (sum of planner Plan Rows over scan nodes) compared against `cost_scan_rows_warn` (default 10M rows) and optional `cost_scan_rows_block`; deterministic warning templates; rationale (rows are explainable to a model, cost units are not) recorded in section 5.
- **Statement timeout semantics**: server-side `statement_timeout` inside the read-only transaction, halved for validate's EXPLAIN, client backstop via `pg_cancel_backend`, connection-verification before pool reuse, and the explicit "timeout implies validate passed" hint.
- **Identifier consistency**: fully qualified names everywhere, `database_id` echoed in every response with a stop-and-report rule if it ever differs, three accepted `table` forms, case-sensitivity rule.

**Agent ergonomics**

- Every error is code + one-sentence message + imperative hint + position + structured `detail` (candidates, thresholds, counts). All templates deterministic; the same failure always produces the same payload.
- Static `= NULL` rule catches the classic silent-empty-result bug at validation time.
- `sql_execute` returns `statement_text` for audit and `duration_ms` for cost telemetry.

**Safety**

- Read-only enforcement now has seven explicit layers (transport, length, parser, single-statement, statement-kind incl. data-modifying CTEs, function allow/deny list, timeout), all server-side, all shared between validate and execute so validation can never pass what execution would reject. Never prompt-enforced.

**Dropped from v1**

- v1's `run_sql` anti-design control condition: comparison-protocol material, not a tool contract; v2 is a standalone tool spec.

## 8. v2.1 errata (folded in 2026-12-20 after conformance testing)

Two internal contradictions surfaced when the 40-test suite was run against the reference mock (40/40 green after these fixes):

1. **Test 3 `next_offset`.** The spec's own test 3 previously expected `next_offset: 50` at `offset: 25` with 40 total matches — impossible under the section-1 rule ("`next_offset` is `offset + limit` when more results exist, else `null`"): only 15 matches remain, so no further page exists. The normative rule wins; test 3 now expects `null`.
2. **Test 37 timeout vehicle.** The fixture read as if a `pg_sleep`-style query reached the timeout layer, but layer 6 (function deny-list) is ordered before layer 7 (timeout) and rejects it first. The test now requires any slow-but-allowed query, e.g. a large aggregation.

Reference-mock engine fix shipped with this erratum: `GROUP BY <n>` / `ORDER BY <n>` positional references (test 31) now resolve to the nth select-list item per Postgres semantics, and out-of-range positions raise `parse_error` ("position n is not in the select list"). Added during the pre-commit stress run (41 hard-case tests): the engine now parses/evaluates `CASE WHEN ... THEN ... [ELSE ...] END`, so the dialect table's `postgres_equivalent` recommendations (e.g. MySQL `IF()` → `CASE`) are outputs the tool can actually validate and execute.
